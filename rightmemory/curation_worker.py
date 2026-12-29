"""One configured worker for the shared candidate lifecycle.

This module stays standard-library-only so installation can stop the current
worker before replacing its Python environment. Candidates live in the shared
store, never in this process registry.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .learning import CURATION_SCOPES
from .platform import (
    detached_process_kwargs, lock_file, lock_file_nonblocking, process_command,
    process_exists, process_identity, python_module_child_env, unlock_file,
)


FIRST_RETRY_DELAY = timedelta(hours=1)
REPEAT_RETRY_DELAY = timedelta(days=1)


def default_executor(memory_root: Path) -> str:
    stamp = Path(memory_root) / ".runtime" / "install.stamp"
    if stamp.is_symlink():
        raise ValueError("install stamp must be a regular file")
    if stamp.is_file() and "mode=assistant" in stamp.read_text(encoding="utf-8").splitlines():
        return "native"
    return "configured"


def wake_configured_curation(memory_root: Path) -> dict | None:
    """Pick up new or interrupted work after synchronization without running a model here."""
    if default_executor(memory_root) != "configured":
        return None
    from .learning_service import LearningService
    worker = CurationWorker(memory_root)
    if worker.has_work(LearningService(memory_root).notices()):
        return worker.wake(sync_succeeded=True)
    return None


class CurationWorker:
    def __init__(self, memory_root: Path):
        self.memory_root = Path(memory_root).expanduser().resolve()
        self.root = self.memory_root / ".runtime" / "curation-worker"

    def status(self) -> dict:
        state = self._read()
        return {
            "live": self._live(state), "pid": state.get("pid"),
            "error": state.get("error"), "failures": state.get("failures", {}),
            "sync_failure": state.get("sync_failure"),
            "next_ready_at": state.get("next_ready_at"),
            "log_path": str(self.root / "worker.log"),
        }

    def has_work(self, notices: list[dict]) -> bool:
        state = self._read()
        if state.get("sync_failure"):
            return True
        failures = state.get("failures", {})
        return any(self._next_attempt_at(item, failures.get(item["domain"])) is not None
                   for item in notices)

    def recover(self) -> None:
        """Resume interrupted local work on use without scanning the entire store."""
        if default_executor(self.memory_root) != "configured":
            return
        state = self._read()
        if self._live(state):
            return
        if (state.get("pid") or state.get("sync_failure") or state.get("failures")
                or any((self.memory_root / "learning" / "candidates").glob("*.json"))
                or any((self.memory_root / "learning" / "claims").glob("*.json"))
                or any((self.memory_root / ".runtime" / "operations" / "outstanding").glob("*.json"))):
            self.wake()

    @staticmethod
    def _failure_matches(failure: dict | None, notice: dict) -> bool:
        if not failure:
            return False
        if failure.get("task_id") is not None:
            return failure["task_id"] == notice.get("task_id")
        return bool(failure.get("batch_id") and failure["batch_id"] == notice.get("batch_id"))

    @classmethod
    def _next_attempt_at(cls, notice: dict, failure: dict | None) -> datetime | None:
        if notice.get("executor") == "native":
            return None
        if notice.get("ready"):
            deadline = datetime.now(UTC)
        elif notice.get("next_ready_at"):
            deadline = datetime.fromisoformat(notice["next_ready_at"])
        else:
            return None
        if cls._failure_matches(failure, notice) and failure.get("next_retry_at"):
            deadline = max(deadline, datetime.fromisoformat(failure["next_retry_at"]))
        return deadline

    def wake(
        self, *, python_executable: str | Path | None = None, retry_failed: bool = False,
        sync_succeeded: bool = False,
    ) -> dict:
        with self._locked("control.lock"):
            state = self._read()
            if retry_failed:
                state["failures"] = {}
                state["error"] = None
                state.pop("sync_failure", None)
            elif sync_succeeded:
                self._resume_after_sync(state)
            state["wake"] = state.get("wake", 0) + 1
            self._write(state)
            if self._live(state):
                return {"status": "running", "pid": state["pid"]}
            try:
                with self._locked("install.lock", blocking=False):
                    return self._start(state, python_executable)
            except BlockingIOError:
                return {"status": "deferred", "reason": "runtime installation is in progress"}

    def _start(self, state: dict, python_executable: str | Path | None) -> dict:
        executable = str(python_executable or sys.executable)
        command = [executable, "-m", "rightmemory.curation_worker", "--root", str(self.memory_root)]
        path = self.root / "worker.log"
        self._check(path)
        with path.open("ab") as log:
            child = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                cwd=self.memory_root, env=python_module_child_env(), **detached_process_kwargs(),
            )
        state.update(pid=child.pid, identity=process_identity(child.pid))
        state.pop("stop", None)
        self._write(state)
        return {"status": "started", "pid": child.pid}

    def stop(self, *, timeout_seconds: float = 45) -> bool:
        with self._locked("control.lock"):
            state = self._read()
            if not self._live(state):
                return False
            state["stop"] = {"pid": state["pid"], "identity": state.get("identity")}
            self._write(state)
        deadline = time.monotonic() + timeout_seconds
        while self.status()["live"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("curation worker has not reached a safe batch boundary")
            time.sleep(0.05)
        return True

    @contextmanager
    def install_boundary(self, *, timeout_seconds: float = 45):
        # Wake observes this lock without waiting for a long installation.
        # The worker checks stop between parent tasks, preserving in-flight work.
        with self._locked("install.lock"):
            stopped = self.stop(timeout_seconds=timeout_seconds)
            yield stopped

    def _sync_submissions(self):
        """Make one attempt before sleeping. A later wake can pick up a failed push."""
        from .config import load_sync_config
        from .sync import SyncManager, SyncResult

        try:
            return SyncManager(load_sync_config(self.memory_root)).push_submissions()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            return SyncResult("error", f"{type(exc).__name__}: {exc}")

    def _record_submission_sync(self, state: dict, result) -> bool:
        """Record delivery status and report whether a blocked task can resume."""
        if result.status in {"disabled", "pushed", "fresh"}:
            state.pop("sync_failure", None)
            return result.status == "pushed" and self._resume_after_sync(state)
        previous = state.get("sync_failure", {})
        state["sync_failure"] = {
            "status": result.status, "error": result.message,
            "attempts": previous.get("attempts", 0) + 1,
        }
        print(f"submission sync: {result.message}", flush=True)
        return False

    @staticmethod
    def _resume_after_sync(state: dict) -> bool:
        """Only a confirmed remote sync can shorten a Git outage delay."""
        failures = state.get("failures", {})
        offline = [domain for domain, failure in failures.items() if failure.get("offline")]
        for domain in offline:
            del failures[domain]
        if offline:
            state["error"] = "; ".join(f"{key}: {value['error']}" for key, value in failures.items()) or None
        return bool(offline)

    def run(self, service=None) -> int:
        from .learning_coordinator import LearningUnavailable

        if service is None:
            from .learning_service import LearningService
            service = LearningService(self.memory_root)
        # A successor can arrive while its predecessor releases the leader lock.
        with self._locked("leader.lock"):
            with self._locked("control.lock"):
                state = self._read()
                if self._stop_requested(state):
                    self._finish(state)
                    return 0
                state.update(pid=os.getpid(), identity=process_identity(os.getpid()))
                self._write(state)
            try:
                while True:
                    with self._locked("control.lock"):
                        state = self._read()
                        observed_wake = state.get("wake", 0)
                        if self._stop_requested(state):
                            return 0
                    progressed = False
                    offline = False
                    attempted_work = False
                    unavailable = set()
                    notices = service.notices()
                    for notice in notices:
                        domain = notice["domain"]
                        if not notice.get("ready") or notice.get("executor") == "native":
                            continue
                        with self._locked("control.lock"):
                            state = self._read()
                            if self._stop_requested(state):
                                return 0
                            failure = state.get("failures", {}).get(domain)
                            attempt_at = self._next_attempt_at(notice, failure)
                            if attempt_at is None or attempt_at > datetime.now(UTC):
                                continue
                        error = None
                        attempted_work = True
                        try:
                            result = service.run(
                                domain, mode=notice.get("mode", "update"), scope=notice.get("scope", ""),
                            )
                            outcome = result.get("status")
                            if outcome in {"completed", "completed_elsewhere"}:
                                with self._locked("control.lock"):
                                    state = self._read()
                                    state.setdefault("failures", {}).pop(domain, None)
                                    self._write(state)
                                progressed = True
                                continue
                            if outcome in {"active", "not_ready"}:
                                unavailable.add(domain)
                                continue
                            error = result.get("reason") or f"curation returned {outcome}: {result.get('sync', '')}"
                        except Exception as exc:
                            error = f"{type(exc).__name__}: {exc}"
                            offline = isinstance(exc, LearningUnavailable) and exc.offline
                        # Carry the failure count into a claim created during this attempt
                        # or its automatic replacement. If the task already finished,
                        # retain the attempted identity, never the next pending batch.
                        latest = next((item for item in service.notices() if item["domain"] == domain), notice)
                        attempted = latest if latest.get("task_id") else notice
                        with self._locked("control.lock"):
                            state = self._read()
                            failures = state.setdefault("failures", {})
                            prior = failures.get(domain, {})
                            continued = prior.get("offline", False) == offline and (
                                self._failure_matches(prior, notice) or self._failure_matches(prior, attempted)
                            )
                            attempts = prior["attempts"] + 1 if continued else 1
                            delay = FIRST_RETRY_DELAY if attempts == 1 else REPEAT_RETRY_DELAY
                            failures[domain] = {
                                "task_id": attempted.get("task_id"), "batch_id": attempted.get("batch_id"),
                                "attempts": attempts, "error": error, "offline": offline,
                                "next_retry_at": (datetime.now(UTC) + delay).isoformat(),
                            }
                            self._write(state)
                        print(f"{domain}: {error}", flush=True)
                    # Finish existing work first. Claims and publication already
                    # sync, so only check for leftover captures before going idle.
                    sync = None
                    if not progressed and not offline:
                        with self._locked("control.lock"):
                            if self._stop_requested(self._read()):
                                return 0
                        sync = self._sync_submissions()
                    # A push can also reconcile incoming changes.
                    if attempted_work or (sync and sync.status not in {"disabled", "fresh", "busy"}):
                        notices = service.notices()
                    with self._locked("control.lock"):
                        state = self._read()
                        busy = sync is not None and sync.status == "busy"
                        if sync is not None and not busy:
                            progressed = self._record_submission_sync(state, sync)
                        current = {notice["domain"]: notice for notice in notices}
                        previous = state.get("failures", {})
                        failures = {
                            domain: failure for domain, failure in previous.items()
                            if domain in current and self._failure_matches(failure, current[domain])
                        }
                        state["failures"] = failures
                        pending_update_failure = previous.get("all")
                        if "all" not in current and pending_update_failure and pending_update_failure.get("task_id") is None:
                            # A maintenance task can temporarily hide the pending Update batch.
                            state["failures"] = {**failures, "all": pending_update_failure}
                        state["error"] = "; ".join(f"{key}: {value['error']}" for key, value in failures.items()) or None
                        if state.get("wake", 0) != observed_wake:
                            progressed = True
                        deadline = None
                        if not progressed:
                            deadlines = []
                            if busy:
                                # The other sync may have captured its tip before our wake.
                                deadlines.append(datetime.now(UTC) + timedelta(seconds=5))
                            for item in notices:
                                attempt_at = self._next_attempt_at(item, failures.get(item["domain"]))
                                if attempt_at is not None and (
                                    item["domain"] not in unavailable or attempt_at > datetime.now(UTC)
                                ):
                                    deadlines.append(attempt_at)
                            deadline = min(deadlines) if deadlines else None
                            if deadline is None:
                                self._finish(state)
                                return 1 if failures else 0
                        state["next_ready_at"] = None if deadline is None else deadline.isoformat()
                        self._write(state)
                    if deadline is not None:
                        if deadline > datetime.now(UTC):
                            self._wait_for_work(deadline, observed_wake)
            except Exception as exc:
                with self._locked("control.lock"):
                    state = self._read()
                    state["error"] = f"{type(exc).__name__}: {exc}"
                    self._write(state)
                raise
            finally:
                with self._locked("control.lock"):
                    state = self._read()
                    if state.get("pid") == os.getpid():
                        self._finish(state)

    def _wait_for_work(self, deadline: datetime, observed_wake: int) -> None:
        """Wait without model work; new submissions and installation can interrupt."""
        while True:
            with self._locked("control.lock"):
                state = self._read()
                if self._stop_requested(state) or state.get("wake", 0) != observed_wake:
                    return
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                return
            time.sleep(min(1.0, remaining))

    def _finish(self, state: dict) -> None:
        state.pop("pid", None)
        state.pop("identity", None)
        state.pop("stop", None)
        state.pop("next_ready_at", None)
        self._write(state)

    def _stop_requested(self, state: dict) -> bool:
        # A Windows venv launcher can receive a stop before the Python child
        # takes over its registration. A new launch clears the previous stop.
        stop = state.get("stop")
        if not isinstance(stop, dict) or state.get("pid") is None:
            return False
        return stop.get("pid") == state["pid"] and (
            stop.get("identity") is None or stop["identity"] == state.get("identity")
        )

    def _live(self, state: dict) -> bool:
        pid = state.get("pid")
        if type(pid) is not int or pid <= 0 or not process_exists(pid):
            return False
        identity = state.get("identity")
        if identity is not None:
            return process_identity(pid) == identity
        command = process_command(pid)
        return command is not None and "rightmemory.curation_worker" in command

    @contextmanager
    def _locked(self, name: str, *, blocking: bool = True):
        path = self.root / name
        self._check(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as handle:
            (lock_file if blocking else lock_file_nonblocking)(handle)
            try:
                yield
            finally:
                unlock_file(handle)

    def _check(self, path: Path) -> None:
        current = self.memory_root
        for part in path.relative_to(current).parts:
            current /= part
            if current.is_symlink():
                raise ValueError(f"curation worker path must not be a symlink: {current}")

    def _read(self) -> dict:
        path = self.root / "state.json"
        self._check(path)
        if not path.exists():
            return {}
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or type(state.get("wake", 0)) is not int or state.get("wake", 0) < 0:
            raise ValueError("invalid curation worker state")
        failures = state.get("failures", {})
        if not isinstance(failures, dict) or any(
            domain not in CURATION_SCOPES or not isinstance(value, dict)
            or type(value.get("attempts")) is not int or value["attempts"] < 0
            or type(value.get("offline", False)) is not bool
            or not isinstance(value.get("error"), str)
            or (value.get("task_id") is not None and not isinstance(value["task_id"], str))
            or (value.get("batch_id") is not None and (
                not isinstance(value["batch_id"], str) or not value["batch_id"]
            ))
            for domain, value in failures.items()
        ):
            raise ValueError("invalid curation worker retry state")
        if "sync_failure" in state:
            sync = state["sync_failure"]
            if (not isinstance(sync, dict) or type(sync.get("attempts")) is not int or sync["attempts"] < 1
                    or not isinstance(sync.get("status"), str) or not isinstance(sync.get("error"), str)):
                raise ValueError("invalid submission sync failure state")
        for failure in failures.values():
            retry_at = failure.get("next_retry_at")
            if retry_at is not None:
                try:
                    valid = isinstance(retry_at, str) and datetime.fromisoformat(retry_at).utcoffset() is not None
                except ValueError:
                    valid = False
                if not valid:
                    raise ValueError("invalid curation worker retry deadline")
        return state

    def _write(self, state: dict) -> None:
        path = self.root / "state.json"
        self._check(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(state, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    return CurationWorker(args.root).run()


if __name__ == "__main__":
    raise SystemExit(main())

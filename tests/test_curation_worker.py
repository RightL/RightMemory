from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from rightmemory.config import load_curation_maintenance_config
from rightmemory.curation_maintenance import AUTOMATIC_MAINTENANCE_SCOPE, maintenance_status
from rightmemory.curation_worker import CurationWorker, default_executor, wake_configured_curation
from rightmemory.sync import SyncManager, SyncResult


class FakeService:
    def __init__(self):
        self.pending = {"all": 2}
        self.calls = []
        self.error = None
        self.task_id = "parent-first"
        self.native = False
        self.batch_id = "batch-first"

    def notices(self):
        return [
            {"domain": domain, "ready": count > 0, "mode": "update" if domain == "all" else "maintain",
             "scope": "" if domain == "all" else "existing guidance",
             "task_id": self.task_id,
             "batch_id": self.batch_id,
             "executor": "native" if self.native else "configured"}
            for domain, count in self.pending.items()
        ]

    def run(self, domain, **kwargs):
        self.calls.append(domain)
        if self.error:
            raise self.error
        self.pending[domain] -= 1
        return {"status": "completed"}


class CurationWorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worker = CurationWorker(self.root)

    @contextmanager
    def retry_clock(self, *, stop_after=None):
        clock = [datetime(2026, 10, 28, tzinfo=UTC)]
        waits = 0

        def advance(deadline, observed_wake):
            nonlocal waits
            self.assertGreater(deadline, clock[0])
            self.assertEqual(self.worker.status()["next_ready_at"], deadline.isoformat())
            waits += 1
            if waits == stop_after:
                state = self.worker._read()
                state["stop"] = {"pid": state["pid"], "identity": state["identity"]}
                self.worker._write(state)
                return
            clock[0] = deadline

        with patch("rightmemory.curation_worker.datetime", wraps=datetime) as dates, \
             patch.object(self.worker, "_wait_for_work", side_effect=advance):
            dates.now.side_effect = lambda zone: clock[0]
            yield clock

    def test_drains_parent_batches_without_a_second_candidate_store(self):
        service = FakeService()
        self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(service.calls, ["all", "all"])
        self.assertFalse(self.worker.status()["live"])
        state = json.loads((self.worker.root / "state.json").read_text())
        self.assertEqual(state["failures"], {})
        self.assertNotIn("pid", state)

    def _configure_maintenance(self, *, enabled=True, weekly=False, words=6):
        (self.root / "rightmemory.toml").write_text(
            f'[curation.maintenance]\nenabled = {str(enabled).lower()}\nweekly = {str(weekly).lower()}\n'
            '[curation.token_limits]\nguidance = 4\n', encoding="utf-8",
        )
        path = self.root / "learning/guidance/workshop.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(" word" * words, encoding="utf-8")
        return path

    def test_threshold_uses_each_individual_limit_and_includes_exactly_150_percent(self):
        self.assertFalse(load_curation_maintenance_config(self.root).enabled)
        path = self._configure_maintenance(words=5)
        self.assertFalse(maintenance_status(self.root)["due"])
        path.write_text(" word" * 6, encoding="utf-8")
        status = maintenance_status(self.root)
        self.assertTrue(status["due"])
        self.assertIsNone(status["weekly_at"])
        self.assertEqual(status["budgets"]["guidance"]["retained_text_tokens"], 6)
        self._configure_maintenance(enabled=False)
        self.assertFalse(maintenance_status(self.root)["due"])
        for bad in ('mode = "review"', 'mode = "automatic"', 'enabled = "true"', 'enabled = 1',
                    'weekly = "false"', 'threshold = 2'):
            (self.root / "rightmemory.toml").write_text("[curation.maintenance]\n" + bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_curation_maintenance_config(self.root)

    def test_optional_weekly_check_uses_successful_all_domain_completion(self):
        self._configure_maintenance(weekly=True, words=0)
        start = datetime.fromtimestamp((self.root / "rightmemory.toml").stat().st_mtime, UTC)
        with patch("rightmemory.learning_service.LearningService.latest_completions", return_value={}) as latest:
            self.assertFalse(maintenance_status(self.root, now=start + timedelta(days=6))["due"])
            self.assertTrue(maintenance_status(self.root, now=start + timedelta(days=7))["due"])
            latest.return_value = {"maintain_all": {"completed_at": (start + timedelta(days=4)).isoformat()}}
            self.assertFalse(maintenance_status(self.root, now=start + timedelta(days=7))["due"])
            self.assertTrue(maintenance_status(self.root, now=start + timedelta(days=11))["due"])

    def test_disabled_maintenance_ignores_both_triggers_and_retrieval_does_not_wake_it(self):
        self._configure_maintenance(enabled=False, weekly=True)
        status = maintenance_status(self.root, now=datetime.now(UTC) + timedelta(days=8))
        self.assertFalse(status["due"])
        self.assertFalse(status["weekly"])
        self.assertIsNone(status["weekly_at"])
        service = Mock()
        service.notices.return_value = []
        with patch.object(CurationWorker, "wake") as wake, \
             patch("rightmemory.curation_worker.maintenance_status", side_effect=AssertionError):
            wake_configured_curation(self.root, retrieved_head="first")
            wake.assert_not_called()
            self.assertEqual(self.worker.run(service), 0)
        service.run.assert_not_called()

    def test_enabled_maintenance_runs_once_and_cached_retrieval_does_no_counting(self):
        path = self._configure_maintenance()
        service = Mock()
        service.notices.return_value = []

        def finish(*args, **kwargs):
            path.write_text("", encoding="utf-8")
            return {"status": "completed"}

        service.run.side_effect = finish
        with patch("rightmemory.retrieve_context.current_memory_head", return_value="first"):
            self.assertEqual(self.worker.run(service), 0)
        service.run.assert_called_once_with("all", mode="maintain", scope=AUTOMATIC_MAINTENANCE_SCOPE)
        with patch.object(CurationWorker, "wake") as wake, \
             patch("rightmemory.curation_worker.maintenance_status", side_effect=AssertionError):
            wake_configured_curation(self.root, retrieved_head="first")
            wake.assert_not_called()
            wake_configured_curation(self.root, retrieved_head="second")
            wake.assert_called_once_with()

    def test_switching_off_releases_an_interrupted_automatic_task_for_update(self):
        self._configure_maintenance(enabled=False)
        service = Mock()
        interrupted = {"domain": "all", "mode": "maintain", "task_id": "interrupted",
                       "ready": True, "scope": AUTOMATIC_MAINTENANCE_SCOPE, "status": "resume"}
        update = {"domain": "all", "mode": "update", "ready": True}
        service.notices.side_effect = [[interrupted], [update], []]
        service.yield_failed_maintenance.return_value = True
        service.run.return_value = {"status": "completed"}
        self.assertEqual(self.worker.run(service), 0)
        service.yield_failed_maintenance.assert_called_once_with("interrupted")
        service.run.assert_called_once_with("all", mode="update", scope="")

    def test_failed_automatic_maintenance_yields_to_update_before_retrying_all(self):
        path = self._configure_maintenance()
        service = Mock()
        active = {"domain": "all", "mode": "maintain", "task_id": "interrupted",
                  "ready": True, "scope": AUTOMATIC_MAINTENANCE_SCOPE, "status": "resume"}
        waiting = {"domain": "all", "mode": "update", "ready": False}
        service.notices.return_value = [waiting]
        attempts = []

        def release(task):
            self.assertEqual(task, active["task_id"])
            service.notices.return_value = [{**waiting, "ready": True, "batch_id": "incoming"}]
            return True

        def run(domain, *, mode, scope):
            attempts.append((domain, mode, clock[0] - start))
            if mode == "maintain" and len(attempts) < 4:
                service.notices.return_value = [active]
                if len(attempts) > 1:
                    service.yield_failed_maintenance.side_effect = lambda task: True
                    service.notices.return_value = [waiting]
                raise RuntimeError("provider unavailable")
            if mode == "maintain":
                path.write_text("", encoding="utf-8")
            service.notices.return_value = [waiting]
            return {"status": "completed"}

        service.run.side_effect = run
        service.yield_failed_maintenance.side_effect = release
        with self.retry_clock(stop_after=3) as clock:
            start = clock[0]
            self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(attempts, [
            ("all", "maintain", timedelta()), ("all", "update", timedelta()),
            ("all", "maintain", timedelta(hours=1)), ("all", "maintain", timedelta(hours=25)),
        ])
        self.assertIsNone(self.worker.status()["maintenance_failure"])

    def test_counting_failure_does_not_lose_a_pending_update_deadline(self):
        path = self._configure_maintenance()
        path.write_bytes(b"\xff")
        service = Mock()
        with self.retry_clock(stop_after=2) as clock:
            start = clock[0]
            deadline = start + timedelta(minutes=10)
            service.notices.side_effect = lambda: [] if service.run.called else [
                {"domain": "all", "ready": clock[0] >= deadline, "next_ready_at": deadline.isoformat()}
            ]
            service.run.return_value = {"status": "completed"}
            self.worker.run(service)
            self.assertEqual(clock[0], deadline)
        service.run.assert_called_once_with("all", mode="update", scope="")
        self.assertTrue(self.worker.status()["error"])

    def test_confirmed_sync_releases_offline_delays_only(self):
        from rightmemory.learning_coordinator import LearningUnavailable

        for task, offline in ((None, True), ("prepared", True), ("model", False)):
            with self.subTest(task=task):
                service = FakeService()
                service.task_id = task
                service.pending = {"all": 1}
                service.error = LearningUnavailable(
                    "offline", details={"sync": {"status": "offline"}},
                ) if offline else RuntimeError("model unavailable")
                with self.retry_clock(stop_after=2) as clock:
                    self.worker.run(service)
                    deadline = clock[0] + timedelta(days=1)
                with patch.object(CurationWorker, "_start"), patch(
                    "rightmemory.learning_service.LearningService", return_value=service,
                ):
                    self.worker.wake()
                    self.assertEqual(self.worker.status()["failures"]["all"]["next_retry_at"], deadline.isoformat())
                    wake_configured_curation(self.root)
                service.error = None
                with self.retry_clock() as clock:
                    start = clock[0]
                    self.worker.run(service)
                    self.assertEqual(clock[0], start if offline else deadline)
                self.assertEqual(service.calls, ["all"] * 3)

    def test_stop_while_launcher_hands_off_to_python_child(self):
        registration = {"pid": os.getpid() + 1, "identity": "launcher"}
        self.worker._write({**registration, "stop": registration})
        service = FakeService()
        self.assertEqual(self.worker.run(service), 0)
        self.assertFalse(service.calls)
        self.assertNotIn("pid", self.worker._read())
        self.assertNotIn("stop", self.worker._read())

    def test_busy_sync_and_new_wake_during_push_are_rechecked_before_exit(self):
        (self.root / "rightmemory.toml").write_text("[sync]\nenabled = true\n")
        service = FakeService()
        service.pending = {}
        calls = []

        def sync():
            calls.append(clock[0])
            if len(calls) == 1:
                return SyncResult("busy", "")
            if len(calls) == 2:
                self.worker.wake()
            return SyncResult("pushed", "")

        with patch.object(SyncManager, "push_submissions", side_effect=sync), self.retry_clock() as clock:
            self.worker.run(service)
        self.assertEqual(len(calls), 3)
        self.assertGreater(calls[1], calls[0])
        self.assertIsNone(self.worker.status()["sync_failure"])
        self.assertFalse(service.calls)

    def test_native_tasks_are_never_run_by_configured_worker(self):
        service = FakeService()
        service.native = True
        self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(service.calls, [])

    def test_waiting_batch_runs_at_deadline_without_another_submission(self):
        start = datetime(2026, 10, 28, tzinfo=UTC)
        clock = [start]
        deadline = start + timedelta(seconds=3)
        service = FakeService()
        service.pending = {"all": 1}

        def notices():
            pending = bool(service.pending["all"])
            return [{"domain": "all", "ready": pending and clock[0] >= deadline,
                     "next_ready_at": deadline.isoformat() if pending and clock[0] < deadline else None}]

        def sleep(seconds):
            self.assertFalse(service.calls)
            self.assertEqual(self.worker.status()["next_ready_at"], deadline.isoformat())
            clock[0] += timedelta(seconds=seconds)

        service.notices = notices
        with patch("rightmemory.curation_worker.datetime", wraps=datetime) as dates, \
             patch("rightmemory.curation_worker.time.sleep", side_effect=sleep):
            dates.now.side_effect = lambda zone: clock[0]
            self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(service.calls, ["all"])
        self.assertEqual(clock[0], deadline)
        self.assertIsNone(self.worker.status()["next_ready_at"])

    def test_new_submission_interrupts_the_wait_and_rechecks_readiness(self):
        deadline = datetime.now(UTC) + timedelta(hours=25)
        service = FakeService()
        service.pending = {"all": 1}
        ready = [False]

        def notices():
            pending = bool(service.pending["all"])
            return [{"domain": "all", "ready": pending and ready[0],
                     "next_ready_at": deadline.isoformat() if pending and not ready[0] else None}]

        def submit(seconds):
            self.assertFalse(service.calls)
            ready[0] = True
            self.assertEqual(self.worker.wake()["status"], "running")

        service.notices = notices
        with patch("rightmemory.curation_worker.time.sleep", side_effect=submit) as sleep:
            self.assertEqual(self.worker.run(service), 0)
        sleep.assert_called_once()
        self.assertEqual(service.calls, ["all"])

    def test_stop_interrupts_a_waiting_batch_without_running_it(self):
        deadline = datetime.now(UTC) + timedelta(hours=25)
        service = FakeService()
        service.notices = lambda: [{"domain": "all", "ready": False,
                                   "next_ready_at": deadline.isoformat()}]

        def request_stop(seconds):
            with self.worker._locked("control.lock"):
                state = self.worker._read()
                state["stop"] = {"pid": state["pid"], "identity": state["identity"]}
                self.worker._write(state)

        with patch("rightmemory.curation_worker.time.sleep", side_effect=request_stop) as sleep:
            self.assertEqual(self.worker.run(service), 0)
        sleep.assert_called_once()
        self.assertFalse(service.calls)
        self.assertFalse(self.worker.status()["live"])

    def test_sync_wakes_a_future_batch_but_not_native_work(self):
        waiting = {"domain": "all", "ready": False,
                   "batch_id": "waiting-batch",
                   "next_ready_at": (datetime.now(UTC) + timedelta(hours=25)).isoformat()}
        self.assertTrue(self.worker.has_work([waiting]))
        self.assertFalse(self.worker.has_work([{**waiting, "executor": "native"}]))
        with patch("rightmemory.learning_service.LearningService") as service, \
             patch.object(CurationWorker, "wake", return_value={"status": "started"}) as wake:
            service.return_value.notices.return_value = [waiting]
            self.assertEqual(wake_configured_curation(self.root), {"status": "started"})
            wake.assert_called_once()

    def test_explicit_replacement_does_not_inherit_the_daily_wait(self):
        service = FakeService()
        service.error = RuntimeError("provider unavailable")
        with self.retry_clock(stop_after=2) as clock:
            self.assertEqual(self.worker.run(service), 0)
            self.assertEqual(service.calls, ["all", "all"])
            service.task_id = "parent-explicit-retry"
            service.error = None
            now = clock[0]
            self.assertEqual(self.worker.run(service), 0)
            self.assertEqual(clock[0], now)
        self.assertEqual(service.pending["all"], 0)
        self.assertIsNone(self.worker.status()["error"])

    def test_explicit_wake_resets_failures_without_replacing_live_worker(self):
        self.worker._write({"pid": 123, "wake": 1, "failures": {"all": {
            "task_id": "failed", "batch_id": None, "attempts": 2,
            "error": "provider failed", "next_retry_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        }}, "error": "provider failed"})
        with patch.object(self.worker, "_live", return_value=True), patch.object(self.worker, "_start") as start:
            result = self.worker.wake(retry_failed=True)
        self.assertEqual(result, {"status": "running", "pid": 123})
        start.assert_not_called()
        self.assertEqual(self.worker.status()["failures"], {})

    def test_automatic_task_replacement_preserves_the_daily_wait(self):
        service = FakeService()
        service.pending = {"all": 1}

        def stale(domain, **kwargs):
            service.calls.append(domain)
            service.task_id = f"parent-replacement-{len(service.calls)}"
            return {"status": "retry_ready", "task_id": service.task_id, "reason": "parent context changed"}

        service.run = stale
        with self.retry_clock(stop_after=2) as clock:
            self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(service.calls, ["all", "all"])
        failure = self.worker.status()["failures"]["all"]
        self.assertEqual(failure["task_id"], service.task_id)
        self.assertEqual(failure["attempts"], 2)
        self.assertEqual(failure["next_retry_at"], (clock[0] + timedelta(days=1)).isoformat())

    def test_daily_retry_survives_restart_and_ordinary_wake_until_the_deadline(self):
        service = FakeService()
        service.pending = {"all": 1}
        service.error = RuntimeError("temporary outage")
        with self.retry_clock(stop_after=2) as clock:
            deadline = clock[0] + timedelta(hours=25)
            self.assertEqual(self.worker.run(service), 0)
            failure = self.worker.status()["failures"]["all"]
            self.assertEqual(failure["attempts"], 2)
            self.assertEqual(failure["next_retry_at"], deadline.isoformat())

        service.error = None
        restarted = CurationWorker(self.root)
        self.assertTrue(restarted.has_work(service.notices()))
        clock = [deadline - timedelta(seconds=1)]

        def reach_boundary(seconds):
            self.assertEqual(service.calls, ["all", "all"])
            self.assertEqual(restarted.status()["next_ready_at"], deadline.isoformat())
            self.assertEqual(seconds, 1)
            if service.batch_id == "batch-first":
                service.batch_id = "new-evidence-behind-same-task"
                self.assertEqual(restarted.wake()["status"], "running")
            else:
                clock[0] += timedelta(seconds=seconds)

        with patch("rightmemory.curation_worker.datetime", wraps=datetime) as dates, \
             patch("rightmemory.curation_worker.time.sleep", side_effect=reach_boundary) as sleep:
            dates.now.side_effect = lambda zone: clock[0]
            self.assertEqual(restarted.run(service), 0)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(service.calls, ["all"] * 3)
        self.assertEqual(clock[0], deadline)
        self.assertEqual(restarted.status()["failures"], {})

    def test_new_pending_batch_does_not_inherit_an_unclaimed_batch_delay(self):
        service = FakeService()
        service.pending = {"all": 1}
        service.task_id = None
        service.error = RuntimeError("claim unavailable")
        with self.retry_clock(stop_after=2) as clock:
            self.assertEqual(self.worker.run(service), 0)
            self.assertEqual(service.calls, ["all", "all"])
            service.batch_id = "new-session-new-evidence"
            service.error = None
            now = clock[0]
            self.assertEqual(self.worker.run(service), 0)
            self.assertEqual(clock[0], now)
        self.assertEqual(service.calls, ["all"] * 3)
        self.assertEqual(self.worker.status()["failures"], {})

    def test_retries_after_one_hour_then_daily_until_success_without_a_wake(self):
        service = FakeService()
        service.pending = {"all": 1}
        run = service.run
        attempts = []

        def transient(domain, **kwargs):
            attempts.append(clock[0] - start)
            service.error = RuntimeError("temporary outage") if len(attempts) <= 4 else None
            return run(domain, **kwargs)

        service.run = transient
        with self.retry_clock() as clock:
            start = clock[0]
            self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(attempts, [timedelta(hours=h) for h in (0, 1, 25, 49, 73)])
        self.assertEqual(self.worker.status()["failures"], {})
        self.assertIsNone(self.worker.status()["error"])

    def test_error_after_finished_task_does_not_charge_the_next_batch(self):
        service = FakeService()
        service.pending = {"all": 1}
        run = service.run

        def finish_then_fail(domain, **kwargs):
            if not service.calls:
                service.calls.append(domain)
                service.task_id = None
                service.batch_id = "next-unrelated-batch"
                raise OSError("post-completion state write failed")
            return run(domain, **kwargs)

        service.run = finish_then_fail
        with patch.object(self.worker, "_wait_for_work", side_effect=AssertionError("new batch delayed")):
            self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(service.calls, ["all", "all"])
        self.assertEqual(self.worker.status()["failures"], {})

    def test_maintenance_notice_preserves_an_unclaimed_update_batch_retry(self):
        service = FakeService()
        service.pending = {"guidance": 1}
        failures = {"all": {
            "task_id": None, "batch_id": service.batch_id, "attempts": 2,
            "error": "failed", "next_retry_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        }}
        self.worker._write({"failures": failures})
        with patch.object(service, "run", wraps=service.run) as run:
            self.assertEqual(self.worker.run(service), 0)
            run.assert_called_once_with("guidance", mode="maintain", scope="existing guidance")
        self.assertEqual(self.worker.status()["failures"], failures)
        self.assertIsNone(self.worker.status()["error"])
        service.pending = {"all": 1}
        service.task_id = None
        self.assertTrue(self.worker.has_work(service.notices()))

    def test_new_submission_during_retry_wait_runs_a_new_unclaimed_batch(self):
        service = FakeService()
        service.pending = {"all": 1}
        service.task_id = None
        service.error = RuntimeError("claim unavailable")

        def submit_during_cooldown(seconds):
            self.assertEqual(service.calls, ["all"])
            service.batch_id = "new-batch"
            service.error = None
            self.assertEqual(self.worker.wake()["status"], "running")

        with patch("rightmemory.curation_worker.time.sleep", side_effect=submit_during_cooldown) as sleep:
            self.assertEqual(self.worker.run(service), 0)
        sleep.assert_called_once()
        self.assertEqual(service.calls, ["all", "all"])
        self.assertEqual(self.worker.status()["failures"], {})

    def test_claim_creation_preserves_the_batch_failure_count(self):
        service = FakeService()
        service.pending = {"all": 1}
        service.task_id = None

        def claim_then_fail(domain, **kwargs):
            service.calls.append(domain)
            if len(service.calls) == 2:
                service.task_id = "parent-created-on-retry"
            raise RuntimeError("provider unavailable")

        service.run = claim_then_fail
        with self.retry_clock(stop_after=2) as clock:
            self.assertEqual(self.worker.run(service), 0)
        self.assertEqual(service.calls, ["all", "all"])
        failure = self.worker.status()["failures"]["all"]
        self.assertEqual(failure["task_id"], service.task_id)
        self.assertEqual(failure["attempts"], 2)
        self.assertEqual(failure["next_retry_at"], (clock[0] + timedelta(days=1)).isoformat())

    def test_worker_launch_uses_memory_root_to_avoid_shadow_checkout_import(self):
        shadow = self.root / "shadow-checkout"
        package = shadow / "rightmemory"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("raise RuntimeError('shadow checkout imported')\n")
        actual_popen = subprocess.Popen
        children = []

        def start_probe(command, **kwargs):
            self.assertEqual(Path(kwargs["cwd"]), self.root)
            probe = [sys.executable, "-c",
                     "import pathlib, rightmemory; print(pathlib.Path(rightmemory.__file__).resolve())"]
            child = actual_popen(probe, cwd=kwargs["cwd"], env=kwargs["env"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            output, error = child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0, error.decode())
            self.assertEqual(Path(output.decode().strip()),
                             Path(__file__).resolve().parents[1] / "rightmemory" / "__init__.py")
            children.append(child)
            return child

        before = Path.cwd()
        try:
            os.chdir(shadow)
            with patch("rightmemory.curation_worker.subprocess.Popen", side_effect=start_probe):
                self.worker.wake()
        finally:
            os.chdir(before)
        self.assertEqual(len(children), 1)

    def test_process_identity_is_authoritative_without_a_command_line(self):
        with patch("rightmemory.curation_worker.process_exists", return_value=True), \
             patch("rightmemory.curation_worker.process_identity", return_value="current"), \
             patch("rightmemory.curation_worker.process_command") as command:
            self.assertTrue(self.worker._live({"pid": 123, "identity": "current"}))
            self.assertFalse(self.worker._live({"pid": 123, "identity": "reused"}))
            command.assert_not_called()
            command.return_value = "python -m rightmemory.curation_worker --root somewhere"
            self.assertTrue(self.worker._live({"pid": 123, "identity": None}))
            command.return_value = None
            self.assertFalse(self.worker._live({"pid": 123, "identity": None}))

    def test_install_boundary_defers_new_worker_and_does_not_restart_implicitly(self):
        with patch.object(self.worker, "_start") as start:
            with self.worker.install_boundary():
                self.assertEqual(self.worker.wake()["status"], "deferred")
            start.assert_not_called()
            self.worker.wake()
            start.assert_called_once()

    def test_invalid_retry_state_is_rejected(self):
        self.worker.root.mkdir(parents=True)
        (self.worker.root / "state.json").write_text('{"failures":{"all":{"attempts":-1}}}')
        with self.assertRaises(ValueError):
            self.worker.status()

    def test_sync_wake_respects_native_mode_and_resumes_a_task_without_a_deadline(self):
        stamp = self.root / ".runtime/install.stamp"
        stamp.parent.mkdir(parents=True)
        stamp.write_text("mode=assistant\n")
        self.assertEqual(default_executor(self.root), "native")
        with patch("rightmemory.learning_service.LearningService", side_effect=AssertionError("native worker")):
            self.assertIsNone(wake_configured_curation(self.root))
        stamp.write_text("mode=standalone\n")
        self.worker._write({"failures": {"all": {"task_id": "t", "batch_id": None,
                                                   "attempts": 2, "error": "failed", "next_retry_at": None}}})
        service = Mock()
        service.notices.return_value = [{"domain": "all", "task_id": "t", "ready": True}]
        with patch("rightmemory.learning_service.LearningService", return_value=service), patch.object(CurationWorker, "wake") as wake:
            wake_configured_curation(self.root)
            wake.assert_called_once_with(sync_succeeded=True)

    @unittest.skipIf(os.name == "nt", "POSIX subprocess lock boundary")
    def test_stop_waits_for_the_inflight_batch_and_prevents_the_next(self):
        script = '''
import sys, time
from pathlib import Path
from rightmemory.curation_worker import CurationWorker
root=Path(sys.argv[1])
class Service:
    def notices(self):
        return [{"domain":"all","ready":True,"mode":"update","scope":""}]
    def run(self, domain, **kwargs):
        (root/"entered").touch()
        while not (root/"release").exists(): time.sleep(.01)
        (root/"finished").touch()
        return {"status":"completed"}
CurationWorker(root).run(Service())
'''
        process = subprocess.Popen([sys.executable, "-c", script, str(self.root)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 10
        while not (self.root / "entered").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue((self.root / "entered").exists())
        self.assertTrue(self.worker.status()["live"])
        with self.assertRaises(TimeoutError):
            self.worker.stop(timeout_seconds=.05)
        self.assertIsNone(process.poll())
        self.assertFalse((self.root / "finished").exists())
        (self.root / "release").touch()
        process.wait(timeout=10)
        self.assertTrue((self.root / "finished").exists())
        self.assertFalse(self.worker.status()["live"])
        self.assertEqual(process.returncode, 0, process.stderr.read().decode())
        process.stderr.close()


if __name__ == "__main__":
    unittest.main()

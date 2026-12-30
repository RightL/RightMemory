"""Check configured retrieval services and optionally test CLI agents in a disposable store."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError

from .config import (
    CURATION_PARENT_ROLE, MEMORY_ROOT_ENV, RuntimeConfig, load_config, load_curation_maintenance_config,
)
from .embedding_retrieval import EmbeddingServiceClient
from .retrieval_decision import DecisionServiceClient


_QUERY = "Which weekday does the model railway club hold its workshop?"
_PASSAGE = "The model railway club holds its weekly workshop on Sunday."


class _CheckError(RuntimeError):
    """Diagnostic authored locally and safe to display."""


def _check_embedding(config: RuntimeConfig) -> None:
    if config.embedding is None:
        raise _CheckError("Configure embedding retrieval.")
    client = EmbeddingServiceClient(config.embedding)
    info = client.info()
    if config.embedding.candidate_count > info.max_candidates:
        raise _CheckError(f"Reduce [retrieve.embedding].candidate_count to {info.max_candidates} or less.")
    client.embed([_QUERY], query=True, info=info)
    client.embed([_PASSAGE], query=False, info=info)
    client.rerank(_QUERY, [_PASSAGE], info)


def _check_decision(config: RuntimeConfig) -> None:
    if config.retrieve_decision is None:
        raise _CheckError("Configure [retrieve.decision].")
    DecisionServiceClient(config.retrieve_decision).score_helpful(_QUERY, _PASSAGE)


def _writer_settings(root: Path) -> str:
    from .learning import DOMAIN_ROLES

    # Keep credentials, sync, remote services and automatic background work out of the probe.
    lines = ["[curation.batch]", "trigger_candidates = 1"]
    effort = load_curation_maintenance_config(root).reasoning_effort
    if effort is not None:
        lines.extend(["[curation.maintenance]", f'reasoning_effort = "{effort}"'])
    for role in (CURATION_PARENT_ROLE, *DOMAIN_ROLES.values()):
        settings = load_config(role, memory_root=root).agent_cli
        if settings is None:
            raise _CheckError(f"Configure a CLI agent for {role}.")
        lines.extend([f"[{role}.agent_cli]", f'provider = "{settings.provider}"'])
        for key in ("model", "reasoning_effort"):
            value = getattr(settings, key)
            if value is not None:
                lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def _check_writes(root: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from .agent_cli_cleanup import AgentCliThreadCleanup, CODEX_THREAD_RETENTION
    from .doctor import _seed_memory_root
    from .learning import submit_learning
    from .learning_service import LearningService

    # An inherited Git repository or index can redirect even a git init or
    # commit launched from a temporary directory into someone else's store.
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
        raise _CheckError("Run the check outside a Git hook with the default Git environment.")
    settings = _writer_settings(root)
    with tempfile.TemporaryDirectory(prefix="rightmemory-check-") as temp:
        scratch = Path(temp).resolve() / "memory"
        _seed_memory_root(scratch, "railway-club")
        (scratch / ".git/info").mkdir(exist_ok=True)
        with (scratch / ".git/info/exclude").open("a", encoding="utf-8") as handle:
            handle.write("\n/rightmemory.toml\n")
        (scratch / "rightmemory.toml").write_text(settings, encoding="utf-8")
        # Domain workers invoke the installed CLI. Prefer the venv entry point
        # over a shell wrapper which may be bound to the user's real memory.
        saved = {key: os.environ.get(key) for key in ("PATH", MEMORY_ROOT_ENV)}
        os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + (saved["PATH"] or "")
        os.environ[MEMORY_ROOT_ENV] = str(scratch)
        try:
            submit_learning(scratch, "setup-check", _PASSAGE)
            service = LearningService(scratch)
            for mode in ("update", "maintain"):
                print(f"  [check] CLI agent {mode} in a temporary memory store", flush=True)
                result = service.run(mode=mode)
                if (result.get("status") != "completed" or result.get("mode") != mode
                        or not result.get("landed_commit") or result.get("effects_error")
                        or any(effect["status"] != "done" for effect in result.get("effects", ()))):
                    raise _CheckError(f"Temporary {mode} did not complete. Check Git and CLI agent access.")
                outcome = "changes saved" if result["changed_paths"] else "no changes needed"
                print(f"  [ok] CLI agent {mode} completed ({outcome})", flush=True)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            # After the disposable store disappears, its helper threads would
            # otherwise be outside the reach of the normal ownership cleanup.
            expiry = datetime.now(UTC) + CODEX_THREAD_RETENTION + timedelta(minutes=1)
            cleanup = AgentCliThreadCleanup(scratch, now=lambda: expiry).run()
            if cleanup.errors or cleanup.pending or cleanup.skipped:
                print("  [warning] Some temporary Codex conversations could not be removed.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--check-writes", action="store_true", help="Use CLI agent allowance for temporary writes.")
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    try:
        config = load_config("retrieve", memory_root=root)
    except (ValueError, OSError):
        print("  [fail] Check the retrieval configuration in rightmemory.toml.")
        return 1
    failed = False
    services = (
        ("embedding and reranking", config.embedding, _check_embedding),
        ("Decision", config.retrieve_decision, _check_decision),
    )
    for name, settings, check in services:
        if settings is None:
            continue
        try:
            check(config)
        except _CheckError as exc:
            print(f"  [fail] {exc}")
            failed = True
        except Exception as exc:
            # Server responses, URLs and provider exception messages can contain secrets.
            cause = exc.__cause__
            reason = f"HTTP {cause.code}" if isinstance(cause, HTTPError) else type(exc).__name__
            print(f"  [fail] {name} ({reason}). Check network access, service settings and credentials.")
            failed = True
        else:
            print(f"  [ok] {name} responded directly.")
    if args.check_writes:
        try:
            _check_writes(root)
        except _CheckError as exc:
            print(f"  [fail] {exc}")
            failed = True
        except Exception as exc:
            print(f"  [fail] Temporary write check ({type(exc).__name__}). Check Git, CLI agent login and model access.")
            failed = True
    else:
        print("  [skip] Update and Maintenance were not tested.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

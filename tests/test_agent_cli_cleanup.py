import json
import subprocess
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from rightmemory.agent_cli_cleanup import AgentCliThreadCleanup
from rightmemory.codex_app_server import CodexThreadDeleteResult
from rightmemory.provider_prefixes import ProviderPrefixRecord, ProviderPrefixStore
from rightmemory.provider_sessions import ProviderSessionRecord, ProviderSessionStore
from rightmemory.provider_threads import ProviderThreadStore
from rightmemory.retrieve_context import RetrieveContextStore


CREATED = "2026-07-16T00:00:00+00:00"
NOW = datetime(2026, 7, 18, 0, 0, tzinfo=UTC)
PREFIX_KEY = "a" * 64


class FakeDeleteClient:
    def __init__(self, failures: set[str] | None = None):
        self.failures = failures or set()
        self.calls: list[list[str]] = []

    def delete_threads(self, thread_ids: list[str]) -> list[CodexThreadDeleteResult]:
        self.calls.append(list(thread_ids))
        return [
            CodexThreadDeleteResult(
                thread_id,
                thread_id not in self.failures,
                "busy" if thread_id in self.failures else None,
            )
            for thread_id in thread_ids
        ]


class AgentCliThreadCleanupTests(unittest.TestCase):
    def test_scheduling_does_not_wait_for_deletion_or_launch_duplicate_while_busy(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "expired")
            client = FakeDeleteClient()
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW, client=client)
            entered = threading.Event()
            finish = threading.Event()

            def hold_delete(ids):
                entered.set()
                if not finish.wait(10):
                    raise TimeoutError("test deletion was never released")
                return [CodexThreadDeleteResult(thread_id, True) for thread_id in ids]

            with patch.object(client, "delete_threads", side_effect=hold_delete), \
                    patch("rightmemory.agent_cli_cleanup.subprocess.Popen") as spawn:
                worker = threading.Thread(target=cleanup.run)
                worker.start()
                try:
                    self.assertTrue(entered.wait(5))
                    cleanup.schedule()
                    duplicate = cleanup.run(blocking=False)
                    self.assertEqual(duplicate.deleted, 0)
                    spawn.assert_not_called()
                    self.assertTrue(worker.is_alive())
                finally:
                    finish.set()
                    worker.join(5)
            self.assertIsNone(cleanup.store.load("codex", "expired"))

    def test_only_due_threads_schedule_a_detached_worker_without_mcp_pipes(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW)
            child = Mock()
            finished = threading.Event()
            child.wait.side_effect = finished.set
            with patch("rightmemory.agent_cli_cleanup.subprocess.Popen", return_value=child) as spawn, \
                    patch("rightmemory.agent_cli_cleanup.detached_process_kwargs", return_value={"close_fds": True}):
                cleanup.schedule()
                spawn.assert_not_called()
                self._create_thread(root, "expired")
                cleanup.schedule()
                spawn.assert_called_once()
                self.assertTrue(finished.wait(5))
                self.assertIn(str(root.resolve()), spawn.call_args.args[0])
                kwargs = spawn.call_args.kwargs
                self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertTrue(kwargs["close_fds"])
                self.assertIsNotNone(cleanup.store.load("codex", "expired"))

    def _create_thread(
        self,
        root: Path,
        thread_id: str,
        *,
        policy: str = "one-shot",
        session_id: str = "session-1",
        created_at: str = CREATED,
        successful_at: str | None = None,
        provider: str = "codex",
        forked_from_provider_session_id: str | None = None,
    ) -> None:
        store = ProviderThreadStore(root)
        store.record_created(
            provider=provider,
            provider_session_id=thread_id,
            role="retrieve" if policy in {"fork-base", "persistent"} else "update",
            rightmemory_session_id=session_id,
            policy=policy,
            created_at=created_at,
            forked_from_provider_session_id=forked_from_provider_session_id,
        )
        if successful_at is not None:
            store.record_success(provider, thread_id, activity_at=successful_at)

    def _save_prefix(self, root: Path, thread_id: str, *, prefix_key: str = PREFIX_KEY) -> None:
        ProviderPrefixStore(root).save(
            ProviderPrefixRecord(
                provider="codex",
                prefix_key=prefix_key,
                provider_session_id=thread_id,
                created_at=CREATED,
                updated_at=CREATED,
            )
        )

    def test_fork_parent_metadata_round_trips_and_remains_optional_for_legacy_records(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "child-thread",
                policy="persistent",
                forked_from_provider_session_id="base-thread",
            )
            store = ProviderThreadStore(root)
            path = store.path("codex", "child-thread")

            self.assertEqual(
                store.load("codex", "child-thread").forked_from_provider_session_id,
                "base-thread",
            )

            legacy = json.loads(path.read_text(encoding="utf-8"))
            legacy.pop("forked_from_provider_session_id")
            path.write_text(json.dumps(legacy), encoding="utf-8")

            self.assertIsNone(
                store.load("codex", "child-thread").forked_from_provider_session_id
            )

            with self.assertRaisesRegex(ValueError, "64-character lowercase hexadecimal"):
                self._create_thread(
                    root,
                    "invalid-base",
                    policy="fork-base",
                    session_id="not-a-prefix-key",
                )

    def test_ordinary_and_fork_base_retention_boundaries_use_latest_activity(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "ordinary-at-one-hour",
                created_at="2026-07-17T23:00:00+00:00",
            )
            self._create_thread(
                root,
                "ordinary-after-boundary",
                created_at=CREATED,
                successful_at="2026-07-17T23:00:01+00:00",
            )
            self._create_thread(
                root,
                "base-at-one-hour",
                policy="fork-base",
                session_id="b" * 64,
                created_at="2026-07-17T23:00:00+00:00",
            )
            self._create_thread(
                root,
                "base-at-twenty-four-hours",
                policy="fork-base",
                session_id="c" * 64,
                created_at="2026-07-17T00:00:00+00:00",
            )

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(
                client.calls,
                [["ordinary-at-one-hour"], ["base-at-twenty-four-hours"]],
            )
            self.assertEqual(result.deleted, 2)
            self.assertEqual(result.skipped, 2)
            store = ProviderThreadStore(root)
            self.assertIsNone(store.load("codex", "ordinary-at-one-hour"))
            self.assertIsNotNone(store.load("codex", "ordinary-after-boundary"))
            self.assertIsNotNone(store.load("codex", "base-at-one-hour"))
            self.assertIsNone(store.load("codex", "base-at-twenty-four-hours"))

    def test_expired_process_local_thread_is_skipped_while_executor_lease_is_held(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "process-thread", policy="process-local")
            store = ProviderThreadStore(root)
            lease = store.acquire_lease("codex", "process-thread")
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW, client=client)
            try:
                self.assertFalse(cleanup.has_expired_codex_threads())
                held = cleanup.run()
            finally:
                lease.release()

            self.assertEqual(held.deleted, 0)
            self.assertEqual(held.skipped, 1)
            self.assertEqual(client.calls, [])
            self.assertIsNotNone(store.load("codex", "process-thread"))
            self.assertTrue(store.lease_path("codex", "process-thread").exists())

            self.assertTrue(cleanup.has_expired_codex_threads())
            released = cleanup.run()

            self.assertEqual(released.deleted, 1)
            self.assertEqual(client.calls, [["process-thread"]])
            self.assertIsNone(store.load("codex", "process-thread"))
            self.assertFalse(store.lease_path("codex", "process-thread").exists())

    def test_prepare_failure_releases_earlier_thread_leases(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "thread-1")
            self._create_thread(root, "thread-2")
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW, client=client)
            original = cleanup._prepare_for_deletion
            prepared_ids = []

            def fail_after_first(record, **kwargs):
                if prepared_ids:
                    raise OSError("prepare failed")
                prepared_ids.append(record.provider_session_id)
                return original(record, **kwargs)

            with (
                patch.object(
                    cleanup,
                    "_prepare_for_deletion",
                    side_effect=fail_after_first,
                ),
                self.assertRaisesRegex(OSError, "prepare failed"),
            ):
                cleanup.run()

            store = ProviderThreadStore(root)
            reacquired = store.try_acquire_lease("codex", prepared_ids[0])
            self.assertIsNotNone(reacquired)
            reacquired.release()
            self.assertEqual(client.calls, [])

    def test_expired_retrieve_detaches_exact_mapping_and_resets_local_delivery_state(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "thread-1", policy="persistent")
            ProviderSessionStore(root, "retrieve").save(
                ProviderSessionRecord(
                    provider="codex",
                    provider_session_id="thread-1",
                    role="retrieve",
                    rightmemory_session_id="session-1",
                    created_at=CREATED,
                    updated_at=CREATED,
                )
            )
            RetrieveContextStore(root).record_success(
                "session-1",
                memory_commit="abc123",
                model_history_json=b'[{"kind":"response","parts":[]}]',
            )

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(result.deleted, 1)
            self.assertIsNone(ProviderSessionStore(root, "retrieve").load("session-1"))
            self.assertIsNone(
                RetrieveContextStore(root).load("session-1").model_history_json
            )

    def test_expired_fork_base_detaches_prefix_without_resetting_retrieve_state(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "base-thread",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._save_prefix(root, "base-thread")
            session = ProviderSessionRecord(
                provider="codex",
                provider_session_id="current-retrieve-thread",
                role="retrieve",
                rightmemory_session_id=PREFIX_KEY,
                created_at=CREATED,
                updated_at=CREATED,
            )
            ProviderSessionStore(root, "retrieve").save(session)
            history = b'[{"kind":"response","parts":[]}]'
            RetrieveContextStore(root).record_success(
                PREFIX_KEY,
                memory_commit="abc123",
                model_history_json=history,
            )

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(result.deleted, 1)
            self.assertIsNone(ProviderPrefixStore(root).load("codex", PREFIX_KEY))
            self.assertEqual(ProviderSessionStore(root, "retrieve").load(PREFIX_KEY), session)
            self.assertEqual(
                RetrieveContextStore(root).load(PREFIX_KEY).model_history_json,
                history,
            )

    def test_expired_fork_base_does_not_detach_replaced_prefix_mapping(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "expired-base",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._save_prefix(root, "replacement-base")

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(result.deleted, 1)
            self.assertEqual(
                ProviderPrefixStore(root).load("codex", PREFIX_KEY).provider_session_id,
                "replacement-base",
            )
            self.assertEqual(client.calls, [["expired-base"]])

    def test_fork_base_new_activity_wins_after_stale_scan(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "base-thread",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._save_prefix(root, "base-thread")
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW, client=client)
            original = cleanup._prepare_for_deletion

            def refresh_then_prepare(record, **kwargs):
                ProviderThreadStore(root).record_success(
                    "codex",
                    "base-thread",
                    activity_at="2026-07-17T12:00:00+00:00",
                )
                return original(record, **kwargs)

            with patch.object(cleanup, "_prepare_for_deletion", side_effect=refresh_then_prepare):
                result = cleanup.run()

            self.assertEqual(result.deleted, 0)
            self.assertEqual(result.skipped, 1)
            self.assertEqual(client.calls, [])
            self.assertEqual(
                ProviderPrefixStore(root).load("codex", PREFIX_KEY).provider_session_id,
                "base-thread",
            )

    def test_fork_base_waits_for_nonexpired_owned_child(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "base-thread",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._create_thread(
                root,
                "child-thread",
                policy="persistent",
                successful_at="2026-07-17T23:00:01+00:00",
                forked_from_provider_session_id="base-thread",
            )
            self._save_prefix(root, "base-thread")

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(result.deleted, 0)
            self.assertEqual(result.skipped, 2)
            self.assertEqual(client.calls, [])
            self.assertEqual(
                ProviderPrefixStore(root).load("codex", PREFIX_KEY).provider_session_id,
                "base-thread",
            )

    def test_due_fork_child_is_deleted_before_its_base(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "base-thread",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._create_thread(
                root,
                "child-thread",
                policy="persistent",
                forked_from_provider_session_id="base-thread",
            )
            self._save_prefix(root, "base-thread")

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(result.deleted, 2)
            self.assertEqual(client.calls, [["child-thread"], ["base-thread"]])
            self.assertIsNone(ProviderPrefixStore(root).load("codex", PREFIX_KEY))

    def test_failed_fork_child_keeps_base_attached_until_child_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "base-thread",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._create_thread(
                root,
                "child-thread",
                policy="persistent",
                forked_from_provider_session_id="base-thread",
            )
            self._save_prefix(root, "base-thread")

            failed_client = FakeDeleteClient({"child-thread"})
            failed = AgentCliThreadCleanup(
                root,
                now=lambda: NOW,
                client=failed_client,
            ).run()

            self.assertEqual(failed.deleted, 0)
            self.assertEqual(failed.pending, 1)
            self.assertEqual(failed.skipped, 1)
            self.assertEqual(failed_client.calls, [["child-thread"]])
            self.assertEqual(
                ProviderThreadStore(root).load("codex", "child-thread").status,
                "delete-pending",
            )
            self.assertEqual(
                ProviderThreadStore(root).load("codex", "base-thread").status,
                "active",
            )
            self.assertEqual(
                ProviderPrefixStore(root).load("codex", PREFIX_KEY).provider_session_id,
                "base-thread",
            )

            retry_client = FakeDeleteClient()
            retried = AgentCliThreadCleanup(
                root,
                now=lambda: NOW,
                client=retry_client,
            ).run()

            self.assertEqual(retried.deleted, 2)
            self.assertEqual(retried.pending, 0)
            self.assertEqual(retry_client.calls, [["child-thread"], ["base-thread"]])
            self.assertIsNone(ProviderThreadStore(root).load("codex", "child-thread"))
            self.assertIsNone(ProviderThreadStore(root).load("codex", "base-thread"))
            self.assertIsNone(ProviderPrefixStore(root).load("codex", PREFIX_KEY))

    def test_failed_fork_base_delete_retries_after_prefix_detachment(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(
                root,
                "base-thread",
                policy="fork-base",
                session_id=PREFIX_KEY,
            )
            self._save_prefix(root, "base-thread")

            failed = AgentCliThreadCleanup(
                root,
                now=lambda: NOW,
                client=FakeDeleteClient({"base-thread"}),
            ).run()
            pending = ProviderThreadStore(root).load("codex", "base-thread")
            retried = AgentCliThreadCleanup(root, now=lambda: NOW, client=FakeDeleteClient()).run()

            self.assertEqual(failed.pending, 1)
            self.assertIsNone(ProviderPrefixStore(root).load("codex", PREFIX_KEY))
            self.assertEqual(pending.status, "delete-pending")
            self.assertEqual(retried.deleted, 1)
            self.assertIsNone(ProviderThreadStore(root).load("codex", "base-thread"))

    def test_delete_failure_is_nonfatal_pending_and_retryable(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "thread-1")
            failed = AgentCliThreadCleanup(
                root,
                now=lambda: NOW,
                client=FakeDeleteClient({"thread-1"}),
            ).run()
            store = ProviderThreadStore(root)
            pending = store.load("codex", "thread-1")
            lease_path = store.lease_path("codex", "thread-1")

            self.assertEqual(failed.pending, 1)
            self.assertIn("busy", failed.errors[0])
            self.assertEqual(pending.status, "delete-pending")
            self.assertTrue(lease_path.exists())

            retried = AgentCliThreadCleanup(root, now=lambda: NOW, client=FakeDeleteClient()).run()

            self.assertEqual(retried.deleted, 1)
            self.assertIsNone(store.load("codex", "thread-1"))
            self.assertFalse(lease_path.exists())

    def test_busy_lease_marker_is_nonfatal_after_provider_delete(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "thread-1")
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW, client=client)
            original_delete_lease = cleanup.store.delete_lease

            def delete_while_contended(provider, provider_session_id):
                contender = cleanup.store.acquire_lease(provider, provider_session_id)
                try:
                    return original_delete_lease(provider, provider_session_id)
                finally:
                    contender.release()

            with patch.object(
                cleanup.store,
                "delete_lease",
                side_effect=delete_while_contended,
            ):
                result = cleanup.run()

            self.assertEqual(result.deleted, 1)
            self.assertEqual(result.errors, ())
            self.assertEqual(client.calls, [["thread-1"]])
            self.assertIsNone(cleanup.store.load("codex", "thread-1"))
            cleanup.store.lease_path("codex", "thread-1").unlink(missing_ok=True)

    def test_new_activity_wins_after_stale_scan(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "thread-1", policy="persistent")
            cleanup = AgentCliThreadCleanup(root, now=lambda: NOW, client=client)
            original = cleanup._prepare_for_deletion

            def refresh_then_prepare(record, **kwargs):
                ProviderThreadStore(root).record_success(
                    "codex",
                    "thread-1",
                    activity_at="2026-07-17T23:00:01+00:00",
                )
                return original(record, **kwargs)

            with patch.object(cleanup, "_prepare_for_deletion", side_effect=refresh_then_prepare):
                result = cleanup.run()

            self.assertEqual(result.deleted, 0)
            self.assertEqual(result.skipped, 1)
            self.assertEqual(client.calls, [])
            self.assertEqual(
                ProviderThreadStore(root).load("codex", "thread-1").last_successful_activity_at,
                "2026-07-17T23:00:01+00:00",
            )

    def test_moved_mapping_and_unregistered_history_are_not_detached(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "expired-thread", policy="persistent")
            mapping = ProviderSessionRecord(
                provider="codex",
                provider_session_id="unregistered-current-thread",
                role="retrieve",
                rightmemory_session_id="session-1",
                created_at=CREATED,
                updated_at=CREATED,
            )
            ProviderSessionStore(root, "retrieve").save(mapping)
            RetrieveContextStore(root).record_success(
                "session-1",
                memory_commit="abc123",
                model_history_json=b'[{"kind":"response","parts":[]}]',
            )

            AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(ProviderSessionStore(root, "retrieve").load("session-1"), mapping)
            self.assertIsNotNone(
                RetrieveContextStore(root).load("session-1").model_history_json
            )
            self.assertEqual(client.calls, [["expired-thread"]])

    def test_malformed_and_claude_records_are_left_untouched(self):
        client = FakeDeleteClient()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._create_thread(root, "claude-thread", provider="claude")
            malformed = root / ".runtime" / "agent_cli_threads" / "codex" / "bad.json"
            malformed.parent.mkdir(parents=True, exist_ok=True)
            malformed.write_text("{bad json", encoding="utf-8")

            result = AgentCliThreadCleanup(root, now=lambda: NOW, client=client).run()

            self.assertEqual(result.malformed, 1)
            self.assertEqual(client.calls, [])
            self.assertTrue(malformed.exists())
            self.assertIsNotNone(ProviderThreadStore(root).load("claude", "claude-thread"))


if __name__ == "__main__":
    unittest.main()

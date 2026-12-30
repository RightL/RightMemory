import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import rightmemory.status as status_module
from rightmemory.watch import ManagedWatchStatus
from rightmemory.semantic_operation import OperationEffect, SemanticOperationStore
from rightmemory.status import (
    DashboardStatus,
    GitStatus,
    SectionStatus,
    SyncStatus,
    collect_curation_section,
    collect_git_status,
    collect_managed_watch_sections,
    collect_semantic_operation_section,
    collect_status,
    collect_sync_status,
    format_status_dashboard,
    read_log_preview,
)


class StatusDashboardTests(unittest.TestCase):
    def test_curation_distinguishes_last_results_due_work_and_independent_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "rightmemory.toml").write_text(
                '[curation.maintenance]\nenabled = true\n[curation.token_limits]\nmemory = 1\n',
                encoding="utf-8",
            )
            (root / "MEMORY.md").write_text("# Test domain {#test-domain}\n", encoding="utf-8")
            latest = {
                "update": {"completed_at": "2026-02-01T10:00:00Z", "domain": "all", "changed_paths": []},
                "maintain": {"completed_at": "2026-01-20T10:00:00Z", "domain": "memory",
                             "changed_paths": ["MEMORY.md"]},
            }
            worker = {
                "live": False, "error": "provider unavailable", "log_path": str(root / "worker.log"),
                "failures": {"all": {"next_retry_at": "2026-02-02T11:00:00Z", "error": "provider unavailable"}},
                "maintenance_failure": {"next_retry_at": "2026-02-02T12:00:00Z", "error": "cleanup failed"},
            }
            with (
                patch("rightmemory.curation_worker.CurationWorker.status", return_value=worker),
                patch("rightmemory.learning_service.LearningService.latest_completions", return_value=latest),
            ):
                section, issues = collect_curation_section(root)

            self.assertFalse((root / ".runtime").exists())
            self.assertEqual(section.state, "needs recovery")
            self.assertIn("last Update (all): no changes at 2026-02-01T10:00:00Z", section.detail)
            self.assertIn("last Maintenance (memory): saved changes", section.detail)
            self.assertIn("automatic maintenance: on, weekly off, due", section.detail)
            self.assertIn("2026-02-02T11:00:00Z", section.detail)
            self.assertIn("2026-02-02T12:00:00Z", section.detail)
            self.assertTrue(any("cleanup failed" in issue for issue in issues))

    def test_semantic_operation_status_shows_failed_effect_as_pending(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            store = SemanticOperationStore(root)
            store.begin("update-op-1", {"role": "update", "session_id": "agent-1"})
            store.prepare_outcome(
                "update-op-1",
                output="no change",
                start_commit="base123",
                changed_paths=(),
                effects=(OperationEffect("file-view-publish"),),
            )
            store.complete_no_change("update-op-1")
            store.mark_effect(
                "update-op-1",
                "file-view-publish",
                "failed",
                error="hub offline",
            )

            section, issues = collect_semantic_operation_section(root)

        self.assertEqual(section.state, "1 effect pending")
        self.assertIn("pending effects: 1", section.detail)
        self.assertEqual(issues, ["semantic effect: update-op-1: file-view-publish: hub offline"])

    def test_collect_git_status_reports_clean_branch_and_head(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._git(root, "init")
            self._git(root, "config", "user.email", "test@example.com")
            self._git(root, "config", "user.name", "Test User")
            (root / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
            self._git(root, "add", "MEMORY.md")
            self._git(root, "commit", "-m", "initial memory")
            head = self._git(root, "rev-parse", "--short", "HEAD")
            branch = self._git(root, "branch", "--show-current")

            status = collect_git_status(root)

        self.assertEqual(status.summary, f"clean on {branch} @ {head}")
        self.assertIsNone(status.issue)

    def test_collect_git_status_reports_dirty_count(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._git(root, "init")
            self._git(root, "config", "user.email", "test@example.com")
            self._git(root, "config", "user.name", "Test User")
            (root / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
            self._git(root, "add", "MEMORY.md")
            self._git(root, "commit", "-m", "initial memory")
            (root / "MEMORY.md").write_text("# Dirty\n", encoding="utf-8")

            status = collect_git_status(root)

        self.assertIn("dirty: 1 path", status.summary)
        self.assertEqual(status.issue, "dirty worktree: 1 path")

    def test_collect_git_status_reports_unavailable_repo(self):
        with tempfile.TemporaryDirectory() as tempdir:
            status = collect_git_status(Path(tempdir))

        self.assertIn("unavailable", status.summary)
        self.assertIsNotNone(status.issue)

    def test_collect_git_status_reports_missing_root_without_crashing(self):
        with tempfile.TemporaryDirectory() as tempdir:
            status = collect_git_status(Path(tempdir) / "missing")

        self.assertIn("unavailable", status.summary)
        self.assertIn("git unavailable", status.issue)

    def test_collect_sync_status_reports_enabled_aligned_repository_without_fetching(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            branch = self._init_repo_with_upstream(root)

            with patch("rightmemory.status._run_git", wraps=status_module._run_git) as run_git:
                status = collect_sync_status(
                    root,
                    config_loader=lambda memory_root: type("SyncConfig", (), {"enabled": True})(),
                )

        self.assertTrue(status.enabled)
        self.assertEqual(status.upstream, f"origin/{branch}")
        self.assertEqual((status.ahead, status.behind), (0, 0))
        self.assertEqual(status.issues, ())
        commands = [call.args[1:] for call in run_git.call_args_list]
        self.assertFalse(any(command and command[0] in {"fetch", "pull", "push"} for command in commands))

    def test_collect_sync_status_reports_disabled_configuration(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._init_repo_with_upstream(root)

            status = collect_sync_status(
                root,
                config_loader=lambda memory_root: type("SyncConfig", (), {"enabled": False})(),
            )

        self.assertFalse(status.enabled)
        self.assertEqual((status.ahead, status.behind), (0, 0))
        self.assertEqual(status.issues, ())

    def test_collect_sync_status_reports_ahead_behind_and_diverged_repositories(self):
        cases = (
            ("ahead", (1, 0)),
            ("behind", (0, 1)),
            ("diverged", (1, 1)),
        )
        for case, expected in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tempdir:
                root = Path(tempdir)
                branch = self._init_repo_with_upstream(root)
                base = self._git(root, "rev-parse", "HEAD")
                if case in {"behind", "diverged"}:
                    (root / "REMOTE.md").write_text("remote\n", encoding="utf-8")
                    self._git(root, "add", "REMOTE.md")
                    self._git(root, "commit", "-m", "remote state")
                    self._git(root, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
                    self._git(root, "reset", "--hard", base)
                if case in {"ahead", "diverged"}:
                    (root / "LOCAL.md").write_text("local\n", encoding="utf-8")
                    self._git(root, "add", "LOCAL.md")
                    self._git(root, "commit", "-m", "local state")

                status = collect_sync_status(
                    root,
                    config_loader=lambda memory_root: type("SyncConfig", (), {"enabled": True})(),
                )

            self.assertEqual((status.ahead, status.behind), expected)

    def test_collect_sync_status_handles_missing_upstream_missing_ref_and_detached_head(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            branch = self._init_repo(root)
            config_loader = lambda memory_root: type("SyncConfig", (), {"enabled": True})()

            missing_upstream = collect_sync_status(root, config_loader=config_loader)

            self._git(root, "config", f"branch.{branch}.remote", "origin")
            self._git(root, "config", f"branch.{branch}.merge", f"refs/heads/{branch}")
            missing_ref = collect_sync_status(root, config_loader=config_loader)

            self._git(root, "checkout", "--detach")
            detached = collect_sync_status(root, config_loader=config_loader)

        self.assertIsNone(missing_upstream.upstream)
        self.assertIsNone(missing_upstream.ahead)
        self.assertTrue(any("upstream" in issue for issue in missing_upstream.issues))
        self.assertEqual(missing_ref.upstream, f"origin/{branch}")
        self.assertIsNone(missing_ref.behind)
        self.assertIn("missing", missing_ref.divergence_error)
        self.assertIsNone(detached.upstream)
        self.assertIn("detached", detached.divergence_error)

    def test_collect_sync_status_reports_missing_successful_failed_and_malformed_state(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._init_repo_with_upstream(root)
            config_loader = lambda memory_root: type("SyncConfig", (), {"enabled": True})()
            state_path = root / ".runtime" / "sync" / "state.json"

            missing = collect_sync_status(root, config_loader=config_loader)

            state_path.parent.mkdir(parents=True)
            state_path.write_text(
                json.dumps(
                    {
                        "last_successful_pull_at": "2026-07-24T08:00:00+00:00",
                        "last_status": "synced",
                        "last_message": "local memory is current",
                        "last_files": ["MEMORY.md"],
                    }
                ),
                encoding="utf-8",
            )
            successful = collect_sync_status(root, config_loader=config_loader)

            state_path.write_text(
                json.dumps(
                    {
                        "last_failure_at": "2026-07-24T09:00:00+00:00",
                        "last_status": "offline",
                        "last_message": "sync offline: git fetch failed",
                        "last_files": [],
                    }
                ),
                encoding="utf-8",
            )
            failed = collect_sync_status(root, config_loader=config_loader)

            state_path.write_text("{not json", encoding="utf-8")
            malformed = collect_sync_status(root, config_loader=config_loader)

        self.assertIsNone(missing.last_status)
        self.assertEqual(successful.last_status, "synced")
        self.assertEqual(successful.last_at, "2026-07-24T08:00:00+00:00")
        self.assertEqual(successful.last_message, "local memory is current")
        self.assertEqual(successful.last_files, ("MEMORY.md",))
        self.assertEqual(failed.last_status, "offline")
        self.assertEqual(failed.last_at, "2026-07-24T09:00:00+00:00")
        self.assertIn("fetch failed", failed.last_message)
        self.assertIsNotNone(malformed.last_error)
        self.assertTrue(any("sync state error" in issue for issue in malformed.issues))

    def test_collect_sync_status_surfaces_unreadable_state_without_crashing(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._init_repo_with_upstream(root)

            status = collect_sync_status(
                root,
                config_loader=lambda memory_root: type("SyncConfig", (), {"enabled": True})(),
                state_reader=lambda memory_root: (_ for _ in ()).throw(OSError("denied")),
            )

        self.assertIn("OSError: denied", status.last_error)
        self.assertTrue(any("sync state error" in issue for issue in status.issues))

    def test_read_log_preview_prefers_recent_failure_line(self):
        with tempfile.TemporaryDirectory() as tempdir:
            log = Path(tempdir) / "sync.log"
            log.write_text(
                "[2026-05-29T08:00:00+00:00] rightmemory sync cycle\n"
                "ordinary success message\n"
                "rightmemory sync cycle failed: RuntimeError: boom\n"
                "rightmemory sync watch stopped\n",
                encoding="utf-8",
            )

            preview = read_log_preview(log)

        self.assertEqual(preview, "rightmemory sync cycle failed: RuntimeError: boom")

    def test_read_log_preview_ignores_old_failure_before_later_event(self):
        with tempfile.TemporaryDirectory() as tempdir:
            log = Path(tempdir) / "sync.log"
            log.write_text(
                "[2026-05-29T08:00:00+00:00] rightmemory sync cycle\n"
                "rightmemory sync cycle failed: RuntimeError: old boom\n"
                "[2026-05-29T09:00:00+00:00] rightmemory sync cycle\n"
                "## Sync Cycle Complete\n"
                "Validation: Passed\n"
                "Commit: abc1234\n",
                encoding="utf-8",
            )

            preview = read_log_preview(log)

        self.assertEqual(preview, "## Sync Cycle Complete\nValidation: Passed\nCommit: abc1234")

    def test_read_log_preview_uses_bounded_tail(self):
        with tempfile.TemporaryDirectory() as tempdir:
            log = Path(tempdir) / "sync.log"
            log.write_text(
                "rightmemory sync check failed: ancient\n"
                + ("ordinary success message\n" * 4000)
                + "latest success\n",
                encoding="utf-8",
            )

            preview = read_log_preview(log)

        self.assertIn("latest success", preview)
        self.assertNotIn("ancient", preview)

    def test_read_log_preview_caps_long_preview(self):
        with tempfile.TemporaryDirectory() as tempdir:
            log = Path(tempdir) / "sync.log"
            log.write_text("x" * 400 + "\n", encoding="utf-8")

            preview = read_log_preview(log)

        self.assertEqual(len(preview), 300)

    def test_format_status_dashboard_renders_grouped_sections(self):
        dashboard = DashboardStatus(
            root=Path("/memory/root"),
            git=GitStatus(summary="clean on main @ abc1234"),
            sync=SyncStatus(
                enabled=True,
                upstream="origin/rightmemory-v2",
                ahead=0,
                behind=0,
                last_status="synced",
                last_at="2026-07-24T08:00:00+00:00",
                last_message="local memory is current",
                last_files=("MEMORY.md",),
            ),
            watches=[
                SectionStatus(
                    name="sync",
                    state="running pid 123",
                    log_path=".runtime/watch/sync.log",
                    last="completed one cycle",
                ),
            ],
            curation=SectionStatus(
                name="update",
                state="worker: idle",
                detail="pending: 0 candidates across 0 sessions\nstate: .runtime/async/update",
            ),
            issues=["sync failed"],
        )

        output = format_status_dashboard(dashboard)

        self.assertIn(f"RightMemory\n  root: {Path('/memory/root')}\n  git: clean on main @ abc1234", output)
        self.assertIn("Sync\n  enabled: yes", output)
        self.assertIn("upstream: origin/rightmemory-v2", output)
        self.assertIn("divergence: ahead 0, behind 0 (last fetched)", output)
        self.assertIn("last: synced at 2026-07-24T08:00:00+00:00", output)
        self.assertIn("message: local memory is current", output)
        self.assertIn("files: MEMORY.md", output)
        self.assertIn("Managed Watches", output)
        self.assertIn("sync: running pid 123", output)
        self.assertIn("Curation", output)
        self.assertIn("state: .runtime/async/update", output)
        self.assertNotIn("log: .runtime/async/update", output)
        self.assertIn("Recent Issues\n  sync failed", output)

    def test_format_status_dashboard_marks_missing_logs(self):
        dashboard = DashboardStatus(
            root=Path("/memory/root"),
            git=GitStatus(summary="clean on main @ abc1234"),
            watches=[
                SectionStatus(
                    name="sync",
                    state="stopped",
                    log_path=".runtime/watch/sync.log",
                    log_missing=True,
                ),
            ],
        )

        output = format_status_dashboard(dashboard)

        self.assertIn("log: .runtime/watch/sync.log (missing)", output)

    def test_format_status_dashboard_renders_recovery_hints_for_known_issue_shapes(self):
        dashboard = DashboardStatus(
            root=Path("/memory/root"),
            git=GitStatus(summary="dirty: 1 path", issue="dirty worktree: 1 path"),
            issues=[
                "curation: provider error",
                "git unavailable: not a git repository",
                "sync: stale pid 456",
                "sync: running outside manager",
                "sync: watch status error: ValueError: bad state",
                "sync: rightmemory sync check failed: RuntimeError: boom",
                "sync config error: ValueError: bad sync config",
                "managed watches: status error: RuntimeError: collector failed",
            ],
        )

        output = format_status_dashboard(dashboard)

        self.assertIn("Recovery", output)
        expected_hints = [
            "curation: inspect `rightmemory curate status`; resume the indicated task or wake the configured worker",
            "git: inspect with `git status --short`; resolve local changes before automatic writes continue",
            "git: inspect the configured memory root and repair Git before retrying",
            "sync: run `rightmemory watch restart sync`",
            "sync: stop the foreground process directly, then run `rightmemory watch start sync`",
            "sync: rerun `rightmemory status`; inspect watch state if it persists",
            "sync: inspect the shown log path, then run `rightmemory watch restart sync` when appropriate",
            "sync: fix `rightmemory.toml`, then rerun `rightmemory status`",
            "managed watches: rerun `rightmemory status`; inspect watch state if it persists",
        ]
        for hint in expected_hints:
            self.assertIn(f"  {hint}", output)

    def test_format_status_dashboard_omits_recovery_when_no_hints_exist(self):
        dashboard = DashboardStatus(
            root=Path("/memory/root"),
            git=GitStatus(summary="clean on main @ abc1234"),
            issues=["plain informational issue without known recovery"],
        )

        output = format_status_dashboard(dashboard)

        self.assertIn("Recent Issues", output)
        self.assertNotIn("Recovery", output)

    def test_collect_managed_watches_keeps_sync_watcher_state_and_log_preview(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            log = root / ".runtime" / "watch" / "sync.log"
            log.parent.mkdir(parents=True)
            log.write_text("completed one cycle\n", encoding="utf-8")
            watches, issues = collect_managed_watch_sections(
                root,
                watch_status_reader=lambda _, name: ManagedWatchStatus(name, "running", 123, log),
            )

        self.assertEqual([watch.name for watch in watches], ["sync"])
        [sync] = watches
        self.assertEqual(sync.state, "running pid 123")
        self.assertEqual(sync.last, "completed one cycle")
        self.assertEqual(issues, [])

    def test_collect_managed_watches_surfaces_failure_preview_as_issue(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            log = root / ".runtime" / "watch" / "sync.log"
            log.parent.mkdir(parents=True)
            log.write_text("rightmemory sync check failed: RuntimeError: boom\n", encoding="utf-8")

            watches, issues = collect_managed_watch_sections(
                root,
                watch_status_reader=lambda _, name: ManagedWatchStatus(name, "stopped", None, log),
            )

        [sync] = watches
        self.assertEqual(sync.last, "rightmemory sync check failed: RuntimeError: boom")
        self.assertIn("sync: rightmemory sync check failed: RuntimeError: boom", issues)

    def test_collect_managed_watches_does_not_surface_zero_failed_counter_as_issue(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            log = root / ".runtime" / "watch" / "sync.log"
            log.parent.mkdir(parents=True)
            log.write_text(
                "[2026-05-29T15:00:00+00:00] rightmemory sync scan\n"
                "processed: 0\n"
                "retried: 0\n"
                "failed: 0\n",
                encoding="utf-8",
            )
            watches, issues = collect_managed_watch_sections(
                root,
                watch_status_reader=lambda _, name: ManagedWatchStatus(name, "running", 123, log),
            )

        [sync] = watches
        self.assertIn("failed: 0", sync.last)
        self.assertNotIn("sync: failed: 0", issues)

    def test_collect_managed_watches_does_not_surface_graceful_stop_notice_as_issue(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            log = root / ".runtime" / "watch" / "sync.log"
            log.parent.mkdir(parents=True)
            log.write_text("rightmemory sync watch stopping after current work\n", encoding="utf-8")
            watches, issues = collect_managed_watch_sections(
                root,
                watch_status_reader=lambda _, name: ManagedWatchStatus(name, "stopped", None, log),
            )

        [sync] = watches
        self.assertEqual(sync.last, "rightmemory sync watch stopping after current work")
        self.assertEqual(issues, [])

    def test_collect_managed_watches_ignores_retired_cleanup_records(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_dir = root / ".runtime" / "watch"
            watch_dir.mkdir(parents=True)
            pid_path = watch_dir / "agent-cli-cleanup.pid"
            pid_path.write_text("30944\n", encoding="utf-8")
            (watch_dir / "agent-cli-cleanup.log").write_text(
                "rightmemory agent-cli cleanup failed: old failure\n", encoding="utf-8"
            )
            watches, issues = collect_managed_watch_sections(root)
            self.assertNotIn("agent-cli-cleanup", [watch.name for watch in watches])
            self.assertEqual(issues, [])
            self.assertEqual(pid_path.read_text(encoding="utf-8"), "30944\n")
            self.assertIsNone(status_module._watch_recovery_hint("agent-cli-cleanup: stale pid 30944"))

    def test_collect_managed_watches_default_reader_does_not_create_lock_files(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_dir = root / ".runtime" / "watch"
            watch_dir.mkdir(parents=True)

            watches, issues = collect_managed_watch_sections(
                root,
            )

            self.assertEqual(
                [watch.name for watch in watches],
                ["sync"],
            )
            self.assertEqual(issues, [])
            self.assertFalse((watch_dir / "sync.lock").exists())
            self.assertFalse((watch_dir / "agent-cli-cleanup.lock").exists())

    def test_collect_status_aggregates_sections_and_issues(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._git(root, "init")
            self._git(root, "config", "user.email", "test@example.com")
            self._git(root, "config", "user.name", "Test User")
            (root / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
            self._git(root, "add", "MEMORY.md")
            self._git(root, "commit", "-m", "initial memory")

            dashboard = collect_status(
                root,
                sync_collector=lambda memory_root: SyncStatus(
                    enabled=True,
                    upstream="origin/main",
                    ahead=0,
                    behind=0,
                ),
                watch_collector=lambda memory_root: (
                    [SectionStatus(name="sync", state="stale pid 42", issue="sync: stale pid 42")],
                    ["sync: stale pid 42"],
                ),
            )

        self.assertEqual(dashboard.root, root)
        self.assertEqual(dashboard.sync.upstream, "origin/main")
        self.assertEqual(len(dashboard.watches), 1)
        self.assertEqual(dashboard.curation.name, "curation")
        self.assertIn("sync: stale pid 42", dashboard.issues)

    def test_collect_status_does_not_create_runtime_state_or_run_network_git_commands(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._init_repo_with_upstream(root)
            marker = SemanticOperationStore(root)._outstanding_path("interrupted-start")
            marker.parent.mkdir(parents=True)
            marker.write_text(json.dumps({"operation_id": "interrupted-start"}), encoding="utf-8")
            before = sorted(path.relative_to(root) for path in root.rglob("*"))

            with patch("rightmemory.status._run_git", wraps=status_module._run_git) as run_git:
                status = collect_status(
                    root,
                    watch_collector=lambda memory_root: ([], []),
                )

            after = sorted(path.relative_to(root) for path in root.rglob("*"))

        self.assertEqual(after, before)
        self.assertIsNone(status.curation.issue)
        self.assertEqual(status.operations.state, "settled")
        commands = [call.args[1:] for call in run_git.call_args_list]
        self.assertFalse(any(command and command[0] in {"fetch", "pull", "push"} for command in commands))

    def test_status_git_commands_disable_optional_locks_and_prompts(self):
        completed = subprocess.CompletedProcess(["git", "status"], 0, "", "")
        with patch("rightmemory.status.subprocess.run", return_value=completed) as run:
            status_module._run_git(Path("/memory/root"), "status", "--short")

        env = run.call_args.kwargs["env"]
        self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_ASKPASS"], "true")


    def _git(self, root: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            text=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if result.returncode != 0:
            self.fail(f"git {' '.join(args)} failed:\n{result.stderr}")
        return result.stdout.strip()

    def _init_repo(self, root: Path) -> str:
        self._git(root, "init")
        self._git(root, "config", "user.email", "test@example.com")
        self._git(root, "config", "user.name", "Test User")
        (root / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        self._git(root, "add", "MEMORY.md")
        self._git(root, "commit", "-m", "initial memory")
        return self._git(root, "branch", "--show-current")

    def _init_repo_with_upstream(self, root: Path) -> str:
        branch = self._init_repo(root)
        self._git(root, "remote", "add", "origin", "https://example.invalid/rightmemory.git")
        self._git(root, "config", f"branch.{branch}.remote", "origin")
        self._git(root, "config", f"branch.{branch}.merge", f"refs/heads/{branch}")
        self._git(root, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
        return branch


if __name__ == "__main__":
    unittest.main()

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rightmemory.cli import (
    _daemon_stdio_json,
    _finish_sync_repair,
    _handle_json_request,
    _run_active_sync_reconciler,
    _sleep_with_refresh_check,
    _turn_parser,
    cli_main,
    main,
)
from rightmemory.config import RuntimeConfig, SyncConfig
from rightmemory.doctor import DoctorCheck
from rightmemory.hub.store import HubStore
from rightmemory.semantic_operation import OperationEffect, SemanticOperationStore
from rightmemory.share_results import ShareOperationResult
from rightmemory.shared_view_files import FileViewPullResult
from rightmemory.shared_view_models import SharedViewConnection, SharedViewTarget, load_shared_view_credential, save_connections
from rightmemory.watch import MANAGED_WATCH_TARGETS, WATCH_COMMANDS, _process_command, _write_pid, watch_stop_path
class FakeRuntime:
    def __init__(self, config=None):
        self.config = config
        self.session_turns = []
        self.last_write_result = None

    def run_turn(self, message: str, *, operation_id=None) -> str:
        return f"handled: {message}"

    def run_session_turn(self, session_id: str, message: str, **_kwargs) -> str:
        self.session_turns.append((session_id, message))
        return f"session {session_id}: {message}"

    def cleanup(self):
        pass


class CliEntrypointTests(unittest.TestCase):
    def test_refresh_sleep_never_exceeds_requested_duration_when_clock_moves_backward(self):
        refresh = Mock()
        refresh.changed.return_value = False
        with (
            patch("rightmemory.cli.time.monotonic", side_effect=[1000.0000001, 1000.0]),
            patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt) as sleep,
            patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
            self.assertRaises(KeyboardInterrupt),
        ):
            _sleep_with_refresh_check(60, refresh)
        sleep.assert_called_once_with(60)

    def test_cli_main_reports_expected_errors_without_traceback(self):
        stderr = io.StringIO()

        with patch("rightmemory.cli.main", side_effect=ValueError("hub request failed: HTTP 404")), patch("sys.stderr", stderr):
            result = cli_main(["shared-view", "accept-invite", "https://hub.example.test/i/revoked"])

        self.assertEqual(result, 1)
        self.assertEqual(stderr.getvalue(), "error: hub request failed: HTTP 404\n")
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_sync_finisher_loads_runtime_for_pending_state_without_result_id(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            operation_id = f"sync-repair-{'e' * 64}"
            store = SemanticOperationStore(root)
            store.begin(operation_id, {"kind": "sync-repair", "role": "sync-reconciler"})
            store.prepare_outcome(
                operation_id,
                output='{"files":[],"message":"published","status":"synced"}',
                start_commit="base123",
                changed_paths=("MEMORY.md",),
                effects=(OperationEffect("session-state"),),
                metadata={"candidate_commit": "tip456"},
            )
            store.complete_commit(operation_id, "tip456")
            result = type(
                "Result",
                (),
                {"status": "fresh", "message": "fresh", "files": [], "operation_id": None},
            )()

            with (
                patch("rightmemory.cli.load_config", return_value=object()),
                patch("rightmemory.cli.RightMemoryRuntime") as runtime_class,
            ):
                _finish_sync_repair(root, result)

            runtime_class.return_value._finish_sync_repair.assert_called_once_with(result)
            runtime_class.return_value.cleanup.assert_called_once_with()


class ShareCliTests(unittest.TestCase):
    def test_share_create_dispatches_to_create_share(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.create_share", return_value="created share auth-api") as create,
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "share",
                        "create",
                        "auth-api",
                        "--title",
                        "Auth API",
                        "--provider",
                        "alice",
                        "--hub-url",
                        "https://hub.example.test",
                        "--credential-id",
                        "alice-publish",
                        "--file",
                        "Expose auth API integration context.",
                        "--question",
                        "Let frontend agents ask auth questions.",
                        "--question-base-url",
                        "https://provider.example.test",
                    ]
                )

        self.assertEqual(result, 0)
        self.assertIn("created share auth-api", stdout.getvalue())
        create.assert_called_once()
        self.assertEqual(create.call_args.args[:2], (root, "auth-api"))
        self.assertEqual(create.call_args.kwargs["provider_id"], "alice")
        self.assertEqual(create.call_args.kwargs["file_intent"], "Expose auth API integration context.")

    def test_share_publish_dispatches_to_publish_share(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch(
                    "rightmemory.cli.publish_share",
                    return_value="published share auth-api\ninvitation_url\thttps://hub/i/share/token",
                ) as publish,
                patch("sys.stdout", stdout),
            ):
                result = main(["share", "publish", "auth-api", "--label", "frontend"])

        self.assertEqual(result, 0)
        publish.assert_called_once_with(
            root,
            "auth-api",
            label="frontend",
            expires_at=None,
            git_url=None,
            git_branch=None,
            push=True,
        )
        self.assertIn("https://hub/i/share/token", stdout.getvalue())

    def test_share_publish_no_push_dispatches_to_publish_share(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.publish_share", return_value="published share auth-api") as publish,
                patch("sys.stdout", stdout),
            ):
                result = main(["share", "publish", "auth-api", "--no-push"])

        self.assertEqual(result, 0)
        publish.assert_called_once_with(
            root,
            "auth-api",
            label=None,
            expires_at=None,
            git_url=None,
            git_branch=None,
            push=False,
        )

    def test_share_create_request_dispatches_to_create_share(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch(
                    "rightmemory.cli.create_share",
                    return_value="auth-api provider draft capability=both\n\nBuilder summary:\nBuilt it.\n",
                ) as create,
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "share",
                        "create",
                        "auth-api",
                        "--provider",
                        "alice",
                        "--hub-url",
                        "https://hub.example.test",
                        "--credential-id",
                        "alice-publish",
                        "--request",
                        "Share auth API context and allow live questions.",
                        "--capability",
                        "both",
                        "--question-base-url",
                        "https://provider.example.test",
                    ]
                )

        self.assertEqual(result, 0)
        create.assert_called_once()
        self.assertIsNone(create.call_args.kwargs["title"])
        self.assertEqual(create.call_args.kwargs["request"], "Share auth API context and allow live questions.")
        self.assertEqual(create.call_args.kwargs["capability"], "both")
        self.assertIn("Built it.", stdout.getvalue())

    def test_share_create_git_request_dispatches_to_create_share(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch(
                    "rightmemory.cli.create_share",
                    return_value="auth-api provider draft capability=file_context\n",
                ) as create,
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "share",
                        "create",
                        "auth-api",
                        "--provider",
                        "alice",
                        "--request",
                        "Share auth API context.",
                        "--git",
                        "https://github.com/user/repo.git",
                        "--branch",
                        "gh-pages",
                    ]
                )

        self.assertEqual(result, 0)
        create.assert_called_once()
        self.assertIsNone(create.call_args.kwargs["hub_url"])
        self.assertIsNone(create.call_args.kwargs["credential_id"])
        self.assertEqual(create.call_args.kwargs["git_url"], "https://github.com/user/repo.git")
        self.assertEqual(create.call_args.kwargs["git_branch"], "gh-pages")
        self.assertEqual(create.call_args.kwargs["capability"], "auto")

    def test_share_revise_dispatches_to_revise_share(self):
        stdout = io.StringIO()
        expected = ShareOperationResult(
            share_id="auth-api",
            title="Auth API",
            role="provider",
            state="draft",
            capability="live_questions",
            builder_final_message="Updated scope.",
            next_action="rightmemory share approve auth-api",
        )
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.revise_share", return_value=expected) as revise,
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "share",
                        "revise",
                        "auth-api",
                        "--capability",
                        "live-questions",
                        "Only answer refresh token questions.",
                    ]
                )

        self.assertEqual(result, 0)
        revise.assert_called_once_with(
            root,
            "auth-api",
            "Only answer refresh token questions.",
            capability="live-questions",
            question_base_url=None,
        )
        self.assertIn("Updated scope.", stdout.getvalue())
        self.assertIn("rightmemory share approve auth-api", stdout.getvalue())

    def test_share_join_dispatches_to_join_share(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.join_share", return_value="joined share auth-api") as join,
                patch("sys.stdout", stdout),
            ):
                result = main(["share", "join", "https://hub.example.test/i/share/token", "--consumer-label", "frontend"])

        self.assertEqual(result, 0)
        join.assert_called_once_with(root, "https://hub.example.test/i/share/token", consumer_label="frontend")
        self.assertIn("joined share auth-api", stdout.getvalue())


class JsonRequestTests(unittest.TestCase):
    def test_handle_json_request(self):
        response = _handle_json_request(FakeRuntime(), {"message": "hello"})

        self.assertEqual(response, {"type": "assistant", "message": "handled: hello"})

    def test_automatic_writer_json_request_requires_reusable_operation_id(self):
        runtime = FakeRuntime(type("Config", (), {"role": "update"})())

        with self.assertRaisesRegex(ValueError, "require string field: operation_id"):
            _handle_json_request(runtime, {"message": "dream"})

    def test_json_request_passes_operation_id_to_runtime_and_returns_it(self):
        calls = []

        class Runtime(FakeRuntime):
            def run_turn(self, message: str, *, operation_id=None) -> str:
                calls.append((message, operation_id))
                return "saved"

        runtime = Runtime(type("Config", (), {"role": "update"})())
        response = _handle_json_request(
            runtime,
            {"message": "dream", "operation_id": "daemon-dream-1"},
        )

        self.assertEqual(calls, [("dream", "daemon-dream-1")])
        self.assertEqual(response["operation_id"], "daemon-dream-1")

    def test_handle_json_request_requires_message(self):
        with self.assertRaises(ValueError):
            _handle_json_request(FakeRuntime(), {})

    def test_daemon_stdio_json_handles_json_lines(self):
        stdin = io.StringIO('{"message":"hello"}\n\n{"bad":true}\n')
        stdout = io.StringIO()

        with patch("sys.stdin", stdin), patch("sys.stdout", stdout):
            result = _daemon_stdio_json(FakeRuntime())

        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(result, 0)
        self.assertEqual(lines[0], {"type": "assistant", "message": "handled: hello"})
        self.assertEqual(lines[1]["type"], "error")

    def test_main_loads_retrieve_role(self):
        roles = []

        def fake_load_config(role, **kwargs):
            roles.append(role)
            return object()

        with patch("rightmemory.cli.load_config", fake_load_config), patch("rightmemory.cli.RightMemoryRuntime", FakeRuntime):
            result = main(["retrieve", "daemon", "--stdio-json"])

        self.assertEqual(result, 0)
        self.assertEqual(roles, ["retrieve"])

    def test_main_global_profile_selects_registered_root(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            default_root = Path(tempdir) / "default"
            profile_root = Path(tempdir) / "project-memory"
            profile_root.mkdir(parents=True)
            default_root.mkdir()
            (default_root / "profiles.toml").write_text(
                f"[profiles.alpha]\nroot = {json.dumps(str(profile_root))}\n",
                encoding="utf-8",
            )

            def fake_load_config(role, **kwargs):
                self.assertEqual(kwargs.get("memory_root"), profile_root)
                return type("Config", (), {"memory_root": profile_root})()

            with (
                patch("rightmemory.cli.default_memory_root", return_value=default_root),
                patch("rightmemory.cli.load_config", fake_load_config),
                patch("rightmemory.cli.RightMemoryRuntime", FakeRuntime),
                patch("sys.stdout", stdout),
            ):
                result = main(["--profile", "alpha", "retrieve", "--session", "s1", "hello"])

        self.assertEqual(result, 0)
        self.assertIn("session s1: hello", stdout.getvalue())

    def test_main_project_binding_selects_registered_root(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            default_root = Path(tempdir) / "default"
            profile_root = Path(tempdir) / "profile-root"
            project = Path(tempdir) / "project"
            project.mkdir()
            default_root.mkdir()
            (default_root / "profiles.toml").write_text(
                f"[profiles.alpha]\nroot = {json.dumps(str(profile_root))}\n",
                encoding="utf-8",
            )
            (project / ".rightmemory-profile").write_text("alpha\n", encoding="utf-8")

            def fake_load_config(role, **kwargs):
                self.assertEqual(kwargs.get("memory_root"), profile_root)
                return type("Config", (), {"memory_root": profile_root})()

            with (
                patch("rightmemory.cli.default_memory_root", return_value=default_root),
                patch("rightmemory.cli.Path.cwd", return_value=project),
                patch("rightmemory.cli.load_config", fake_load_config),
                patch("rightmemory.cli.RightMemoryRuntime", FakeRuntime),
                patch("sys.stdout", stdout),
            ):
                result = main(["retrieve", "--session", "s1", "hello"])

        self.assertEqual(result, 0)
        self.assertIn("session s1: hello", stdout.getvalue())

    def test_build_file_cli_runs_builder_agent(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.run_file_view_builder", return_value="built file view auth-api-files") as builder,
                patch("sys.stdout", stdout),
            ):
                result = main([
                    "shared-view",
                    "build-file",
                    "auth-api-files",
                    "Expose",
                    "auth",
                    "API",
                    "context",
                    "--title",
                    "Auth API Files",
                    "--hub-url",
                    "https://hub.example.test",
                    "--credential-id",
                    "alice-publish",
                ])

        self.assertEqual(result, 0)
        self.assertEqual(builder.call_args.kwargs["intent"], "Expose auth API context")
        self.assertEqual(builder.call_args.kwargs["hub_url"], "https://hub.example.test")
        self.assertEqual(builder.call_args.kwargs["credential_id"], "alice-publish")
        self.assertIn("built file view", stdout.getvalue())

    def test_build_question_cli_runs_builder_agent(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.run_question_view_builder", return_value="built question view auth-api-ask") as builder,
                patch("sys.stdout", stdout),
            ):
                result = main([
                    "shared-view",
                    "build-question",
                    "auth-api-ask",
                    "Let",
                    "frontend",
                    "agents",
                    "ask",
                    "auth",
                    "questions",
                    "--title",
                    "Auth API Questions",
                ])

        self.assertEqual(result, 0)
        self.assertEqual(builder.call_args.kwargs["intent"], "Let frontend agents ask auth questions")
        self.assertIn("built question view", stdout.getvalue())

    def test_shared_view_refresh_file_invokes_maintenance_entrypoint(self):
        calls = []

        def fake_refresh(memory_root, view_id, *, force=False, publish=False):
            calls.append((memory_root, view_id, force, publish))
            return "refreshed file view auth-api-files"

        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.refresh_file_view", side_effect=fake_refresh),
                patch("sys.stdout", stdout),
            ):
                result = main([
                    "shared-view",
                    "refresh-file",
                    "auth-api-files",
                    "--force",
                    "--publish",
                ])

        self.assertEqual(result, 0)
        self.assertEqual(calls, [(root, "auth-api-files", True, True)])
        self.assertIn("refreshed file view auth-api-files", stdout.getvalue())

    def test_shared_view_approve_cli_dispatches_by_type(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.approve_file_view", return_value="approved file view auth-api-files") as approve,
                patch("sys.stdout", stdout),
            ):
                result = main(["shared-view", "approve", "auth-api-files", "--type", "file"])

        self.assertEqual(result, 0)
        approve.assert_called_once_with(root, "auth-api-files")
        self.assertIn("approved file view", stdout.getvalue())

    def test_shared_view_pull_cli_dispatches_file_view(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.pull_file_view", return_value=FileViewPullResult("auth-api-files", "pulled", "file view pulled")) as pull,
                patch("sys.stdout", stdout),
            ):
                result = main(["shared-view", "pull", "auth-api-files"])

        self.assertEqual(result, 0)
        pull.assert_called_once_with(root, "auth-api-files")
        self.assertIn("file view pulled", stdout.getvalue())

    def test_shared_view_status_cli_reports_file_import_state(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            save_connections(
                root,
                {
                    "auth-api-files": SharedViewConnection(
                        heading_id="auth-api-files",
                        view_type="file",
                        ref="rightmemory://mf/auth-api-files",
                        target=SharedViewTarget(
                            kind="http-file",
                            base_url="https://hub.example.test",
                            credential_id="http-auth-api-files",
                        ),
                    )
                },
            )
            package = root / ".runtime" / "shared_views" / "imports" / "auth-api-files"
            imported = package / "dist"
            imported.mkdir(parents=True)
            (package / "view.md").write_text("# Auth API Files\n", encoding="utf-8")
            (package / "recipe.toml").write_text(
                'version = 1\nview_id = "auth-api-files"\nkind = "file"\n',
                encoding="utf-8",
            )
            (package / "rightmemory-shared-view.toml").write_text(
                'version = 2\nview_id = "auth-api-files"\nkind = "file"\n',
                encoding="utf-8",
            )
            (imported / "MEMORY.md").write_text(
                "# Auth API {#auth-api} → []\n\nPublished context.\n",
                encoding="utf-8",
            )
            (imported / "manifest.toml").write_text(
                'version = 2\nview_id = "auth-api-files"\n'
                'document_kind = "rightmemory-memory"\n',
                encoding="utf-8",
            )

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("sys.stdout", stdout),
            ):
                result = main(["shared-view", "status", "auth-api-files"])

        self.assertEqual(result, 0)
        self.assertEqual(
            stdout.getvalue().strip(),
            "auth-api-files\tfile\thttp-file\timported\tfile view import is available",
        )

    def test_shared_view_ask_cli_dispatches_question_view(self):
        calls = []

        def fake_ask(memory_root, heading_id, question):
            calls.append((memory_root, heading_id, question))
            return "Shared question: auth-api-ask\nStatus: answered\nAnswer: Use token_expires_at.\n"

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.ask_question_view", side_effect=fake_ask),
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                result = main(["shared-view", "ask", "auth-api-ask", "How", "do", "tokens", "refresh?"])

        self.assertEqual(result, 0)
        self.assertEqual(calls[0], (root, "auth-api-ask", "How do tokens refresh?"))
        self.assertIn("Status: answered", stdout.getvalue())

    def test_shared_view_publish_question_cli_dispatches_question_publisher(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch(
                    "rightmemory.cli.publish_question_view",
                    return_value="published question view auth-api-ask\ninvitation_url\thttps://hub.example.test/i/invite-token",
                ) as publish,
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "shared-view",
                        "publish-question",
                        "auth-api-ask",
                        "--hub-url",
                        "https://hub.example.test",
                        "--credential-id",
                        "alice-publish",
                        "--question-base-url",
                        "https://provider.example.test",
                        "--label",
                        "frontend",
                        "--expires-at",
                        "2026-07-01T00:00:00+00:00",
                    ]
                )

        self.assertEqual(result, 0)
        publish.assert_called_once_with(
            root,
            "auth-api-ask",
            hub_url="https://hub.example.test",
            credential_id="alice-publish",
            question_base_url="https://provider.example.test",
            label="frontend",
            expires_at="2026-07-01T00:00:00+00:00",
        )
        self.assertIn("invitation_url", stdout.getvalue())

    def test_shared_view_invite_cli_dispatches_file_view_inviter(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch(
                    "rightmemory.cli.invite_file_view",
                    return_value="invited file view auth-api-files\ninvitation_url\thttps://hub.example.test/i/invite-token",
                ) as invite,
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "shared-view",
                        "invite",
                        "auth-api-files",
                        "--hub-url",
                        "https://hub.example.test",
                        "--credential-id",
                        "alice-publish",
                        "--label",
                        "frontend",
                        "--expires-at",
                        "2026-07-01T00:00:00+00:00",
                    ]
                )

        self.assertEqual(result, 0)
        invite.assert_called_once_with(
            root,
            "auth-api-files",
            hub_url="https://hub.example.test",
            credential_id="alice-publish",
            label="frontend",
            expires_at="2026-07-01T00:00:00+00:00",
        )
        self.assertIn("invitation_url", stdout.getvalue())

    def test_shared_view_legacy_commands_are_removed(self):
        for command in ("define", "build", "export", "publish", "publish-http", "retrieve", "accept"):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit):
                    main(["shared-view", command])

    def test_shared_view_list_cli_prints_connections(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            save_connections(
                root,
                {
                    "auth-api-files": SharedViewConnection(
                        heading_id="auth-api-files",
                        view_type="file",
                        ref="rightmemory://mf/auth-api-files",
                        relationship="human",
                        maintainer="Alice",
                        description="Auth API file context",
                    )
                },
            )

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("sys.stdout", stdout),
            ):
                result = main(["shared-view", "list"])

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue().strip(), "auth-api-files\tfile\thuman\tAlice\tAuth API file context")

    def test_shared_view_note_cli_requires_confirmation_for_human_connection(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            save_connections(
                root,
                {
                    "auth-api-files": SharedViewConnection(
                        heading_id="auth-api-files",
                        view_type="file",
                        ref="rightmemory://mf/auth-api-files",
                        relationship="human",
                        maintainer="Alice",
                    )
                },
            )

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("sys.stdout", stdout),
            ):
                result = main(["shared-view", "note", "auth-api-files", "Docs", "are", "stale"])

        self.assertEqual(result, 0)
        self.assertIn("confirmation required", stdout.getvalue())

    def test_shared_view_accept_invite_cli_dispatches_http_urls(self):
        stdout = io.StringIO()
        events = []

        class FakeMemoryWriteLock:
            def __init__(self, memory_root):
                self.memory_root = memory_root

            def __enter__(self):
                events.append(("lock_enter", self.memory_root))
                return self

            def __exit__(self, exc_type, exc, traceback):
                events.append(("lock_exit", exc_type))

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)

            def fake_accept_http(memory_root, invitation_url, **kwargs):
                events.append(("accept_http", memory_root, invitation_url, kwargs["heading_id"]))
                return "accepted shared view remote-auth"

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.MemoryWriteLock", FakeMemoryWriteLock),
                patch("rightmemory.cli.accept_http_shared_view_invitation", side_effect=fake_accept_http),
                patch("sys.stdout", stdout),
            ):
                result = main([
                    "shared-view",
                    "accept-invite",
                    "https://hub.example.test/i/invite-token",
                    "--heading-id",
                    "remote-auth",
                ])

        self.assertEqual(result, 0)
        self.assertEqual(
            events,
            [
                ("lock_enter", root),
                ("accept_http", root, "https://hub.example.test/i/invite-token", "remote-auth"),
                ("lock_exit", None),
            ],
        )
        self.assertIn("accepted shared view remote-auth", stdout.getvalue())

    def test_shared_view_credential_set_stores_secret_in_runtime(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("sys.stdout", stdout),
                patch("sys.stdin", io.StringIO("secret-token\n")),
            ):
                result = main(
                    [
                        "shared-view",
                        "credential",
                        "set",
                        "alice-publish",
                        "--kind",
                        "http-publish",
                        "--hub-url",
                        "https://hub.example.test",
                        "--provider",
                        "alice",
                        "--token-stdin",
                    ]
                )

            credential = load_shared_view_credential(root, "alice-publish")

        self.assertEqual(result, 0)
        self.assertEqual(credential["kind"], "http-publish")
        self.assertEqual(credential["token"], "secret-token")
        self.assertEqual(credential["base_url"], "https://hub.example.test")
        self.assertEqual(credential["provider_id"], "alice")
        self.assertIn("saved shared view credential alice-publish", stdout.getvalue())

    def test_shared_view_credential_set_can_read_token_from_prompt(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.getpass.getpass", return_value="prompt-token"),
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "shared-view",
                        "credential",
                        "set",
                        "alice-publish",
                        "--kind",
                        "http-publish",
                        "--hub-url",
                        "https://hub.example.test",
                        "--provider",
                        "alice",
                        "--token-prompt",
                    ]
                )

            credential = load_shared_view_credential(root, "alice-publish")

        self.assertEqual(result, 0)
        self.assertEqual(credential["token"], "prompt-token")
        self.assertIn("saved shared view credential alice-publish", stdout.getvalue())

    def test_shared_view_inbox_http_cli_prints_remote_records(self):
        stdout = io.StringIO()
        calls = []

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)

            def fake_inbox(memory_root, *, hub_url, credential_id, provider_id):
                calls.append((memory_root, hub_url, credential_id, provider_id))
                return [{"view_id": "alice-auth-api", "payload": {"message": "Docs are stale"}}]

            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.list_http_shared_view_inbox", side_effect=fake_inbox),
                patch("sys.stdout", stdout),
            ):
                result = main(
                    [
                        "shared-view",
                        "inbox-http",
                        "--hub-url",
                        "https://hub.example.test",
                        "--credential-id",
                        "alice-publish",
                        "--provider",
                        "alice",
                    ]
                )

        self.assertEqual(result, 0)
        self.assertEqual(calls, [(root, "https://hub.example.test", "alice-publish", "alice")])
        self.assertIn('"message": "Docs are stale"', stdout.getvalue())

    def test_hub_init_create_token_revoke_and_status_cli(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            hub_root = Path(tempdir) / "hub"

            with patch("sys.stdout", stdout):
                init_result = main(
                    [
                        "hub",
                        "init",
                        str(hub_root),
                        "--admin-token",
                        "admin-secret",
                        "--public-base-url",
                        "https://hub.example.test",
                    ]
                )
                create_result = main(
                    [
                        "hub",
                        "token",
                        "create",
                        str(hub_root),
                        "--provider",
                        "alice",
                        "--label",
                        "publish",
                    ]
                )
                status_result = main(["hub", "status", str(hub_root)])
                second_init_result = main(["hub", "init", str(hub_root)])
                same_url_init_result = main(
                    [
                        "hub",
                        "init",
                        str(hub_root),
                        "--public-base-url",
                        "https://hub.example.test",
                    ]
                )
                same_admin_init_result = main(
                    [
                        "hub",
                        "init",
                        str(hub_root),
                        "--admin-token",
                        "admin-secret",
                    ]
                )
                with self.assertRaises(ValueError) as public_url_error:
                    main(
                        [
                            "hub",
                            "init",
                            str(hub_root),
                            "--public-base-url",
                            "https://other.example.test",
                        ]
                    )
                with self.assertRaises(ValueError) as admin_token_error:
                    main(["hub", "init", str(hub_root), "--admin-token", "other-secret"])

            lines = stdout.getvalue().splitlines()
            token_id = next(line.split("\t", 1)[1] for line in lines if line.startswith("token_id\t"))
            raw_token = next(line.split("\t", 1)[1] for line in lines if line.startswith("raw_token\t"))
            store = HubStore(hub_root)

            with patch("sys.stdout", stdout):
                revoke_result = main(["hub", "token", "revoke", str(hub_root), token_id])
            admin_ok = store.verify_token("admin-secret", action="admin")
            provider_token_ok = store.verify_token(raw_token, action="publish", provider_id="alice")

        self.assertEqual(init_result, 0)
        self.assertEqual(create_result, 0)
        self.assertEqual(status_result, 0)
        self.assertEqual(second_init_result, 0)
        self.assertEqual(same_url_init_result, 0)
        self.assertEqual(same_admin_init_result, 0)
        self.assertEqual(revoke_result, 0)
        self.assertTrue(admin_ok)
        self.assertFalse(provider_token_ok)
        self.assertIn("initialized\tyes", stdout.getvalue())
        self.assertIn("public_base_url\thttps://hub.example.test", stdout.getvalue())
        self.assertIn("admin_token\tunchanged", stdout.getvalue())
        self.assertIn(
            "already initialized with public_base_url https://hub.example.test",
            str(public_url_error.exception),
        )
        self.assertIn("token rotation is not supported by hub init", str(admin_token_error.exception))

    def test_hub_token_list_prints_revocation_handles_without_raw_tokens(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            hub_root = Path(tempdir) / "hub"
            store = HubStore(hub_root)
            store.initialize(admin_token="admin-secret")
            provider_token = store.create_provider_token("alice", label="publish")

            with patch("sys.stdout", stdout):
                result = main(["hub", "token", "list", str(hub_root)])

        output = stdout.getvalue()
        self.assertEqual(result, 0)
        self.assertIn(provider_token.token_id, output)
        self.assertIn("publish", output)
        self.assertIn("alice", output)
        self.assertNotIn(provider_token.raw_token, output)
        self.assertNotIn("admin-secret", output)

    def test_hub_serve_runs_uvicorn_app(self):
        with tempfile.TemporaryDirectory() as tempdir:
            hub_root = Path(tempdir) / "hub"
            HubStore(hub_root).initialize(admin_token="admin-secret")

            with patch("rightmemory.cli.uvicorn.run") as run:
                result = main(["hub", "serve", str(hub_root), "--host", "0.0.0.0", "--port", "9876"])

        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.kwargs["host"], "0.0.0.0")
        self.assertEqual(run.call_args.kwargs["port"], 9876)

    def test_hub_commands_default_to_rightmemory_hub_root(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            default_hub = Path(tempdir) / "rightmemory-hub"
            with patch("rightmemory.cli.DEFAULT_HUB_ROOT", default_hub):
                with patch("sys.stdout", stdout):
                    init_result = main(
                        [
                            "hub",
                            "init",
                            "--admin-token",
                            "admin-secret",
                            "--public-base-url",
                            "https://hub.example.test",
                        ]
                    )
                    create_result = main(
                        [
                            "hub",
                            "token",
                            "create",
                            "--provider",
                            "alice",
                            "--label",
                            "publish",
                        ]
                    )
                    status_result = main(["hub", "status"])
                    list_result = main(["hub", "token", "list"])

                lines = stdout.getvalue().splitlines()
                token_id = next(line.split("\t", 1)[1] for line in lines if line.startswith("token_id\t"))
                with patch("sys.stdout", stdout):
                    revoke_result = main(["hub", "token", "revoke", token_id])

            store = HubStore(default_hub)
            admin_ok = store.verify_token("admin-secret", action="admin")
            hub_db_exists = (default_hub / "hub.db").is_file()

        output = stdout.getvalue()
        self.assertEqual(init_result, 0)
        self.assertEqual(create_result, 0)
        self.assertEqual(status_result, 0)
        self.assertEqual(list_result, 0)
        self.assertEqual(revoke_result, 0)
        self.assertTrue(admin_ok)
        self.assertTrue(hub_db_exists)
        self.assertIn(f"hub_root\t{default_hub.resolve()}", output)
        self.assertIn("public_base_url\thttps://hub.example.test", output)
        self.assertIn("revoked\t", output)

    def test_hub_explicit_root_still_overrides_default(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            default_hub = Path(tempdir) / "rightmemory-hub"
            explicit_hub = Path(tempdir) / "explicit-hub"
            with patch("rightmemory.cli.DEFAULT_HUB_ROOT", default_hub):
                with patch("sys.stdout", stdout):
                    result = main(
                        [
                            "hub",
                            "init",
                            str(explicit_hub),
                            "--admin-token",
                            "admin-secret",
                        ]
                    )
            explicit_hub_db_exists = (explicit_hub / "hub.db").is_file()
            default_hub_db_exists = (default_hub / "hub.db").exists()

        self.assertEqual(result, 0)
        self.assertTrue(explicit_hub_db_exists)
        self.assertFalse(default_hub_db_exists)
        self.assertIn(f"hub_root\t{explicit_hub.resolve()}", stdout.getvalue())

    def test_hub_serve_uses_default_root(self):
        with tempfile.TemporaryDirectory() as tempdir:
            default_hub = Path(tempdir) / "rightmemory-hub"
            HubStore(default_hub).initialize(admin_token="admin-secret")

            with patch("rightmemory.cli.DEFAULT_HUB_ROOT", default_hub):
                with patch("rightmemory.cli.uvicorn.run") as run:
                    result = main(["hub", "serve"])

        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")
        self.assertEqual(run.call_args.kwargs["port"], 8765)

    def test_profile_list_ignores_project_binding(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            default_root = Path(tempdir) / "default"
            profile_root = Path(tempdir) / "profile-root"
            project = Path(tempdir) / "project"
            project.mkdir()
            default_root.mkdir()
            (project / ".rightmemory-profile").write_text("missing\n", encoding="utf-8")
            (default_root / "profiles.toml").write_text(
                f"[profiles.alpha]\nroot = {json.dumps(str(profile_root))}\n",
                encoding="utf-8",
            )

            with (
                patch("rightmemory.cli.default_memory_root", return_value=default_root),
                patch("rightmemory.cli.Path.cwd", return_value=project),
                patch("sys.stdout", stdout),
            ):
                result = main(["profile", "list"])

        self.assertEqual(result, 0)
        self.assertIn(f"alpha\t{profile_root}", stdout.getvalue())

    def test_profile_create_calls_create_profile(self):
        stdout = io.StringIO()
        profile = type("Profile", (), {"name": "alpha", "root": Path("/profiles/alpha")})()

        with (
            patch("rightmemory.cli.default_memory_root", return_value=Path("/default")),
            patch("rightmemory.cli.create_profile", return_value=profile) as create_profile,
            patch("sys.stdout", stdout),
        ):
            result = main(["profile", "create", "alpha", "--root", "/profiles/alpha"])

        self.assertEqual(result, 0)
        create_profile.assert_called_once_with(Path("/default"), "alpha", root=Path("/profiles/alpha"))
        self.assertIn(f"alpha\t{Path('/profiles/alpha')}", stdout.getvalue())

    def test_profile_command_rejects_global_profile_flag(self):
        with self.assertRaises(ValueError) as caught:
            main(["--profile", "alpha", "profile", "list"])

        self.assertIn("--profile is for runtime commands", str(caught.exception))

    def test_top_level_help_does_not_resolve_project_binding(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            project = Path(tempdir) / "project"
            project.mkdir()
            (project / ".rightmemory-profile").write_text("missing\n", encoding="utf-8")

            with (
                patch("rightmemory.cli.Path.cwd", return_value=project),
                patch("rightmemory.cli.resolve_memory_root", side_effect=AssertionError("root should not resolve")),
                patch("sys.stdout", stdout),
            ):
                with self.assertRaises(SystemExit) as caught:
                    main(["--help"])

        self.assertEqual(caught.exception.code, 0)
        self.assertIn("RightMemory", stdout.getvalue())

    def test_main_rejects_retired_role_commands(self):
        for command in ("review", "reviewer", "dreamer", "insight", "prune", "pruner", "history", "historian"):
            with self.subTest(command=command), patch("sys.stderr", io.StringIO()), patch(
                "rightmemory.cli.load_config"
            ) as load:
                with self.assertRaises(SystemExit) as raised:
                    main([command, "--help"])
                self.assertEqual(raised.exception.code, 2)
                load.assert_not_called()

    def test_watch_rejects_retired_targets(self):
        for target in ("review", "dreamer", "insight", "pruner"):
            for command in ("start", "stop", "restart", "status"):
                with self.subTest(target=target, command=command), patch("sys.stderr", io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        main(["watch", command, target])
                    self.assertEqual(raised.exception.code, 2)

    def test_main_rejects_old_curator_role(self):
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(["curator", "--session", "agent-1", "hello"])

        self.assertEqual(caught.exception.code, 2)

    def test_doctor_agent_cli_prints_report_and_returns_success(self):
        stdout = io.StringIO()
        checks = [DoctorCheck("role configs", True, "ok")]

        with patch("rightmemory.cli.run_agent_cli_doctor", return_value=checks), patch("sys.stdout", stdout):
            result = main(["doctor", "agent-cli"])

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue().strip(), "[ok] role configs - ok")

    def test_doctor_agent_cli_returns_failure_when_a_check_fails(self):
        stdout = io.StringIO()
        checks = [DoctorCheck("role configs", False, "bad")]

        with patch("rightmemory.cli.run_agent_cli_doctor", return_value=checks), patch("sys.stdout", stdout):
            result = main(["doctor", "agent-cli"])

        self.assertEqual(result, 1)
        self.assertEqual(stdout.getvalue().strip(), "[fail] role configs - bad")

    def test_agent_cli_cleanup_once_reports_bounded_counts(self):
        stdout = io.StringIO()

        class FakeResult:
            def format(self):
                return "deleted: 2\npending: 1\nskipped: 3\nmalformed: 0"

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch("rightmemory.cli.default_memory_root", return_value=root),
                patch("rightmemory.cli.AgentCliThreadCleanup") as cleanup,
                patch("sys.stdout", stdout),
            ):
                cleanup.return_value.run.return_value = FakeResult()
                result = main(["agent-cli", "cleanup", "--once"])

        self.assertEqual(result, 0)
        cleanup.assert_called_once_with(root)
        self.assertEqual(
            stdout.getvalue().strip(),
            "deleted: 2\npending: 1\nskipped: 3\nmalformed: 0",
        )

    def test_agent_cli_cleanup_rejects_missing_once_and_removed_options(self):
        for options in ([], ["--watch"], ["--once", "--watch"], ["--once", "--interval", "600"]):
            with self.subTest(options=options), patch("sys.stderr", io.StringIO()), patch(
                "rightmemory.cli.AgentCliThreadCleanup"
            ) as cleanup:
                with self.assertRaises(SystemExit) as raised:
                    main(["agent-cli", "cleanup", *options])
                self.assertEqual(raised.exception.code, 2)
                cleanup.assert_not_called()

    def test_watch_rejects_removed_cleanup_target(self):
        for command in ("start", "stop", "restart", "status"):
            with self.subTest(command=command), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    main(["watch", command, "agent-cli-cleanup"])
                self.assertEqual(raised.exception.code, 2)

    def test_watch_start_starts_sync_when_enabled(self):
        stdout = io.StringIO()

        class FakeProcess:
            def __init__(self, pid):
                self.pid = pid

        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir)

            def fake_load_sync_config(**kwargs):
                return type("SyncConfig", (), {"memory_root": memory_root, "enabled": True})()

            with (
                patch("rightmemory.cli.default_memory_root", return_value=memory_root),
                patch("rightmemory.cli.load_sync_config", fake_load_sync_config),
                patch(
                    "rightmemory.watch.subprocess.Popen",
                    return_value=FakeProcess(103),
                ) as popen,
                patch("sys.stdout", stdout),
            ):
                result = main(["watch", "start"])

            sync_pid = (memory_root / ".runtime" / "watch" / "sync.pid").read_text(encoding="utf-8")

        self.assertEqual(result, 0)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(sync_pid, "103\n")
        self.assertIn("sync: running pid 103", stdout.getvalue())

    def test_watch_start_skips_sync_when_disabled(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir)

            def fake_load_sync_config(**kwargs):
                return type("SyncConfig", (), {"memory_root": memory_root, "enabled": False})()

            with (
                patch("rightmemory.cli.default_memory_root", return_value=memory_root),
                patch("rightmemory.cli.load_sync_config", fake_load_sync_config),
                patch("rightmemory.watch.subprocess.Popen") as popen,
                patch("sys.stdout", stdout),
            ):
                result = main(["watch", "start"])

        self.assertEqual(result, 0)
        popen.assert_not_called()
        self.assertIn("sync: disabled", stdout.getvalue())

    def test_watch_start_passes_selected_profile_root_to_subprocess_env(self):
        stdout = io.StringIO()
        events = []

        class FakeProcess:
            pid = 501

        def fake_popen(command, **kwargs):
            events.append((command, kwargs["env"]["RIGHTMEMORY_ROOT"], kwargs["cwd"]))
            return FakeProcess()

        with tempfile.TemporaryDirectory() as tempdir:
            default_root = Path(tempdir) / "default"
            profile_root = Path(tempdir) / "profile-root"
            default_root.mkdir()
            profile_root.mkdir()
            (default_root / "profiles.toml").write_text(
                f"[profiles.alpha]\nroot = {json.dumps(str(profile_root))}\n",
                encoding="utf-8",
            )

            def fake_load_sync_config(**kwargs):
                self.assertEqual(kwargs.get("memory_root"), profile_root)
                return type("SyncConfig", (), {"memory_root": profile_root, "enabled": True})()

            with (
                patch("rightmemory.cli.default_memory_root", return_value=default_root),
                patch("rightmemory.cli.load_sync_config", fake_load_sync_config),
                patch("rightmemory.watch.subprocess.Popen", side_effect=fake_popen),
                patch("sys.stdout", stdout),
            ):
                result = main(["--profile", "alpha", "watch", "start", "sync"])

        self.assertEqual(result, 0)
        self.assertEqual(events[0][1], str(profile_root))
        self.assertEqual(events[0][2], str(profile_root))
        self.assertIn("sync: running pid 501", stdout.getvalue())

    def test_sync_is_a_managed_watch_target(self):
        self.assertIn("sync", MANAGED_WATCH_TARGETS)
        self.assertEqual(WATCH_COMMANDS["sync"], ("sync", "watch"))

    def test_watch_status_reports_stopped_without_config(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            with (
                patch("rightmemory.cli.default_memory_root", return_value=Path(tempdir)),
                patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
                patch("sys.stdout", stdout),
            ):
                result = main(["watch", "status"])

        self.assertEqual(result, 0)
        self.assertIn("sync: stopped", stdout.getvalue())

    def test_watch_process_command_prefers_proc_cmdline(self):
        with (
            patch("rightmemory.platform.IS_WINDOWS", False),
            patch("rightmemory.watch.Path.read_bytes", return_value=b"python\0-m\0rightmemory.cli\0review\0watch\0"),
        ):
            command = _process_command(123)

        self.assertEqual(command, "python -m rightmemory.cli review watch")

    def test_main_status_prints_operational_dashboard(self):
        stdout = io.StringIO()
        dashboard = "RightMemory\n  root: /memory/root\n  git: clean on main @ abc1234"

        with (
            patch("rightmemory.cli.default_memory_root", return_value=Path("/memory/root")),
            patch("rightmemory.cli.collect_status", return_value=object()) as collect_status,
            patch("rightmemory.cli.format_status_dashboard", return_value=dashboard),
            patch("sys.stdout", stdout),
        ):
            result = main(["status"])

        self.assertEqual(result, 0)
        collect_status.assert_called_once_with(Path("/memory/root"))
        self.assertEqual(stdout.getvalue().strip(), dashboard)

    def test_main_agent_corrections_prints_only_the_selected_collection(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            collections = {
                "writing": (
                    "MEMORY_agent-corrections-writing.md",
                    "# Writing corrections\n\nWriting evidence.\n",
                ),
                "design": (
                    "MEMORY_agent-corrections-design.md",
                    "# Design corrections\n\nDesign evidence.\n",
                ),
            }
            for filename, content in collections.values():
                (root / filename).write_text(content, encoding="utf-8")

            for collection, (_, expected) in collections.items():
                with (
                    self.subTest(collection=collection),
                    patch("rightmemory.cli.default_memory_root", return_value=Path("/default")),
                    patch(
                        "rightmemory.cli.resolve_memory_root",
                        return_value=SimpleNamespace(memory_root=root),
                    ) as resolve_memory_root,
                    patch("sys.stdout", new_callable=io.StringIO) as stdout,
                ):
                    result = main(["--profile", "work", "agent-corrections", collection])

                self.assertEqual(result, 0)
                self.assertEqual(stdout.getvalue(), expected)
                resolve_memory_root.assert_called_once_with(
                    profile_name="work",
                    cwd=Path.cwd(),
                    default_root=Path("/default"),
                )

    def test_cli_main_agent_corrections_reports_a_missing_collection(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with (
                patch(
                    "rightmemory.cli.resolve_memory_root",
                    return_value=SimpleNamespace(memory_root=root),
                ),
                patch("sys.stderr", new_callable=io.StringIO) as stderr,
            ):
                result = cli_main(["agent-corrections", "writing"])

        self.assertEqual(result, 1)
        self.assertEqual(
            stderr.getvalue(),
            "error: agent correction collection not found: "
            "MEMORY_agent-corrections-writing.md\n",
        )

    def test_main_reference_prints_package_owned_reference_without_resolving_root(self):
        with (
            patch(
                "rightmemory.cli.resolve_memory_root",
                side_effect=AssertionError("product references must not resolve a memory root"),
            ),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            result = main(["reference", "pursuit"])

        self.assertEqual(result, 0)
        self.assertTrue(stdout.getvalue().startswith("# Pursuit Rules\n"))

    def test_main_validate_uses_explicit_root_and_exit_status(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir).resolve()
            (root / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
            (root / "PURSUITS.md").write_text("# Pursuits\n", encoding="utf-8")

            with (
                patch("rightmemory.cli.default_memory_root", return_value=Path("/default")),
                patch(
                    "rightmemory.cli.resolve_memory_root",
                    side_effect=AssertionError("explicit --root must bypass profile resolution"),
                ),
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                passed = main(["validate", "--root", str(root)])

            (root / "MEMORY.md").write_text(
                "# Memory\n\n"
                "- `same` first → []\n"
                "- `same` second → []\n",
                encoding="utf-8",
            )
            with (
                patch("rightmemory.cli.default_memory_root", return_value=Path("/default")),
                patch(
                    "rightmemory.cli.resolve_memory_root",
                    side_effect=AssertionError("explicit --root must bypass profile resolution"),
                ),
                patch("sys.stdout", new_callable=io.StringIO) as failed_stdout,
            ):
                failed = main(["validate", "--root", str(root)])

        self.assertEqual(passed, 0)
        self.assertIn("validation passed:", stdout.getvalue())
        self.assertEqual(failed, 1)
        self.assertIn("duplicate id `same`", failed_stdout.getvalue())

    def test_main_validate_rejects_missing_required_root_document(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir).resolve()
            (root / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")

            with (
                patch("rightmemory.cli.default_memory_root", return_value=Path("/default")),
                patch("rightmemory.validation.MemoryTools") as tools,
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                result = main(["validate", "--root", str(root)])

        self.assertEqual(result, 1)
        tools.assert_not_called()
        self.assertIn(
            "required root document is not a regular file: "
            "PURSUITS.md",
            stdout.getvalue(),
        )

    def test_main_validate_rejects_non_regular_optional_corrections(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir).resolve()
            for name in ("MEMORY.md", "PURSUITS.md"):
                (root / name).write_text(f"# {name}\n", encoding="utf-8")
            (root / "corrections.md").mkdir()

            with (
                patch("rightmemory.validation.MemoryTools") as tools,
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                result = main(["validate", "--root", str(root)])

        self.assertEqual(result, 1)
        tools.assert_not_called()
        self.assertIn(
            "optional root document is not a regular file: corrections.md",
            stdout.getvalue(),
        )

    def test_watch_status_remains_managed_watch_process_view(self):
        stdout = io.StringIO()
        status = type(
            "WatchStatus",
            (),
            {
                "name": "sync",
                "state": "running",
                "pid": 123,
                "log_path": Path("/memory/.runtime/watch/sync.log"),
            },
        )()

        with (
            patch("rightmemory.cli.default_memory_root", return_value=Path("/memory")),
            patch("rightmemory.cli.managed_watch_status", return_value=status),
            patch("sys.stdout", stdout),
        ):
            result = main(["watch", "status", "sync"])

        self.assertEqual(result, 0)
        self.assertIn(f"sync: running pid 123, log {Path('/memory/.runtime/watch/sync.log')}", stdout.getvalue())
        self.assertNotIn("Async Update", stdout.getvalue())

    def test_sync_watch_help_does_not_load_config(self):
        stdout = io.StringIO()

        with (
            patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
            patch("rightmemory.cli.load_sync_config", side_effect=AssertionError("sync config should not load")),
            patch("sys.stdout", stdout),
        ):
            with self.assertRaises(SystemExit) as caught:
                main(["sync", "watch", "--help"])

        self.assertEqual(caught.exception.code, 0)
        self.assertIn("rightmemory sync watch", stdout.getvalue())

    def test_deferred_sync_runs_exactly_one_shared_cycle(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            sync_config = SimpleNamespace(
                memory_root=Path(tempdir),
                enabled=True,
                stale_pull_after_hours=24,
            )
            result_obj = SimpleNamespace(status="synced", message="local memory is current")
            with (
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli._run_sync_cycle", return_value=result_obj) as cycle,
                patch("sys.stdout", stdout),
            ):
                result = main(["sync", "_deferred"])

        self.assertEqual(result, 0)
        cycle.assert_called_once_with(sync_config)
        self.assertIn("local memory is current", stdout.getvalue())

    def test_deferred_sync_skips_disabled_config(self):
        with tempfile.TemporaryDirectory() as tempdir:
            sync_config = SimpleNamespace(
                memory_root=Path(tempdir),
                enabled=False,
                stale_pull_after_hours=24,
            )
            with (
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli._run_sync_cycle") as cycle,
            ):
                result = main(["sync", "_deferred"])

        self.assertEqual(result, 0)
        cycle.assert_not_called()

    def test_active_sync_reconciler_repairs_locally_before_outer_cycle_pushes(self):
        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir)
            sync_config = SyncConfig(memory_root=memory_root, enabled=True)
            reconciler_config = RuntimeConfig(
                role="sync-reconciler",
                model_id="openai/test",
                memory_root=memory_root,
                sync=sync_config,
            )
            manager = Mock(memory_root=memory_root)
            manager.repair_message.return_value = "repair dirty memory"
            diagnostic = SimpleNamespace(status="dirty", message="dirty", files=["MEMORY.md"])
            with (
                patch("rightmemory.cli.load_config", return_value=reconciler_config),
                patch("rightmemory.cli.RightMemoryRuntime") as runtime_class,
            ):
                _run_active_sync_reconciler(manager, diagnostic, memory_root)

        local_config = runtime_class.call_args.args[0]
        self.assertFalse(local_config.sync.enabled)
        runtime_class.return_value.run_session_turn.assert_called_once_with(
            "runtime-sync-repair",
            "repair dirty memory",
        )
        runtime_class.return_value.cleanup.assert_called_once_with()

    def test_sync_watch_rejects_non_positive_interval(self):
        with patch("rightmemory.cli.load_sync_config", side_effect=AssertionError("sync config should not load")):
            with self.assertRaises(ValueError):
                main(["sync", "watch", "--interval", "0"])

    def test_sync_watch_sleeps_until_interrupted(self):
        stdout = io.StringIO()
        stderr = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            sync_config = type("SyncConfig", (), {"memory_root": Path(tempdir), "enabled": True, "stale_pull_after_hours": 24})()
            result_obj = type("Result", (), {"status": "synced", "message": "local memory is current", "files": []})()
            with (
                patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt) as sleep,
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.background_sync.return_value = result_obj
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        sleep.assert_called_once_with(60)
        self.assertIn("rightmemory sync watch stopped", stderr.getvalue())

    def test_sync_watch_delegates_lock_ownership_to_manager(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        events = []

        with tempfile.TemporaryDirectory() as tempdir:
            sync_config = type("SyncConfig", (), {"memory_root": Path(tempdir), "enabled": True, "stale_pull_after_hours": 24})()
            result_obj = type("Result", (), {"status": "synced", "message": "local memory is current", "files": []})()

            def background_sync(*, repair, active_repair):
                self.assertTrue(callable(repair))
                self.assertTrue(callable(active_repair))
                events.append("background_sync")
                return result_obj

            with (
                patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli.MemoryWriteLock", side_effect=AssertionError("CLI must not own the sync lock")),
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt),
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.background_sync.side_effect = background_sync
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        self.assertEqual(events, ["background_sync"])

    def test_sync_watch_background_pull_failure_logs_and_sleeps(self):
        stdout = io.StringIO()
        stderr = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            sync_config = type("SyncConfig", (), {"memory_root": Path(tempdir), "enabled": True, "stale_pull_after_hours": 24})()

            with (
                patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt) as sleep,
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.background_sync.side_effect = RuntimeError("boom")
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        sleep.assert_called_once_with(60)
        self.assertIn("rightmemory sync check failed: RuntimeError: boom", stderr.getvalue())

    def test_sync_watch_stops_after_consecutive_failures(self):
        stdout = io.StringIO()
        stderr = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            sync_config = type("SyncConfig", (), {"memory_root": Path(tempdir), "enabled": True, "stale_pull_after_hours": 24})()

            with (
                patch("rightmemory.cli.DEFAULT_WATCH_MAX_CONSECUTIVE_FAILURES", 2),
                patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli._sleep_with_refresh_check", return_value=True) as sleep,
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.background_sync.side_effect = RuntimeError("boom")
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 1)
        sleep.assert_called_once()
        self.assertEqual(stdout.getvalue().count("rightmemory sync check"), 2)
        self.assertIn("rightmemory sync watch stopping after 2 consecutive failed cycles", stderr.getvalue())
        self.assertIn("rightmemory sync watch stopped", stderr.getvalue())

    def test_sync_watch_clean_pull_does_not_load_runtime(self):
        stdout = io.StringIO()
        stderr = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            config = type("SyncConfig", (), {"memory_root": Path(tempdir), "enabled": True, "stale_pull_after_hours": 24})()
            result_obj = type("Result", (), {"status": "synced", "message": "local memory is current", "files": []})()

            with (
                patch("rightmemory.cli.load_sync_config", return_value=config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli.RightMemoryRuntime", side_effect=AssertionError("runtime should not load")),
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt),
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.background_sync.return_value = result_obj
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        self.assertIn("rightmemory sync check", stdout.getvalue())
        self.assertIn("local memory is current", stdout.getvalue())

    def test_sync_watch_conflict_invokes_sync_reconciler(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        calls = []

        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir)
            candidate = memory_root / ".runtime" / "worktrees" / "candidate"
            sync_config = type("SyncConfig", (), {"memory_root": memory_root, "enabled": True, "stale_pull_after_hours": 24})()
            diagnostic = type("Result", (), {"status": "conflict", "message": "conflict", "files": ["MEMORY.md"]})()
            result_obj = type(
                "Result",
                (),
                {"status": "synced", "message": "candidate published", "files": ["MEMORY.md"], "operation_id": "sync-op"},
            )()

            def background_sync(*, repair, active_repair):
                repair(candidate, diagnostic, "sync-op")
                return result_obj

            def reconcile(manager, received_candidate, received_result, operation_id, received_root):
                calls.append((manager, received_candidate, received_result, operation_id, received_root))
                return "resolved"

            with (
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli._run_sync_reconciler", side_effect=reconcile),
                patch("rightmemory.cli._finish_sync_repair") as finish,
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt),
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.memory_root = memory_root
                manager_class.return_value.background_sync.side_effect = background_sync
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        self.assertEqual(
            calls,
            [(manager_class.return_value, candidate, diagnostic, "sync-op", memory_root)],
        )
        finish.assert_called_once_with(memory_root, result_obj)
        self.assertIn("candidate published", stdout.getvalue())

    def test_sync_watch_reconciler_failure_logs_and_sleeps(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir)
            sync_config = type("SyncConfig", (), {"memory_root": memory_root, "enabled": True, "stale_pull_after_hours": 24})()

            def background_sync(*, repair, active_repair):
                return repair(memory_root / "candidate", object(), "sync-op")

            with (
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli._run_sync_reconciler", side_effect=RuntimeError("boom")),
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt) as sleep,
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.memory_root = memory_root
                manager_class.return_value.background_sync.side_effect = background_sync
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        sleep.assert_called_once_with(60)
        self.assertIn("rightmemory sync check failed: RuntimeError: boom", stderr.getvalue())

    def test_sync_watch_reconciler_root_mismatch_logs_and_sleeps(self):
        stdout = io.StringIO()
        stderr = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir) / "memory"
            other_root = Path(tempdir) / "other"
            sync_config = type("SyncConfig", (), {"memory_root": memory_root, "enabled": True, "stale_pull_after_hours": 24})()
            reconciler_config = type("Config", (), {"memory_root": other_root})()
            result_obj = type("Result", (), {"status": "conflict", "message": "conflict", "files": ["MEMORY.md"]})()

            def background_sync(*, repair, active_repair):
                return repair(memory_root / "candidate", result_obj, "sync-op")

            with (
                patch("rightmemory.cli.load_sync_config", return_value=sync_config),
                patch("rightmemory.cli.load_config", return_value=reconciler_config),
                patch("rightmemory.cli.SyncManager") as manager_class,
                patch("rightmemory.cli.RightMemoryRuntime", side_effect=AssertionError("runtime should not load")),
                patch("rightmemory.cli.WATCH_REFRESH_POLL_SECONDS", 999999),
                patch("rightmemory.cli.time.sleep", side_effect=KeyboardInterrupt) as sleep,
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                manager_class.return_value.memory_root = memory_root
                manager_class.return_value.background_sync.side_effect = background_sync
                manager_class.return_value.repair_message.return_value = "resolve MEMORY.md"
                result = main(["sync", "watch", "--interval", "60"])

        self.assertEqual(result, 130)
        sleep.assert_called_once_with(60)
        self.assertIn("sync-reconciler memory root mismatch", stderr.getvalue())

    def test_watch_stop_writes_graceful_request_and_removes_pid(self):
        stdout = io.StringIO()

        with tempfile.TemporaryDirectory() as tempdir:
            memory_root = Path(tempdir)
            pid_path = memory_root / ".runtime" / "watch" / "sync.pid"
            pid_path.parent.mkdir(parents=True)
            pid_path.write_text("123\n", encoding="utf-8")
            with (
                patch("rightmemory.cli.default_memory_root", return_value=memory_root),
                patch("rightmemory.watch._is_managed_watch_process", side_effect=[True, False]),
                patch("rightmemory.watch._write_pid", wraps=_write_pid) as write_pid,
                patch("sys.stdout", stdout),
            ):
                result = main(["watch", "stop", "sync"])
            pid_exists = pid_path.exists()

        self.assertEqual(result, 0)
        write_pid.assert_called_once_with(watch_stop_path(memory_root, "sync"), 123)
        self.assertFalse(pid_exists)
        self.assertIn("sync: stopped pid 123", stdout.getvalue())

    def test_main_runs_one_shot_session_turn(self):
        roles = []
        stdout = io.StringIO()

        def fake_load_config(role, **kwargs):
            roles.append(role)
            return object()

        with (
            patch("rightmemory.cli.load_config", fake_load_config),
            patch("rightmemory.cli.RightMemoryRuntime", FakeRuntime),
            patch("sys.stdout", stdout),
        ):
            result = main(["retrieve", "--session", "agent-1", "hello", "there"])

        self.assertEqual(result, 0)
        self.assertEqual(roles, ["retrieve"])
        self.assertEqual(stdout.getvalue().strip(), "session agent-1: hello there")

    def test_retrieve_include_returned_is_forwarded_for_one_call(self):
        calls = []

        class IncludeReturnedRuntime(FakeRuntime):
            def run_session_turn(self, session_id: str, message: str, *, include_returned: bool = False) -> str:
                calls.append((session_id, message, include_returned))
                return "repeated context"

        with (
            patch("rightmemory.cli.load_config", return_value=object()),
            patch("rightmemory.cli.RightMemoryRuntime", IncludeReturnedRuntime),
            patch("sys.stdout", io.StringIO()),
        ):
            result = main(
                [
                    "retrieve",
                    "--include-returned",
                    "--session",
                    "agent-1",
                    "show it again",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(calls, [("agent-1", "show it again", True)])

    def test_retrieve_include_returned_help_describes_one_call_context_attachment(self):
        help_text = _turn_parser("retrieve").format_help()

        self.assertIn("attach current forms of previously returned content", help_text)
        self.assertIn("this call's retrieval context", help_text)

    def test_main_cleans_up_after_one_shot_session_turn(self):
        cleaned = []

        class CleanupRuntime(FakeRuntime):
            def cleanup(self):
                cleaned.append(True)

        with (
            patch("rightmemory.cli.load_config", return_value=object()),
            patch("rightmemory.cli.RightMemoryRuntime", CleanupRuntime),
            patch("sys.stdout", io.StringIO()),
        ):
            result = main(["retrieve", "--session", "agent-1", "hello"])

        self.assertEqual(result, 0)
        self.assertEqual(cleaned, [True])

    def test_subcommand_help_does_not_load_config(self):
        stdout = io.StringIO()

        with (
            patch("rightmemory.cli.load_config", side_effect=AssertionError("config should not load")),
            patch("sys.stdout", stdout),
        ):
            with self.assertRaises(SystemExit) as caught:
                main(["submit", "--help"])

        self.assertEqual(caught.exception.code, 0)
        self.assertIn("rightmemory submit", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()

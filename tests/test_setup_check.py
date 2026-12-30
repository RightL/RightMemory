import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rightmemory import setup_check
from rightmemory.config import MEMORY_ROOT_ENV, load_curation_maintenance_config, load_sync_config
from rightmemory.embedding_retrieval import EmbeddingServiceError, ModelInfo
from rightmemory.git_storage import git
from rightmemory.learning import DOMAIN_ROLES
from rightmemory.learning_service import LearningService


class SetupCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "rightmemory.toml"
        self.config.write_text(
            '[retrieve]\nbackend = "embedding"\n'
            '[retrieve.embedding]\nurl = "http://localhost:8301"\napi_key = "example-only"\n'
            '[retrieve.decision]\nurl = "http://localhost:8302"\n'
            '[agent_cli]\nprovider = "codex"\n'
            '[retrieve.agent_cli]\nmodel = "fallback"\n'
            '[update.agent_cli]\nmodel = "worker"\nreasoning_effort = "low"\n'
            '[curation-parent.agent_cli]\nmodel = "reviewer"\n'
            '[sync]\nenabled = true\n',
            encoding="utf-8",
        )
        self.embedding = self.enterContext(patch.object(setup_check, "EmbeddingServiceClient")).return_value
        self.embedding.info.return_value = ModelInfo("embed", "rerank", 2, 40, 1)
        self.decision = self.enterContext(patch.object(setup_check, "DecisionServiceClient")).return_value
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_default_checks_both_directly_and_never_uses_fallback_or_writes(self):
        with patch("rightmemory.runtime.RightMemoryRuntime") as runtime:
            self.assertEqual(setup_check.main(["--root", str(self.root)]), 0)
        runtime.assert_not_called()
        self.assertEqual([call.kwargs["query"] for call in self.embedding.embed.call_args_list], [True, False])
        self.embedding.rerank.assert_called_once()
        self.decision.score_helpful.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [self.config])

    def test_only_configured_retrieval_services_are_contacted(self):
        self.config.write_text('[agent_cli]\nprovider="claude"\n', encoding="utf-8")
        self.assertEqual(setup_check.main(["--root", str(self.root)]), 0)
        self.embedding.info.assert_not_called()
        with self.config.open("a", encoding="utf-8") as handle:
            handle.write('[retrieve]\nbackend="embedding"\n[retrieve.embedding]\nurl="http://localhost:8301"\n')
        self.assertEqual(setup_check.main(["--root", str(self.root)]), 0)
        self.embedding.info.assert_called_once()
        self.decision.score_helpful.assert_not_called()

    def test_failure_cannot_be_hidden_by_fallback_or_disclose_server_content(self):
        self.embedding.info.side_effect = EmbeddingServiceError("example-only")
        with patch("rightmemory.runtime.RightMemoryRuntime") as runtime:
            self.assertEqual(setup_check.main(["--root", str(self.root)]), 1)
        runtime.assert_not_called()
        self.decision.score_helpful.assert_called_once()
        self.assertNotIn("example-only", self.stdout.getvalue())

    def test_inherited_git_repository_cannot_redirect_temporary_writes(self):
        with (
            patch.object(os, "environ", {**os.environ, "GIT_DIR": str(self.root / ".git")}),
            patch("rightmemory.doctor._seed_memory_root") as seed,
        ):
            self.assertEqual(setup_check.main(["--root", str(self.root), "--check-writes"]), 1)
        seed.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [self.config])

    def test_opt_in_runs_both_publications_in_isolated_store(self):
        self.config.write_text(
            '[agent_cli]\nprovider="codex"\nmodel="general"\nreasoning_effort="medium"\n'
            '[update.agent_cli]\nmodel="writer"\n[sync]\nenabled=true\n'
            '[curation.maintenance]\nenabled=true\nweekly=true\nreasoning_effort="xhigh"\n'
            '[retrieve]\nbackend="embedding"\n[retrieve.embedding]\nurl="http://localhost:8301"\n'
            'api_key="example-only"\n', encoding="utf-8",
        )
        before = self.config.read_bytes()
        original_env = os.environ.get(MEMORY_ROOT_ENV), os.environ.get("PATH")
        calls = []

        def runtime(config, *, curation_mode, curation_task_id, curation_scope="all"):
            def run(*_):
                root = config.state_root
                calls.append((root, curation_mode, config.role))
                self.assertNotEqual(root, self.root)
                self.assertEqual(Path(os.environ[MEMORY_ROOT_ENV]), root)
                self.assertFalse(load_sync_config(root).enabled)
                self.assertNotIn("example-only", (root / "rightmemory.toml").read_text(encoding="utf-8"))
                maintenance = load_curation_maintenance_config(root)
                self.assertFalse(maintenance.enabled)
                self.assertFalse(maintenance.weekly)
                self.assertEqual(config.agent_cli.model, "writer")
                expected_effort = {"update": "medium", "maintain": "xhigh"}[curation_mode]
                self.assertEqual(config.agent_cli.reasoning_effort, expected_effort)
                if config.role == "curation-parent":
                    self.assertEqual(curation_scope, "all")
                    service = LearningService(root)
                    for domain in DOMAIN_ROLES:
                        service.run_child(curation_task_id, domain)
                    if curation_mode == "update":
                        git(config.memory_root, "add", "MEMORY.md")
                        git(config.memory_root, "commit", "-m", "memory: add a fixture")
                elif config.role == "update" and curation_mode == "update":
                    with (config.memory_root / "MEMORY.md").open("a", encoding="utf-8") as stream:
                        stream.write("\nThe club keeps a second spare locomotive.\n")
                return "done"

            return SimpleNamespace(run_session_turn=run, cleanup=lambda: None)

        with patch("rightmemory.runtime.RightMemoryRuntime", side_effect=runtime):
            setup_check._check_writes(self.root)
        self.assertEqual(len({root for root, _, _ in calls}), 1)
        self.assertFalse(calls[0][0].exists())
        self.assertEqual([mode for _, mode, role in calls if role == "curation-parent"], ["update", "maintain"])
        self.assertEqual(list(self.root.iterdir()), [self.config])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual((os.environ.get(MEMORY_ROOT_ENV), os.environ.get("PATH")), original_env)

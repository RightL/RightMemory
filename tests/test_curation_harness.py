from __future__ import annotations

import tempfile
import unittest
from functools import wraps
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.exceptions import ModelContextWindowExceededError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.usage import RequestUsage

from rightmemory.config import CURATION_PARENT_ROLE, RUNTIME_ROLES, RuntimeConfig
from rightmemory.curation_budget import domain_budget
from rightmemory.learning import DOMAIN_ROLES
from rightmemory.runtime import RightMemoryRuntime
from rightmemory.tools import MemoryTools


def call(name, **args):
    return ToolCallPart(name, args)


class CurationHarnessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_task(self, role, steps, *, mode="update", scope="all"):
        turns = iter(steps)

        def respond(_messages, info):
            self.available = {tool.name for tool in info.function_tools}
            step = next(turns, None)
            while callable(step):
                step()
                step = next(turns, None)
            return ModelResponse(parts=step or [TextPart("Done")])

        config = RuntimeConfig(role=role, memory_root=self.root, model_id="fixture")
        with patch("rightmemory.runtime.build_model", return_value=FunctionModel(respond)):
            runtime = RightMemoryRuntime(
                config, curation_mode=mode, curation_task_id="task" if mode else None, curation_scope=scope,
            )
        self.addCleanup(runtime.cleanup)
        runtime.agent.run_sync("Review", usage_limits=runtime._usage_limits())

    def test_registered_tools_follow_the_task_and_role(self):
        files = {"list_files", "grep", "read_file", "edit_file", "create_file", "rename_file", "delete_file"}
        parent = {"run_curator", "git_status", "git_diff", "git_add", "git_commit", "validate_memory"}
        for mode, specific in [
            ("update", {"read_learning", "search_past_candidates"}),
            ("maintain", {"count_curation_tokens"}),
        ]:
            for role in (*DOMAIN_ROLES.values(), CURATION_PARENT_ROLE):
                with self.subTest(mode=mode, role=role):
                    self.run_task(role, [], mode=mode)
                    expected = files | specific
                    if role == CURATION_PARENT_ROLE:
                        expected |= parent
                    self.assertEqual(self.available, expected)

    def test_non_task_roles_share_file_tools_with_read_only_history(self):
        reads = {"list_files", "grep", "read_file"}
        writes = {"edit_file", "create_file", "rename_file", "delete_file"}
        for role in sorted(RUNTIME_ROLES - {"retrieve"}):
            with self.subTest(role=role):
                self.run_task(role, [], mode=None)
                self.assertEqual(self.available & (reads | writes), reads if role == "historian" else reads | writes)
                self.assertFalse(self.available & {"read_command", "outline_file", "glob", "read"})
                self.assertEqual("create_or_update_share_relationship" in self.available, role == "shared-view-builder")

    def test_external_change_between_io_and_version_registration_is_not_treated_as_read(self):
        path = self.root / "MEMORY.md"
        record = MemoryTools.record_version
        for after in (b"Oak", b"Pine"):
            with self.subTest(after=after):
                path.write_bytes(b"Oak")

                def change(tools, target, data):
                    if data == after:
                        path.write_bytes(after + b"\nElm")
                    record(tools, target, data)

                with patch.object(MemoryTools, "record_version", change):
                    self.run_task("pruner", [
                        [call("read_file", path=path.name)],
                        [call("edit_file", path=path.name, old_text="Oak", new_text="Pine")],
                        [call("edit_file", path=path.name, old_text="Pine", new_text="Fir")],
                    ], mode=None)
                self.assertEqual(path.read_bytes(), after + b"\nElm")

    def test_batch_requires_current_read_and_preserves_crlf_without_partial_edits(self):
        name = "MEMORY_Birds.md"
        path = self.root / name
        initial = b"Oak\r\nAsh\r\nElm\r\n"
        path.write_bytes(initial)
        read = call("read_file", path=name)

        def edit(second):
            return call("edit_file", path=name, replacements=[
                {"old_text": "Oak\nAsh", "new_text": "Fir\nIvy"},
                {"old_text": second, "new_text": "Pine"},
            ])

        self.run_task("update", [
            [edit("Elm")],
            lambda: self.assertEqual(path.read_bytes(), initial),
            [read],
            [edit("Absent")],
            lambda: self.assertEqual(path.read_bytes(), initial),
            lambda: path.write_bytes(initial + b"New\r\n"),
            [edit("Elm")],
            lambda: self.assertEqual(path.read_bytes(), initial + b"New\r\n"),
            [call("read_file", path=name)],
            [edit("Elm")],
            [call("edit_file", path=name, old_text="Pine", new_text="Cedar\nBirch")],
        ])
        self.assertEqual(path.read_bytes(), b"Fir\r\nIvy\r\nCedar\r\nBirch\r\nNew\r\n")

    def test_domain_and_parent_writes_respect_ownership_including_special_memory_files(self):
        skill = "MEMORY_SKILL_bird.md"
        guidance = "MEMORY_agent-corrections-design.md"
        for name in (skill, guidance):
            (self.root / name).write_text("Original", encoding="utf-8")

        for role, scope in [("update", "all"), (CURATION_PARENT_ROLE, "memory")]:
            self.run_task(role, [
                [call("read_file", path=skill), call("read_file", path=guidance)],
                [call("edit_file", path=skill, old_text="Original", new_text="Foreign")],
                [call("delete_file", path=guidance)],
            ], mode="maintain", scope=scope)
            for name in (skill, guidance):
                self.assertEqual((self.root / name).read_text(encoding="utf-8"), "Original")

        for role, name in [("skills-curator", skill), ("guidance-curator", guidance)]:
            self.run_task(role, [
                [call("read_file", path=name)],
                [call("edit_file", path=name, old_text="Original", new_text="Revised")],
            ])
            self.assertEqual((self.root / name).read_text(encoding="utf-8"), "Revised")

    def test_long_update_compacts_with_its_own_model_before_overflow(self):
        source = self.root / "learning/guidance/field.md"
        source.parent.mkdir(parents=True)
        source.write_text("Birds in spring\n" * 8000, encoding="utf-8")
        template = {"reasoning_effort": "xhigh"}
        config = RuntimeConfig(
            role="update", memory_root=self.root, model_id="fixture",
            model_kwargs={
                "timeout": 80, "parallel_tool_calls": False,
                "extra_body": {"chat_template_kwargs": template, "response_format": {"type": "json_object"}},
            },
        )

        # Known windows on either side of the 256K default take precedence.
        for window, tokens_per_page, expected in [
            (None, 5_500, 0), (65_536, 5_500, 1),
            (None, 22_500, 1), (524_288, 22_500, 0),
        ]:
            with self.subTest(window=window, tokens_per_page=tokens_per_page):
                pages = 0
                summaries = []

                def respond(_messages, info):
                    nonlocal pages
                    if not info.function_tools:
                        summaries.append(info.model_settings)
                        return ModelResponse(parts=[TextPart("Seasonal observations reviewed.")])
                    if pages == 10:
                        return ModelResponse(parts=[TextPart("Done")])
                    read = call("read_learning", source_id="L#guidance/field.md", offset=pages * 12_000)
                    pages += 1
                    return ModelResponse(parts=[read], usage=RequestUsage(input_tokens=pages * tokens_per_page))

                model = FunctionModel(respond, profile=ModelProfile(context_window=window))
                with patch("rightmemory.runtime.build_model", return_value=model):
                    runtime = RightMemoryRuntime(config, curation_mode="update", curation_task_id="task")
                self.addCleanup(runtime.cleanup)
                runtime.agent.run_sync("Review", model_settings=runtime._model_settings(), usage_limits=runtime._usage_limits())
                self.assertEqual((pages, len(summaries)), (10, expected))
                for settings in summaries:
                    self.assertEqual(settings["timeout"], 80)
                    self.assertEqual(settings["extra_body"], {"chat_template_kwargs": template})
                    self.assertNotIn("parallel_tool_calls", settings)

    def test_overflow_after_document_reads_resumes_without_replaying_writes(self):
        names = [f"MEMORY_Bird{i}.md" for i in range(5)]
        for name in names:
            (self.root / name).write_text("Observation", encoding="utf-8")

        def overflow():
            raise ModelContextWindowExceededError("fixture", "context length exceeded")

        draft = "MEMORY_Field.md"
        created = []
        create = MemoryTools.create_file

        @wraps(create)
        def record_create(tools, path, content=""):
            created.append(path)
            return create(tools, path, content)

        with patch.object(MemoryTools, "create_file", record_create):
            self.run_task("update", [
                [call("create_file", path=draft, content="Draft")],
                [call("read_file", path=name) for name in names],
                overflow,
                [call("edit_file", path=draft, old_text="Draft", new_text="Reviewed")],
            ])
        self.assertEqual(created, [draft])
        self.assertEqual((self.root / draft).read_text(encoding="utf-8"), "Reviewed")

    def test_unexpected_overflow_can_clear_old_evidence_reads(self):
        source = self.root / "learning/guidance/survey.md"
        source.parent.mkdir(parents=True)
        source.write_text("Sample\n" * 10_000, encoding="utf-8")

        def overflow():
            raise ModelContextWindowExceededError("fixture", "context length exceeded")

        self.run_task("update", [
            [call("read_learning", source_id="L#guidance/survey.md", offset=n * 12_000) for n in range(5)],
            overflow,
            [call("create_file", path="MEMORY.md", content="Survey")],
        ])
        self.assertTrue((self.root / "MEMORY.md").is_file())

    def test_maintenance_recounts_once_per_changed_domain_and_round(self):
        first = "learning/skills/trees/SKILL.md"
        second = "learning/experiences/field.md"
        moved = "learning/skills/trees/references/field.md"
        denied = "learning/guidance/other.md"
        counts = []

        def record(*args, **kwargs):
            result = domain_budget(*args, **kwargs)
            counts.append(set(result["tokens_by_text_file"]))
            return result

        with patch("rightmemory.curation_budget.domain_budget", side_effect=record):
            self.run_task("skills-curator", [
                [call("create_file", path=first), call("create_file", path=second)],
                [call("read_file", path=second)],
                [call("rename_file", old_path=second, new_path=denied)],
                [call("rename_file", old_path=second, new_path=moved)],
                [call("delete_file", path=moved)],
            ], mode="maintain")
        self.assertFalse((self.root / denied).exists())
        self.assertEqual(counts, [set(), {first, second}, {first, moved}, {first}])

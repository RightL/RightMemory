from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from rightmemory.codex_setup import plan_codex_setup


class CodexSetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.codex = self.home / "custom codex"
        self.config = self.codex / "config.toml"
        self.guidance = self.codex / "AGENTS.md"
        self.memory = self.home / "archive d'été"
        self.python = self.home / "app path" / "python"
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.codex)}))

    def plan(self):
        return plan_codex_setup(self.memory, self.python, home=self.home)

    def test_preserves_settings_and_registers_exact_paths_once(self):
        self.codex.mkdir()
        existing = b'\xef\xbb\xbfapproval_policy = "on-request"\r\n[mcp_servers.other]\r\ncommand = "other"'
        self.config.write_bytes(existing)
        self.config.chmod(0o600)
        plan = self.plan()
        self.assertEqual(plan.changed_paths, (self.config, self.guidance))
        self.assertEqual(self.config.read_bytes(), existing)
        self.assertFalse(self.guidance.exists())
        plan.apply()
        updated = self.config.read_bytes()
        self.assertTrue(updated.startswith(existing + b"\r\n"))
        if os.name != "nt":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        settings = tomllib.loads(updated.decode("utf-8-sig"))
        self.assertEqual(settings["approval_policy"], "on-request")
        servers = settings["mcp_servers"]
        self.assertEqual(servers["other"], {"command": "other"})
        self.assertEqual(servers["rightmemory"]["command"], str(self.python))
        self.assertEqual(servers["rightmemory"]["cwd"], str(self.memory))
        self.assertEqual(servers["rightmemory"]["args"][-3:], ["-m", "rightmemory.entrypoint", "mcp"])
        self.assertEqual(servers["rightmemory"]["env"]["RIGHTMEMORY_ROOT"], str(self.memory))
        self.assertNotIn("default_tools_approval_mode", servers["rightmemory"])
        self.assertEqual(servers["rightmemory"]["tools"], {
            "rightmemory_retrieve": {"approval_mode": "approve"},
            "rightmemory_submit": {"approval_mode": "approve"},
        })
        self.assertTrue(self.guidance.is_file())
        self.assertEqual(self.plan().changed_paths, ())

    def test_matching_server_keeps_explicit_approval_choices(self):
        self.codex.mkdir()
        connection = f"""[mcp_servers.rightmemory]
command = {json.dumps(str(self.python))}
cwd = {json.dumps(str(self.memory))}
args = ["-I", "-X", "utf8", "-m", "rightmemory.entrypoint", "mcp"]
env = {{ RIGHTMEMORY_ROOT = {json.dumps(str(self.memory))} }}
"""
        original = (connection + 'default_tools_approval_mode = "prompt"\n').encode()
        self.config.write_bytes(original)
        self.plan().apply()
        self.assertEqual(self.config.read_bytes(), original)

        self.config.write_text(connection + '[mcp_servers.rightmemory.tools.rightmemory_submit]\n'
                               'approval_mode = "prompt"\n', encoding="utf-8")
        self.plan().apply()
        server = tomllib.loads(self.config.read_text(encoding="utf-8"))["mcp_servers"]["rightmemory"]
        self.assertEqual(server["tools"], {
            "rightmemory_retrieve": {"approval_mode": "approve"},
            "rightmemory_submit": {"approval_mode": "prompt"},
        })
        self.assertEqual(self.plan().changed_paths, ())

    def test_missing_working_directory_is_a_conflict(self):
        self.plan().apply()
        changed = b"".join(line for line in self.config.read_bytes().splitlines(keepends=True)
                           if not line.startswith(b"cwd"))
        self.config.write_bytes(changed)
        with self.assertRaises(ValueError):
            self.plan()
        self.assertEqual(self.config.read_bytes(), changed)

    def test_default_codex_home_is_only_created_on_apply(self):
        os.environ.pop("CODEX_HOME")
        plan = self.plan()
        default = self.home / ".codex"
        self.assertFalse(default.exists())
        plan.apply()
        self.assertTrue((default / "config.toml").is_file())
        self.assertTrue((default / "AGENTS.md").is_file())
        self.assertFalse(self.codex.exists())

    def test_invalid_or_conflicting_config_is_untouched(self):
        self.codex.mkdir()
        for content in (b"[invalid", b'mcp_servers = {}', b'[mcp_servers.rightmemory]\ncommand = "custom"'):
            with self.subTest(content=content):
                self.config.write_bytes(content)
                with self.assertRaises(ValueError):
                    self.plan()
                self.assertEqual(self.config.read_bytes(), content)
                self.assertFalse(self.guidance.exists())

    def test_changed_settings_after_preview_do_not_partially_apply(self):
        self.codex.mkdir()
        plan = self.plan()
        self.guidance.touch()
        with self.assertRaises(ValueError):
            plan.apply()
        self.assertFalse(self.config.exists())

    def test_failure_on_second_file_rolls_back_only_our_own_edit(self):
        self.codex.mkdir()
        replace = os.replace
        original = b'default = "old"'
        changed = b'default = "changed"'

        def fail_guidance(source, target):
            if target == self.guidance:
                if concurrent:
                    self.config.write_bytes(changed)
                raise OSError("write failed")
            replace(source, target)

        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent), patch("os.replace", side_effect=fail_guidance):
                self.config.write_bytes(original)
                plan = self.plan()
                with self.assertRaises(ValueError if concurrent else OSError):
                    plan.apply()
                self.assertEqual(self.config.read_bytes(), changed if concurrent else original)
                self.assertEqual(list(self.codex.iterdir()), [self.config])

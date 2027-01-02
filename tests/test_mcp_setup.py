from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from rightmemory.mcp_setup import plan_mcp_setup


class CodexSetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.codex = self.home / "custom codex"
        self.config = self.codex / "config.toml"
        self.guidance = self.codex / "AGENTS.md"
        self.memory = self.home / "archive d'été"
        self.python = self.home / "app path" / "python"
        self.enterContext(patch.object(os, "environ", {**os.environ, "CODEX_HOME": str(self.codex)}))

    def plan(self):
        return plan_mcp_setup(("codex",), self.memory, self.python)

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
        with patch.object(Path, "home", return_value=self.home):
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


class ClaudeSetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.claude = self.home / "custom claude"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        self.account = self.claude / ".claude.json"
        self.codex = self.home / "codex"
        self.memory = self.home / "memory store"
        self.python = self.home / "runtime" / "python"
        self.enterContext(patch.object(os, "environ", {
            **os.environ, "CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex),
        }))
        self.enterContext(patch("rightmemory.mcp_setup.shutil.which", return_value="claude"))
        self.enterContext(patch("rightmemory.mcp_setup.prepare_command", side_effect=lambda cmd: cmd))

    def plan(self, *clients):
        return plan_mcp_setup(clients or ("claude",), self.memory, self.python)

    def test_registers_selected_root_once_and_limits_approvals_to_daily_tools(self):
        def register(command, **kwargs):
            self.assertEqual(command[:7], ["claude", "mcp", "add", "--scope", "user", "rightmemory", "--"])
            self.assertEqual(command[7], str(self.python))
            self.assertEqual(command[-3:], ["mcp", "--root", str(self.memory)])
            server = {"command": command[7], "args": command[8:]}
            self.account.write_text(json.dumps({"mcpServers": {"rightmemory": server}}), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0)

        self.settings.write_text('{"permissions":{"allow":["Read"]},"theme":"light"}', encoding="utf-8")
        plan = self.plan()
        self.assertFalse(self.account.exists())
        with patch("rightmemory.mcp_setup.subprocess.run", side_effect=register) as run:
            plan.apply()
            self.assertEqual(self.plan().changed_paths, ())
            self.plan().apply()
            run.assert_called_once()
        self.assertFalse(self.codex.exists())
        self.assertTrue((self.claude / "CLAUDE.md").is_file())
        self.assertEqual(json.loads(self.settings.read_bytes()), {
            "theme": "light", "permissions": {"allow": [
                "Read", "mcp__rightmemory__rightmemory_retrieve", "mcp__rightmemory__rightmemory_submit",
            ]},
        })

    def test_user_scope_keeps_explicit_ask_and_deny_rules(self):
        os.environ.pop("CLAUDE_CONFIG_DIR")
        default = self.home / ".claude"
        default.mkdir()
        settings = default / "settings.json"
        with patch.object(Path, "home", return_value=self.home):
            for rule in ({"deny": ["mcp__rightmemory__*"]},
                         {"ask": ["mcp__rightmemory__rightmemory_submit"], "deny": ["mcp__*__rightmemory_retrieve"]}):
                settings.write_text(json.dumps({"permissions": rule}), encoding="utf-8")
                self.assertEqual(self.plan().changed_paths, (default / "CLAUDE.md", self.home / ".claude.json"))

    def test_invalid_or_conflicting_settings_stop_both_clients_before_writes(self):
        for path, data in (
            (self.settings, b'{"permissions":[] }'),
            (self.settings, b'{"permissions":{"allow":true}}'),
            (self.settings, b'{"permissions":{}, "permissions":{}}'),
            (self.account, b'{'),
            (self.account, b'{"mcpServers":{"rightmemory":{"command":"other"}}}'),
            (self.account, b'{"projects":{"demo":{"mcpServers":{"rightmemory":{"command":"other"}}}}}'),
        ):
            with self.subTest(data=data):
                path.write_bytes(data)
                with self.assertRaises(ValueError):
                    self.plan("codex", "claude")
                self.assertFalse(self.codex.exists())
                self.assertEqual(path.read_bytes(), data)
                path.unlink()

    def test_registration_failure_rolls_back_both_clients(self):
        original = b'{"permissions":{"ask":["mcp__rightmemory__rightmemory_submit"]}}'
        self.settings.write_bytes(original)
        with patch("rightmemory.mcp_setup.subprocess.run", return_value=subprocess.CompletedProcess([], 1)):
            with self.assertRaises(ValueError):
                self.plan("codex", "claude").apply()
        self.assertEqual(self.settings.read_bytes(), original)
        self.assertFalse((self.claude / "CLAUDE.md").exists())
        self.assertFalse((self.codex / "config.toml").exists())
        self.assertFalse((self.codex / "AGENTS.md").exists())

    def test_changed_account_registration_cannot_receive_approvals(self):
        plan = self.plan()
        self.account.write_bytes(b'{"mcpServers":{"rightmemory":{"command":"other"}}}')
        with self.assertRaises(ValueError):
            plan.apply()
        self.assertFalse(self.settings.exists())

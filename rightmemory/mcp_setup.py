"""Preview and apply user-scope MCP setup for the selected clients."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import tomllib

from .platform import prepare_command


_AUTO_USE = "Read the RightMemory MCP tool instructions, then automatically use the RightMemory MCP tools according to those instructions."
# Isolate imports from the current project, and force UTF-8 for Windows stdio.
_MCP_ARGS = ["-I", "-X", "utf8", "-m", "rightmemory.entrypoint", "mcp"]
_AUTO_APPROVED_TOOLS = ("rightmemory_retrieve", "rightmemory_submit")
MCP_CLIENTS = {"codex": "Codex", "claude": "Claude Code"}


def client_home(client: str) -> Path:
    variable = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR"}[client]
    return Path(os.environ.get(variable) or Path.home() / f".{client}").expanduser().resolve()


def _read(path: Path) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"MCP setup requires a regular file at {path}")
    return path.read_bytes()


def _guidance_path(codex_home: Path) -> Path:
    override = codex_home / "AGENTS.override.md"
    if (_read(override) or b"").strip():
        return override
    return codex_home / "AGENTS.md"


def _replace(path: Path, expected: bytes | None, content: bytes | None) -> None:
    """Publish a complete file only if it still matches the preview."""
    if content is None:  # Undo creation if the other file could not be changed.
        if _read(path) != expected:
            raise ValueError(f"Cannot roll back {path} because it changed during MCP setup")
        path.unlink()
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if expected is not None and os.name != "nt":
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        if _read(path) != expected:
            raise ValueError(f"{path} changed after the MCP setup preview.")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True, repr=False)
class _Edit:
    path: Path
    before: bytes | None
    after: bytes | None
    preview: str


def _append(path: Path, before: bytes | None, text: str) -> _Edit:
    if not text:
        return _Edit(path, before, before, f"Keep {path}")
    original = before or b""
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    gap = b"" if not original else newline if original.endswith(b"\n") else newline * 2
    after = original + gap + text.encode("utf-8").replace(b"\n", newline) + newline
    return _Edit(path, before, after, f"Append to {path}:\n{text}")


@dataclass(frozen=True, repr=False)
class McpSetupPlan:
    edits: tuple[_Edit, ...]
    claude: _ClaudeServer | None = None

    @property
    def changed_paths(self) -> tuple[Path, ...]:
        paths = tuple(edit.path for edit in self.edits if edit.before != edit.after)
        return paths + ((self.claude.path,) if self.claude and not self.claude.existing else ())

    def preview(self) -> str:
        lines = [edit.preview for edit in self.edits]
        if self.claude:
            lines.append(self.claude.preview())
        return "\n".join(lines)

    def require_current(self) -> None:
        for edit in self.edits:
            if edit.path.name in {"AGENTS.md", "AGENTS.override.md"} and _guidance_path(edit.path.parent) != edit.path:
                raise ValueError("Codex guidance selection changed after the preview.")
            if _read(edit.path) != edit.before:
                raise ValueError(f"{edit.path} changed after the MCP setup preview.")
        if self.claude and self.claude.registered() != self.claude.existing:
            raise ValueError("Claude Code registration changed after the preview.")

    def apply(self) -> None:
        self.require_current()
        with ExitStack() as rollback:
            for edit in self.edits:
                if edit.before != edit.after:
                    _replace(edit.path, edit.before, edit.after)
                    rollback.callback(_replace, edit.path, edit.after, edit.before)
            # Claude owns its account file. Run its registration command last.
            if self.claude and not self.claude.existing:
                self.claude.register()
            rollback.pop_all()


def _codex_server(path: Path, memory_root: Path, runtime_python: Path) -> _Edit:
    before = _read(path)
    # Do not resolve the venv Python symlink to the system interpreter.
    command = str(runtime_python.absolute())
    root = str(memory_root.absolute())
    registration = (
        "[mcp_servers.rightmemory]\n"
        f"command = {json.dumps(command, ensure_ascii=False)}\n"
        f"cwd = {json.dumps(root, ensure_ascii=False)}\n"
        f"args = {json.dumps(_MCP_ARGS)}\n\n"
        "[mcp_servers.rightmemory.env]\n"
        f"RIGHTMEMORY_ROOT = {json.dumps(root, ensure_ascii=False)}"
    )
    try:
        servers = tomllib.loads((before or b"").decode("utf-8-sig")).get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"Invalid mcp_servers in {path}")
        server = servers.get("rightmemory", {})
        if "rightmemory" not in servers:
            additions = [registration]
        elif (isinstance(server, dict) and server.get("command") == command
              and server.get("cwd") == root and server.get("args") == _MCP_ARGS
              and server.get("enabled", True) is True
              and isinstance(server.get("env"), dict) and server["env"].get("RIGHTMEMORY_ROOT") == root):
            additions = []
        else:
            raise ValueError(f"Conflicting mcp_servers.rightmemory in {path}. Review the existing connection first.")

        # Keep explicit server defaults and existing tool settings. Future tools get no grant.
        tools = server.get("tools", {})
        if not isinstance(tools, dict):
            raise ValueError(f"Invalid mcp_servers.rightmemory.tools in {path}")
        if "default_tools_approval_mode" not in server:
            for name in _AUTO_APPROVED_TOOLS:
                if name not in tools:
                    additions.append(f'[mcp_servers.rightmemory.tools.{name}]\napproval_mode = "approve"')
        edit = _append(path, before, "\n\n".join(additions))
        # A valid inline mcp_servers table cannot be extended with another table.
        if additions:
            tomllib.loads(edit.after.decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot add mcp_servers.rightmemory to {path}. Check its TOML structure.") from exc
    return edit


def _guidance(path: Path) -> _Edit:
    before = _read(path)
    text = (before or b"").decode("utf-8-sig")
    return _append(path, before, "" if _AUTO_USE in text else _AUTO_USE)


def _json_object(path: Path, content: bytes | None) -> dict:
    if content is None:
        return {}

    def unique_keys(pairs: list[tuple]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=unique_keys)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    raise ValueError(f"Expected a JSON object with unique keys in {path}. Check the file before installing.")


def _claude_settings(path: Path) -> _Edit:
    before = _read(path)
    settings = _json_object(path, before)
    permissions = settings.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise ValueError(f"Invalid permissions in {path}")
    rules = []
    for key in ("allow", "ask", "deny"):
        entries = permissions.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(rule, str) for rule in entries):
            raise ValueError(f"Invalid permissions.{key} in {path}")
        rules.extend(entries)

    # Keep existing choices, including restrictions on the server or a group of tools.
    missing = []
    for name in _AUTO_APPROVED_TOOLS:
        tool = f"mcp__rightmemory__{name}"
        if not any(rule == "mcp__rightmemory" or fnmatchcase(tool, rule.split("(", 1)[0]) for rule in rules):
            missing.append(tool)
    if not missing:
        return _Edit(path, before, before, f"Keep {path}")
    permissions.setdefault("allow", []).extend(missing)
    newline = "\r\n" if b"\r\n" in (before or b"") else "\n"
    after = (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").replace("\n", newline).encode("utf-8")
    return _Edit(path, before, after, f"Add to permissions.allow in {path}:\n" + "\n".join(missing))


@dataclass
class _ClaudeServer:
    path: Path
    root: Path
    python: Path
    existing: bool = field(init=False)

    def __post_init__(self) -> None:
        self.existing = self.registered()
        if not self.existing and not shutil.which("claude"):
            raise ValueError("Install Claude Code and put claude on PATH before using --claude-mcp.")

    @property
    def args(self) -> list[str]:
        return [*_MCP_ARGS, "--root", str(self.root)]

    def registered(self) -> bool:
        config = _json_object(self.path, _read(self.path))
        servers = config.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"Invalid mcpServers in {self.path}")
        # User permissions also apply to same-named local servers, which take precedence.
        projects = config.get("projects", {})
        if isinstance(projects, dict):
            for project in projects.values():
                local = project.get("mcpServers") if isinstance(project, dict) else None
                if isinstance(local, dict) and "rightmemory" in local and not self.matches(local["rightmemory"]):
                    raise ValueError(f"A local rightmemory server in {self.path} conflicts with this setup.")
        if "rightmemory" not in servers:
            return False
        if not self.matches(servers["rightmemory"]):
            raise ValueError(f"Conflicting rightmemory server in {self.path}. Review the existing connection first.")
        return True

    def matches(self, server: object) -> bool:
        return (isinstance(server, dict) and server.get("type", "stdio") == "stdio"
                and server.get("command") == str(self.python) and server.get("args") == self.args)

    def preview(self) -> str:
        if self.existing:
            return f"Keep the rightmemory server in {self.path}"
        return f"Register rightmemory for all Claude Code projects in {self.path}:\n" + json.dumps(
            {"command": str(self.python), "args": self.args}, ensure_ascii=False,
        )

    def register(self) -> None:
        command = ["claude", "mcp", "add", "--scope", "user", "rightmemory", "--", str(self.python), *self.args]
        env = os.environ.copy()
        if env.get("CLAUDE_CONFIG_DIR"):
            env["CLAUDE_CONFIG_DIR"] = str(self.path.parent)
        result = subprocess.run(prepare_command(command), cwd=self.root, env=env, capture_output=True, timeout=30)
        if result.returncode or not self.registered():
            raise ValueError("Claude Code could not register rightmemory. Check 'claude mcp get rightmemory'.")


def plan_mcp_setup(clients: tuple[str, ...], memory_root: Path, runtime_python: Path) -> McpSetupPlan:
    """Preview only the proposed additions, without exposing unrelated settings."""
    edits = []
    claude = None
    if "codex" in clients:
        home = client_home("codex")
        edits.append(_codex_server(home / "config.toml", memory_root, runtime_python))
        edits.append(_guidance(_guidance_path(home)))
    if "claude" in clients:
        home = client_home("claude")
        account = home if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home()
        claude = _ClaudeServer(account / ".claude.json", memory_root.absolute(), runtime_python.absolute())
        edits.append(_claude_settings(home / "settings.json"))
        edits.append(_guidance(home / "CLAUDE.md"))
    return McpSetupPlan(tuple(edits), claude)

"""Plan and apply the two global Codex additions for an explicit --codex-mcp installation."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import tempfile
import tomllib


_AUTO_USE = "Read the RightMemory MCP tool instructions, then automatically use the RightMemory MCP tools according to those instructions."
# Isolate imports from the current project, and force UTF-8 for Windows stdio.
_MCP_ARGS = ["-I", "-X", "utf8", "-m", "rightmemory.entrypoint", "mcp"]
_AUTO_APPROVED_TOOLS = ("rightmemory_retrieve", "rightmemory_submit")


def _read(path: Path) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"Codex setup requires a regular file at {path}")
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
            raise ValueError(f"Cannot roll back {path} because it changed during Codex setup")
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
            raise ValueError(f"{path} changed after the Codex setup preview.")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True, repr=False)
class _Addition:
    path: Path
    before: bytes | None
    text: str

    def after(self) -> bytes:
        original = self.before or b""
        newline = b"\r\n" if b"\r\n" in original else b"\n"
        gap = b"" if not original else newline if original.endswith(b"\n") else newline * 2
        return original + gap + self.text.encode("utf-8").replace(b"\n", newline) + newline


@dataclass(frozen=True, repr=False)
class CodexSetupPlan:
    config: _Addition
    guidance: _Addition

    @property
    def changed_paths(self) -> tuple[Path, ...]:
        return tuple(edit.path for edit in (self.config, self.guidance) if edit.text)

    def preview(self) -> str:
        return "\n".join(
            f"Append to {edit.path}:\n{edit.text}" if edit.text else f"Keep {edit.path}"
            for edit in (self.config, self.guidance)
        )

    def require_current(self) -> None:
        if _guidance_path(self.guidance.path.parent) != self.guidance.path:
            raise ValueError("Codex guidance selection changed after the preview.")
        for edit in (self.config, self.guidance):
            if _read(edit.path) != edit.before:
                raise ValueError(f"{edit.path} changed after the Codex setup preview.")

    def apply(self) -> None:
        self.require_current()
        if self.config.text:
            _replace(self.config.path, self.config.before, self.config.after())
        try:
            if self.guidance.text:
                _replace(self.guidance.path, self.guidance.before, self.guidance.after())
        except BaseException:
            if self.config.text:
                _replace(self.config.path, self.config.after(), self.config.before)
            raise


def _plan_server(path: Path, memory_root: Path, runtime_python: Path) -> _Addition:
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
        edit = _Addition(path, before, "\n\n".join(additions))
        # A valid inline mcp_servers table cannot be extended with another table.
        tomllib.loads(edit.after().decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot add mcp_servers.rightmemory to {path}. Check its TOML structure.") from exc
    return edit


def plan_codex_setup(memory_root: Path, runtime_python: Path, *, home: Path | None = None) -> CodexSetupPlan:
    """Preview only the proposed additions, without exposing unrelated settings."""
    codex_home = Path(os.environ.get("CODEX_HOME") or (home or Path.home()) / ".codex").expanduser().resolve()
    config = _plan_server(codex_home / "config.toml", memory_root, runtime_python)
    path = _guidance_path(codex_home)
    before = _read(path)
    text = (before or b"").decode("utf-8-sig")
    guidance = _Addition(path, before, "" if _AUTO_USE in text else _AUTO_USE)
    return CodexSetupPlan(config, guidance)

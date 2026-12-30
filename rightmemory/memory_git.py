from __future__ import annotations

import os
import subprocess
from pathlib import Path


GIT_TIMEOUT_SECONDS = 30
ACTIVE_MEMORY_PATHS = ("MEMORY.md", ":(glob)MEMORY_*.md")


def current_active_memory_commit(memory_root: Path) -> str:
    root = Path(memory_root).resolve()
    return _git_stdout(root, "log", "-1", "--format=%H", "HEAD", "--", *ACTIVE_MEMORY_PATHS)


def _git_stdout(root: Path, *args: str) -> str:
    result = _run_git(root, *args)
    return result.stdout.strip()


def _run_git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result

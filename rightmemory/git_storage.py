"""Small Git primitives for program-owned state transactions."""
from __future__ import annotations

import io
import os
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path


def require_repository_root(root: Path) -> None:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise RuntimeError(f"memory root is not the git repository root: {root}")


def git(cwd: Path, *args: str) -> str:
    result = git_result(cwd, *args)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def git_result(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, encoding="utf-8", errors="strict",
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, check=False, timeout=30,
    )


def git_blobs(cwd: Path, object_ids: Iterable[str]) -> Iterator[bytes]:
    """Read Git blobs in order, using byte lengths even on Windows."""
    ids = list(object_ids)
    if not ids:
        return
    result = subprocess.run(
        ["git", "cat-file", "--batch"], cwd=cwd,
        input="".join(oid + "\n" for oid in ids).encode("ascii"),
        capture_output=True, timeout=30, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode:
        raise RuntimeError(f"git cat-file failed: {result.stderr.decode(errors='replace').strip()}")
    stream = io.BytesIO(result.stdout)
    for oid in ids:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid.encode("ascii"), b"blob"]:
            raise RuntimeError(f"missing Git blob {oid}")
        data = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise RuntimeError(f"incomplete Git blob {oid}")
        yield data

"""Small Git primitives for program-owned state transactions."""
from __future__ import annotations

import io
import os
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path


def require_repository_root(root: Path) -> None:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise RuntimeError(f"memory root is not the git repository root: {root}")


def git(cwd: Path, *args: str, index: Path | None = None) -> str:
    result = git_result(cwd, *args, index=index)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def git_result(cwd: Path, *args: str, index: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, encoding="utf-8", errors="strict",
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, check=False, timeout=30,
    )


def _git_bytes(cwd: Path, *args: str, data: bytes) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=cwd, input=data, capture_output=True, timeout=30,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"},
    )
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def prepare_file_addition(root: Path, base: str, relative: str, content: str, message: str) -> str:
    """Build a single-file child of base without touching the live index, files or refs."""
    with tempfile.TemporaryDirectory(dir=root / ".runtime", prefix="capture-") as directory:
        index = Path(directory) / "index"
        if git_result(root, "check-ignore", "-q", index.relative_to(root).as_posix()).returncode:
            raise RuntimeError("temporary capture files must be ignored by Git")
        data = content.encode("utf-8")
        oid = _git_bytes(root, "hash-object", "-w", f"--path={relative}", "--stdin", data=data)
        blob = oid.decode("ascii").strip()
        git(root, "read-tree", base, index=index)
        git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{relative}", index=index)
        tree = git(root, "write-tree", index=index)
        commit = git(root, "commit-tree", tree, "-p", base, "-m", message)

    changed = git(root, "diff-tree", "-r", "--no-renames", "--raw", "--no-abbrev", "-z", base, commit)
    if changed != f":000000 100644 {'0' * len(blob)} {blob} A\0{relative}\0":
        raise RuntimeError("learning capture must add only the submitted evidence")
    # Both the committed blob and the checkout must preserve the submitted JSON.
    stored = next(git_blobs(root, [blob]))
    checked_out = git(root, "cat-file", "--filters", f"{commit}:{relative}")
    if stored != data or checked_out != content.strip():
        raise RuntimeError("Git filters changed the submitted evidence")
    return commit


def git_blobs(cwd: Path, object_ids: Iterable[str]) -> Iterator[bytes]:
    """Read Git blobs in order, using byte lengths even on Windows."""
    ids = list(object_ids)
    if not ids:
        return
    request = "".join(oid + "\n" for oid in ids).encode("ascii")
    stream = io.BytesIO(_git_bytes(cwd, "cat-file", "--batch", data=request))
    for oid in ids:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid.encode("ascii"), b"blob"]:
            raise RuntimeError(f"missing Git blob {oid}")
        data = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise RuntimeError(f"incomplete Git blob {oid}")
        yield data

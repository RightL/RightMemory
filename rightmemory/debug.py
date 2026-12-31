from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

from .session import _ensure_runtime_gitignore, _fsync_directory, _safe_session_id


class ServiceRequestError(RuntimeError):
    """Carry diagnostics separately from exception text, which may contain service data."""

    endpoint: str | None = None
    duration_ms: float | None = None

    def diagnostics(self) -> dict[str, Any]:
        cause = self.__cause__ or self
        if isinstance(cause, URLError) and isinstance(cause.reason, BaseException):
            cause = cause.reason
        return {
            "endpoint": self.endpoint,
            "duration_ms": self.duration_ms,
            "error_type": type(cause).__name__,
            "http_status": cause.code if isinstance(cause, HTTPError) else None,
        }


@contextmanager
def service_request(endpoint: str) -> Iterator[None]:
    """Use only fixed route names here. URLs, payloads and error bodies stay private."""
    started = time.perf_counter()
    try:
        yield
    except ServiceRequestError as exc:
        exc.endpoint = endpoint
        exc.duration_ms = round((time.perf_counter() - started) * 1000, 3)
        raise


class DebugTrace:
    def __init__(self, memory_root: Path, role: str, session_id: str):
        safe_id = _safe_session_id(session_id)
        self.path = memory_root / ".runtime" / "debug" / role / f"{safe_id}.jsonl"
        self.role = role
        self.session_id = session_id

    def append(self, event: str, **fields: Any) -> None:
        _ensure_runtime_gitignore(self.path.parents[2])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "event": event,
            "role": self.role,
            "session_id": self.session_id,
            "pid": os.getpid(),
            **fields,
        }
        line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
        with self.path.open("ab") as handle:
            handle.write(line.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_directory(self.path.parent)

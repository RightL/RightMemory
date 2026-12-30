"""Shared standalone file operations and curation-specific context management."""
from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import CompactionThreshold, Hooks, LocalWorkspace, WindowsWorkspace
from pydantic_ai.messages import InstructionCapabilityPart, OperatorSource, OperatorText
from pydantic_ai.workspaces import Workspace
from pydantic_ai_harness import FileSystem, ReportRemainingBudget
from pydantic_ai_harness.compaction import ClearToolResults, SummarizingCompaction
from pydantic_ai_harness.file_system import Replacement

from .learning import curation_owner
from .tools import MemoryTools


_DEFAULT_CONTEXT_WINDOW = 262_144
_READ_TOOLS = ("list_files", "grep", "read_file", "read_learning", "search_past_candidates")
_MUTATIONS = ("create_file", "delete_file", "rename_file")
_HostWorkspace = WindowsWorkspace if os.name == "nt" else LocalWorkspace


class _DocumentWorkspace(Workspace):
    """Check the version the agent saw and track the bytes Harness actually writes."""

    def __init__(self, backend, tools: MemoryTools):
        super().__init__(backend)
        self.tools = tools

    async def write_bytes(self, path: str, data: bytes) -> None:
        target = Path(path).resolve()
        self.tools.check_version(target, await super().read_bytes(path))
        await super().write_bytes(path, data)
        self.tools.record_version(target, data)


@dataclass(kw_only=True)
class _DocumentFiles(_HostWorkspace):
    tools: MemoryTools

    def get_workspace(self, ctx, *, ref):
        backend = super().get_workspace(ctx, ref=ref)
        return _DocumentWorkspace(backend, self.tools) if backend is not None else None


@dataclass(kw_only=True)
class RetainedBudgetPart(InstructionCapabilityPart, namespace="rightmemory", name="retained_budget"):
    """Progress on the edited domains for the next model request."""


def _edit_args(tools: MemoryTools, args: dict[str, Any]) -> dict[str, Any]:
    path, crlf = tools.edit_target(args["path"])
    args = {**args, "path": path}

    def normalize(text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return text.replace("\n", "\r\n") if crlf else text

    if args.get("replacements"):
        args["replacements"] = [
            Replacement(old_text=normalize(item.old_text), new_text=normalize(item.new_text))
            for item in args["replacements"]
        ]
    elif args.get("old_text") and args.get("new_text") is not None:
        args["old_text"], args["new_text"] = normalize(args["old_text"]), normalize(args["new_text"])
    return args


def _summary_settings(settings: dict[str, Any]) -> dict[str, Any]:
    # Harness inherits request headers but drops reasoning and timeouts. Keep
    # tool selection and output formatting scoped to the main run.
    keys = {"thinking", "thinking_summary", "timeout", "request_timeout", "first_event_timeout", "max_retries"}
    summary = {key: settings[key] for key in keys if key in settings}
    body = settings.get("extra_body")
    if isinstance(body, dict):
        keys = {"chat_template_kwargs", "reasoning_effort", "reasoning", "thinking"}
        if reasoning := {key: body[key] for key in keys if key in body}:
            summary["extra_body"] = reasoning
    return summary


def file_capabilities(tools: MemoryTools, trace: Callable[..., None] | None) -> list:
    names = ("list_files", "grep") if tools.role == "historian" else ("list_files", "grep", "edit_file")
    files = FileSystem(
        tools=names, allowed_patterns=tools.read_patterns(), denied_patterns=tools.denied_patterns(),
        content_hashes=False, max_find_results=500, max_search_results=200,
    )
    hooks = Hooks()

    @hooks.on.prepare_tools
    async def order_writes(ctx, tool_defs):
        # Match the native editor's ordering for moves, creation and deletion.
        return [replace(tool, sequential=True) if tool.name in _MUTATIONS else tool for tool in tool_defs]

    @hooks.on.tool_execute(tools=names)
    async def file_call(ctx, *, call, tool_def, args, handler):
        name = call.tool_name
        if trace:
            trace("tool_started", tool=name)
        try:
            if name == "edit_file":
                args = _edit_args(tools, args)
            result = await handler(args)
        except Exception as exc:
            if trace:
                trace("tool_failed", tool=name, error_type=type(exc).__name__, error=str(exc))
            if isinstance(exc, (OSError, ValueError)):
                raise ModelRetry(str(exc)) from exc
            raise
        if trace:
            trace("tool_finished", tool=name)
        return result

    return [_DocumentFiles(working_dir=tools.memory_root, tools=tools), files, hooks]


def curation_capabilities(
    tools: MemoryTools, *, context_window: int | None, model_settings: dict[str, Any],
    recount: Callable[[str], dict[str, Any]] | None,
) -> list:
    hooks = Hooks()
    if recount is not None:
        changed: set[str] = set()

        @hooks.on.after_tool_execute(tools=(*_MUTATIONS, "edit_file", "run_curator"))
        async def note_changes(ctx, *, call, tool_def, args, result):
            if call.tool_name == "run_curator":
                changed.add(args["domain"])
            else:
                keys = ("old_path", "new_path") if call.tool_name == "rename_file" else ("path",)
                for key in keys:
                    relative = tools._resolve_path(args[key]).relative_to(tools.memory_root).as_posix()
                    if domain := curation_owner(relative):
                        changed.add(domain)
            return result

        @hooks.on.before_model_request
        async def report_changes(ctx, request_context):
            # Several tool calls can finish in a round. Count each affected domain once.
            for domain in sorted(changed):
                budget = await asyncio.to_thread(recount, domain)
                used, limit = budget["retained_text_tokens"], budget["token_limit"]
                progress = f"{domain}: {used:,} of {limit:,} retained tokens"
                if used > limit:
                    progress += f" ({used - limit:,} over limit)"
                ctx.enqueue(RetainedBudgetPart(
                    content=OperatorText(progress), source=OperatorSource(), scope="request",
                ))
            changed.clear()
            return request_context

    window = context_window or _DEFAULT_CONTEXT_WINDOW
    summary = SummarizingCompaction(keep_tokens=window // 4, model_settings=_summary_settings(model_settings))
    return [
        hooks, ReportRemainingBudget(),
        CompactionThreshold(context_window=window, capability=summary),
        # The threshold targets the summary directly. On an unexpected provider
        # overflow the assumed window may be too large even for a summary.
        ClearToolResults(tools=_READ_TOOLS),
        summary,
    ]

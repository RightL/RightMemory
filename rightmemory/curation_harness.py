"""Standalone curation shares one document view. RightMemory owns edits and budgets."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import CompactionThreshold, Hooks
from pydantic_ai.messages import InstructionCapabilityPart, OperatorSource, OperatorText
from pydantic_ai_harness import FileSystem, ReportRemainingBudget
from pydantic_ai_harness.compaction import ClearToolResults, SummarizingCompaction
from pydantic_ai_harness.file_system import Replacement

from .learning import curation_owner
from .tools import MAX_LIST_FILES, MAX_SEARCH_MATCHES, MemoryTools


# Evidence is read by source ID. Configuration, receipts and other runtime state
# are outside the document search, including for the parent.
_DOCUMENTS = (
    "MEMORY.md", "MEMORY_*.md", "PURSUITS.md", "PURSUIT_*.md", "corrections.md",
    "learning/guidance/*.md", "learning/experiences/*.md", "learning/skills/*/*",
)
_DEFAULT_CONTEXT_WINDOW = 262_144
_READ_TOOLS = ("list_files", "grep", "read_file")
_FILE_TOOLS = (*_READ_TOOLS, "edit_file")


@dataclass(kw_only=True)
class RetainedBudgetPart(InstructionCapabilityPart, namespace="rightmemory", name="retained_budget"):
    """Progress on the edited domains for the next model request."""


def _edit_args(tools: MemoryTools, args: dict[str, Any]) -> dict[str, Any]:
    path, text = tools.edit_source(args["path"])
    args = {**args, "path": path}
    if args.get("replacements"):
        replacements = []
        for item in args["replacements"]:
            old, new = tools.line_ending_variant(text, item.old_text, item.new_text)
            replacements.append(Replacement(old_text=old, new_text=new))
        args["replacements"] = replacements
    elif args.get("old_text") and args.get("new_text") is not None:
        args["old_text"], args["new_text"] = tools.line_ending_variant(text, args["old_text"], args["new_text"])
    return args


def curation_capabilities(
    tools: MemoryTools, *, context_window: int | None, recount: Callable[[str], dict[str, Any]] | None,
    trace: Callable[..., None] | None,
) -> list:
    files = FileSystem(
        working_dir=tools.memory_root, tools=_FILE_TOOLS, allowed_patterns=_DOCUMENTS,
        content_hashes=False, max_find_results=MAX_LIST_FILES, max_search_results=MAX_SEARCH_MATCHES,
    )
    hooks = Hooks()

    @hooks.on.tool_execute(tools=_FILE_TOOLS)
    async def file_call(ctx, *, call, tool_def, args, handler):
        name = call.tool_name
        if trace:
            trace("tool_started", tool=name)
        try:
            if name == "edit_file":
                args = _edit_args(tools, args)
            result = await handler(args)
            if name == "read_file" and isinstance(result, list):
                # Skill resources can be images or PDFs. Keep their description
                # without forwarding media to a text-only curation model.
                result = "".join(part for part in result if isinstance(part, str))
            elif name in {"read_file", "edit_file"}:
                tools.remember_file(args["path"])
        except Exception as exc:
            if trace:
                trace("tool_failed", tool=name, error_type=type(exc).__name__, error=str(exc))
            if isinstance(exc, (OSError, ValueError)):
                raise ModelRetry(str(exc)) from exc
            raise
        if trace:
            trace("tool_finished", tool=name)
        return result

    if recount is not None:
        changed: set[str] = set()

        @hooks.on.after_tool_execute(tools=("create_file", "edit_file", "delete_file", "rename_file", "run_curator"))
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
    summary = SummarizingCompaction(keep_tokens=window // 4)
    return [
        files, hooks, ReportRemainingBudget(),
        CompactionThreshold(context_window=window, capability=summary),
        summary,
        # An early provider overflow can leave too little history to summarize.
        ClearToolResults(tools=_READ_TOOLS),
    ]

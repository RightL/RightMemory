from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import Any

from .agent_cli import CliAgentExecutor, NO_SESSION_RIGHTMEMORY_SESSION_ID
from .codex_sdk import CodexSdkRunner
from .automatic_effects import (
    advance_effect_watermark as _advance_effect_watermark,
    apply_memory_operation_effect,
    forget_memory_change_pressure_operation,
    memory_change_pressure_points,
)
from .config import CURATION_PARENT_ROLE, CURATOR_ROLES, PrunerConfig, RuntimeConfig, load_config
from .debug import DebugTrace
from .isolated_write import IsolatedWriteResult, IsolatedWriteSupervisor, MainMemoryDirtyError
from .learning import DOMAIN_ROLES
from .prompt import build_instructions
from .prune import build_pruner_message, prune_due_status
from .provider_sessions import ProviderSessionStore
from .provider_threads import ProviderThreadStore
from .retrieve_context import (
    RetrieveContextStore,
    build_retrieve_request_text,
    current_memory_head,
    format_current_material_block,
    format_memory_diff_block,
    format_query_block,
    format_updated_material_block,
    load_daily_snapshot,
    memory_diff_since,
)
from .retrieve_selection import (
    RenderedRetrieveSelection,
    RetrieveSelection,
    RetrieveSelectionError,
    RetrieveSelectionRenderer,
    parse_retrieve_selection_json,
)
from .session import (
    MemoryWriteLock,
    MessageSessionStore,
    _ensure_durable_directory,
    _ensure_runtime_gitignore,
    _fsync_directory,
    _fsync_file,
)
from .semantic_operation import FINAL_PHASES, OperationEffect, SemanticOperationRecord, SemanticOperationStore
from .shared_view_files import (
    prepare_file_view_publish_outbox,
    publish_approved_file_views,
    publish_file_view_outbox,
    pull_all_file_views,
    record_file_view_publish_results,
)
from .sync import (
    SyncManager,
    SyncRepairOutcome,
    SyncResult,
    retrieve_sync_needs_deferred,
    schedule_deferred_sync,
)
from .tools import MemoryTools


AUTOMATIC_WRITE_ROLES = {"insight", "pruner", "update"} | CURATOR_ROLES
CYCLE_ROLES = {"insight"}
HISTORY_READ_ROLES = {"historian", "pruner"}
SYNC_TOOL_ROLES = {"sync-reconciler"}
SYNC_DIRTY_STATUS = "dirty"
SYNC_REPAIR_SESSION_ID = "runtime-sync-repair"
SUPPORTED_MODEL_SETTINGS = {
    "max_tokens",
    "temperature",
    "top_p",
    "timeout",
    "parallel_tool_calls",
    "thinking",
    "seed",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "stop_sequences",
    "extra_headers",
    "extra_body",
}
RECOVERABLE_TOOL_ERRORS = (ValueError, FileNotFoundError)
MODEL_REQUEST_LIMIT = 100
THINK_START_TAG = "<think>"
THINK_END_TAG = "</think>"
STATE_EFFECT = "session-state"
PRESSURE_EFFECT = "memory-pressure"
PUBLISH_EFFECT = "file-view-publish"


@dataclass(frozen=True)
class PreparedRetrieveTurn:
    message: str
    query: str
    context_parts: tuple[str, ...]
    prefix_context: str | None
    memory_commit: str | None
    model_history_json: bytes | None


@dataclass(frozen=True)
class CompletedRetrieveTurn:
    rendered: RenderedRetrieveSelection
    model_history_json: bytes | None


_ACTIVE_RETRIEVE_TURN: ContextVar[PreparedRetrieveTurn | None] = ContextVar(
    "rightmemory_active_retrieve_turn",
    default=None,
)


def _complete_retrieve_sync(method: Callable[..., Any]):
    @wraps(method)
    def wrapped(self: RightMemoryRuntime, *args: Any, **kwargs: Any):
        try:
            return method(self, *args, **kwargs)
        finally:
            self._finish_retrieve_sync()

    return wrapped


class RightMemoryRuntime:
    def __init__(
        self,
        config: RuntimeConfig,
        *,
        codex_runner: CodexSdkRunner | None = None,
        curation_config_root: Path | None = None,
        curation_mode: str | None = None,
        curation_task_id: str | None = None,
        curation_scope: str = "all",
    ):
        if config.runtime_mode not in {"standalone", "cli-agent"}:
            raise RuntimeError(f"unsupported runtime mode: {config.runtime_mode}")
        self.config = config
        self._curation_config_root = curation_config_root or config.state_root
        self._curation_mode = curation_mode
        self._curation_task_id = curation_task_id
        if config.retrieve_backend not in {"agent", "embedding"}:
            raise ValueError(f"unsupported retrieval backend: {config.retrieve_backend}")
        if config.retrieve_decision is not None and config.retrieve_backend != "embedding":
            raise ValueError("retrieval decision filtering requires the embedding backend")
        if config.retrieve_filter is not None and config.retrieve_backend != "embedding":
            raise ValueError("retrieval filtering requires the embedding backend")
        self._embedding_retriever = None
        if config.retrieve_backend == "embedding":
            if config.role != "retrieve" or config.embedding is None:
                raise ValueError("embedding retrieval requires the retrieve role and its service configuration")
            from .embedding_retrieval import EmbeddingRetriever

            self._embedding_retriever = EmbeddingRetriever(
                config.memory_root, config.state_root, config.embedding,
                max_output_chars=config.retrieve_max_output_chars,
                decision=config.retrieve_decision,
                trace_event=self._trace,
            )
        self.tools = MemoryTools(config.memory_root, role=config.role, curation_scope=curation_scope)
        self.sessions = MessageSessionStore(config.state_root, config.role)
        self.retrieve_context = RetrieveContextStore(config.state_root)
        self._message_history: list[Any] = []
        self._active_trace: DebugTrace | None = None
        self._sync_manager: SyncManager | None = None
        self._retrieve_sync_result: SyncResult | None = None
        self._retrieved_head: str | None = None
        self._last_write_result: IsolatedWriteResult | None = None
        uses_codex_sdk = config.retrieve_filter is not None or (
            self._embedding_retriever is None
            and config.runtime_mode == "cli-agent"
            and config.agent_cli is not None
            and config.agent_cli.provider == "codex"
        )
        self._codex_runner = codex_runner or (CodexSdkRunner() if uses_codex_sdk else None)
        self._owns_codex_runner = codex_runner is None and self._codex_runner is not None
        self._retrieval_filter = None
        if config.retrieve_filter is not None:
            from .retrieval_filter import RetrievalFilter

            self._retrieval_filter = RetrievalFilter(
                config.retrieve_filter, self._codex_runner, trace_event=self._trace,
            )
        self.agent = (
            None if self._embedding_retriever is not None
            else self._build_cli_agent() if config.runtime_mode == "cli-agent" else self._build_agent()
        )

    @_complete_retrieve_sync
    def run_turn(self, message: str, *, operation_id: str | None = None) -> str:
        if self.config.role in AUTOMATIC_WRITE_ROLES:
            self._last_write_result = None
            turn_kwargs: dict[str, object] = {"allow_internal_session": True}
            if operation_id is not None:
                turn_kwargs["operation_id"] = operation_id
            output = self._run_session_turn_unlocked(
                NO_SESSION_RIGHTMEMORY_SESSION_ID,
                message,
                **turn_kwargs,
            )
            return output
        self._last_write_result = None
        return self._run_turn_unlocked(message)

    @_complete_retrieve_sync
    def run_chat_turn(
        self,
        message: str,
        session_id: str | None = None,
        *,
        operation_id: str | None = None,
    ) -> str:
        if self._embedding_retriever is not None or self.config.runtime_mode != "cli-agent":
            if session_id is None:
                return self.run_turn(message, operation_id=operation_id)
            return self.run_session_turn(session_id, message, operation_id=operation_id)
        if self.config.role == "retrieve" and session_id is not None:
            return self.run_session_turn(session_id, message)
        if self._should_isolate_write_turn():
            return self.run_turn(message, operation_id=operation_id)
        self._last_write_result = None
        return self._run_cli_process_turn_unlocked(message)

    def _run_turn_unlocked(self, message: str) -> str:
        if not message.strip():
            raise ValueError("message must not be empty")
        if self._embedding_retriever is not None:
            return self._run_session_embedding(NO_SESSION_RIGHTMEMORY_SESSION_ID, message)
        if self.config.runtime_mode == "cli-agent":
            result, post_sync = self._run_locked_turn(
                lambda: self._run_session_cli_agent(NO_SESSION_RIGHTMEMORY_SESSION_ID, message)
            )
            if post_sync is not None:
                self._run_sync_reconciler(post_sync)
            self._publish_file_views_after_write()
            return str(result)
        self._pull_file_views_for_retrieve()
        prepared = self._prepare_retrieve_turn(
            NO_SESSION_RIGHTMEMORY_SESSION_ID,
            message,
        )
        if self.config.role == "retrieve":
            completed, post_sync = self._run_locked_turn(
                lambda: self._run_retrieve_model(prepared)
            )
            output = completed.rendered.text
            self._record_successful_retrieve_turn(
                NO_SESSION_RIGHTMEMORY_SESSION_ID,
                prepared,
                completed,
            )
        else:
            result, post_sync = self._run_locked_turn(
                lambda: self.agent.run_sync(
                    prepared.message,
                    message_history=self._message_history or None,
                    model_settings=self._model_settings(),
                    usage_limits=self._usage_limits(),
                )
            )
            output = self._result_output(result)
            self._store_message_history_from_result(result)
        if post_sync is not None:
            self._run_sync_reconciler(post_sync)
        self._publish_file_views_after_write()
        return output

    def _run_cli_process_turn_unlocked(self, message: str) -> str:
        if not message.strip():
            raise ValueError("message must not be empty")
        result, post_sync = self._run_locked_turn(
            lambda: self._run_session_cli_agent(
                NO_SESSION_RIGHTMEMORY_SESSION_ID,
                message,
                process_local=True,
            )
        )
        if post_sync is not None:
            self._run_sync_reconciler(post_sync)
        self._publish_file_views_after_write()
        return str(result)

    @_complete_retrieve_sync
    def run_session_turn(
        self,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
        include_returned: bool = False,
        operation_id: str | None = None,
    ) -> str:
        self._last_write_result = None
        turn_kwargs: dict[str, object] = {
            "on_started": on_started,
            "include_returned": include_returned,
        }
        if operation_id is not None:
            turn_kwargs["operation_id"] = operation_id
        return self._run_session_turn_unlocked(session_id, message, **turn_kwargs)

    def prepare_session_turn_external(
        self,
        session_id: str,
        message: str,
        *,
        operation_id: str,
        external_finalizer: str,
    ) -> IsolatedWriteResult:
        """Prepare an isolated semantic turn without landing it in the active root."""
        if not self._should_isolate_write_turn():
            raise RuntimeError("external finalization requires an isolated automatic-write role")
        self._last_write_result = None
        self._run_session_turn_isolated(
            session_id,
            message,
            operation_id=operation_id,
            external_finalizer=external_finalizer,
        )
        if self._last_write_result is None or not self._last_write_result.prepared:
            raise RuntimeError("external semantic turn did not produce a prepared result")
        return self._last_write_result

    def complete_session_turn_external(
        self,
        session_id: str,
        *,
        operation_id: str,
        external_finalizer: str,
        landed_commit: str,
    ) -> str:
        """Confirm external publication, then apply local operation effects."""
        supervisor = IsolatedWriteSupervisor(self.config.memory_root, self.config.role)
        result = supervisor.complete_external(
            operation_id,
            external_finalizer=external_finalizer,
            landed_commit=landed_commit,
        )
        self._last_write_result = result
        state = _IsolatedStateOverlay(
            self.config.state_root,
            self.config.role,
            session_id,
            operation_id=operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        with self.sessions.locked(session_id):
            self._run_operation_effects(operation_id, state, effect_names={STATE_EFFECT})
        self._run_operation_effects(operation_id, state, exclude_effects={STATE_EFFECT})
        self._retry_pending_operation_effects(exclude=operation_id)
        return str(result.output)

    def restart_session_turn_external(
        self,
        session_id: str,
        *,
        operation_id: str,
        external_finalizer: str,
        reason: str,
    ) -> None:
        """Reset a prepared turn after its semantic base loses the Git fence."""
        supervisor = IsolatedWriteSupervisor(self.config.memory_root, self.config.role)
        supervisor.restart_external(
            operation_id,
            external_finalizer=external_finalizer,
            reason=reason,
        )
        store = SemanticOperationStore(self.config.memory_root)
        store.clear_effect_state(operation_id, PUBLISH_EFFECT)
        state = _IsolatedStateOverlay(
            self.config.state_root,
            self.config.role,
            session_id,
            operation_id=operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        try:
            state.archive_failed_provider_session()
        finally:
            state.cleanup()

    def supersede_session_turn_external(
        self,
        session_id: str,
        *,
        operation_id: str,
        external_finalizer: str,
        landed_commit: str,
    ) -> None:
        """Discard local prepared effects after another lease owner publishes."""
        supervisor = IsolatedWriteSupervisor(self.config.memory_root, self.config.role)
        supervisor.supersede_external(
            operation_id,
            external_finalizer=external_finalizer,
            landed_commit=landed_commit,
        )
        store = SemanticOperationStore(self.config.memory_root)
        store.clear_effect_state(operation_id, PUBLISH_EFFECT)
        state = _IsolatedStateOverlay(
            self.config.state_root,
            self.config.role,
            session_id,
            operation_id=operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        try:
            state.archive_failed_provider_session()
        finally:
            state.cleanup()

    def supersede_running_session_turn(
        self,
        session_id: str,
        *,
        operation_id: str,
        landed_commit: str,
    ) -> None:
        """Discard abandoned local execution after its Git batch became terminal."""
        supervisor = IsolatedWriteSupervisor(self.config.memory_root, self.config.role)
        supervisor.supersede_running(
            operation_id,
            landed_commit=landed_commit,
            reason="superseded by a terminal synchronized queue transaction",
        )
        store = SemanticOperationStore(self.config.memory_root)
        store.clear_effect_state(operation_id, PUBLISH_EFFECT)
        state = _IsolatedStateOverlay(
            self.config.state_root,
            self.config.role,
            session_id,
            operation_id=operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        try:
            state.archive_failed_provider_session()
        finally:
            state.cleanup()

    def _run_session_turn_unlocked(
        self,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
        allow_internal_session: bool = False,
        include_returned: bool = False,
        operation_id: str | None = None,
    ) -> str:
        if not message.strip():
            raise ValueError("message must not be empty")
        if session_id == NO_SESSION_RIGHTMEMORY_SESSION_ID and not allow_internal_session:
            raise ValueError(f"session id is reserved for internal no-session turns: {session_id}")
        with self._debug_trace(session_id) as trace:
            self._trace(
                "run_started",
                message=message,
                model_id=self._trace_model_id(),
                api_base=self.config.api_base,
            )
            try:
                isolate_write = self._should_isolate_write_turn()
                run_session = (
                    self._run_session_embedding
                    if self._embedding_retriever is not None
                    else self._run_session_cli_agent
                    if self.config.runtime_mode == "cli-agent"
                    else self._run_session_model
                )
                direct_kwargs: dict[str, object] = {}
                if on_started is not None:
                    direct_kwargs["on_started"] = on_started
                if include_returned:
                    direct_kwargs["include_returned"] = True
                direct_callback = lambda: run_session(session_id, message, **direct_kwargs)
                operation_kwargs: dict[str, object] = {}
                if operation_id is not None:
                    operation_kwargs["operation_id"] = operation_id
                if on_started is None:
                    isolated_callback = lambda: self._run_session_turn_isolated(
                        session_id,
                        message,
                        **operation_kwargs,
                    )
                else:
                    isolated_callback = lambda: self._run_session_turn_isolated(
                        session_id,
                        message,
                        on_started=on_started,
                        **operation_kwargs,
                    )
                if isolate_write:
                    run_callback = isolated_callback
                else:
                    run_callback = direct_callback
                result, post_sync = self._run_locked_turn(run_callback, isolate_write=isolate_write)
            except Exception as exc:
                self._trace("run_failed", error_type=type(exc).__name__, error=str(exc))
                raise
            if post_sync is not None:
                self._run_sync_reconciler(post_sync)
            if not isolate_write:
                self._publish_file_views_after_write()
            output = self._result_output(result)
            self._trace("run_finished", output=output)
        return output

    def run_cycle(
        self,
        session_id: str,
        operator_hint: str | None = None,
        *,
        operation_id: str | None = None,
    ) -> str:
        if self.config.role not in CYCLE_ROLES:
            raise ValueError("run_cycle requires the insight role")
        hint = (operator_hint or "none").strip() or "none"
        message = "\n".join(
            (
                "<rightmemory_cycle>",
                f"role: {self.config.role}",
                f"operator_hint: {hint}",
                "</rightmemory_cycle>",
            )
        )
        return self.run_session_turn(session_id, message, operation_id=operation_id)

    def run_prune_turn(
        self,
        session_id: str,
        pruner_config: PrunerConfig,
        *,
        operation_id: str | None = None,
    ) -> str:
        if self.config.role != "pruner":
            raise ValueError("run_prune_turn requires pruner role")
        if session_id == NO_SESSION_RIGHTMEMORY_SESSION_ID:
            raise ValueError(f"session id is reserved for internal no-session turns: {session_id}")
        with self._debug_trace(session_id) as trace:
            self._trace(
                "run_started",
                message="prune generation check",
                model_id=self._trace_model_id(),
                api_base=self.config.api_base,
            )
            try:
                isolate_write = self._should_isolate_write_turn()
                if isolate_write:
                    run_callback = lambda: self._run_prune_turn_isolated(
                        session_id,
                        pruner_config,
                        operation_id=operation_id,
                    )
                else:
                    run_callback = lambda: self._run_prune_turn_direct(session_id, pruner_config)
                result, post_sync = self._run_locked_turn(run_callback, isolate_write=isolate_write)
            except Exception as exc:
                self._trace("run_failed", error_type=type(exc).__name__, error=str(exc))
                raise
            if post_sync is not None:
                self._run_sync_reconciler(post_sync)
            if not isolate_write:
                self._publish_file_views_after_write()
            output = self._result_output(result)
            self._trace("run_finished", output=output)
        return output

    def _run_session_embedding(
        self,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
        include_returned: bool = False,
    ) -> str:
        assert self._embedding_retriever is not None
        from .embedding_retrieval import EmbeddingServiceError
        from .retrieval_decision import DecisionServiceError

        # Separate bookkeeping leaves the existing retriever's conversation and coverage intact.
        with MessageSessionStore(self.config.state_root, "retrieve-embedding").locked(session_id) as session:
            self._pull_file_views_for_retrieve()
            if on_started is not None:
                on_started()
            for attempt in range(2):
                try:
                    retrieval_started = time.perf_counter()
                    result = self._embedding_retriever.retrieve(message)
                except (EmbeddingServiceError, DecisionServiceError) as exc:
                    if self.config.agent_cli is None and self.config.model_id is None:
                        raise
                    is_decision = isinstance(exc, DecisionServiceError)
                    logging.getLogger(__name__).warning(
                        "%s failed; using the configured agent retriever for this query",
                        "Decision service" if is_decision else "Embedding service",
                    )
                    self._trace(
                        "embedding_retrieval_fallback",
                        backend="agent",
                        reason="decision_service_error" if is_decision else "embedding_service_error",
                    )
                    return self._run_retrieve_fallback(session_id, message, include_returned=include_returned)
                self._trace("embedding_retrieval_finished", result_count=len(result.entries),
                            duration_ms=(time.perf_counter() - retrieval_started) * 1000,
                            output_chars=len(result.text))
                output = result.text
                if self._retrieval_filter is not None and result.entries:
                    filter_started = time.perf_counter()
                    output = self._retrieval_filter.run(message, result.text)
                    if len(output) > self.config.retrieve_max_output_chars:
                        raise RetrieveSelectionError("Filtered retrieval exceeds the configured output limit")
                    self._trace("retrieval_filter_finished", model=self.config.retrieve_filter.model,
                                reasoning_effort=self.config.retrieve_filter.reasoning_effort,
                                duration_ms=(time.perf_counter() - filter_started) * 1000,
                                input_chars=len(result.text), output_chars=len(output))
                with MemoryWriteLock(self.config.memory_root):
                    if self._retrieval_filter is not None and result.entries:
                        from .retrieval_index import build_retrieval_corpus

                        if build_retrieval_corpus(self.config.memory_root).fingerprint != result.fingerprint:
                            self._trace("retrieval_filter_source_changed", attempt=attempt + 1)
                            continue
                    memory_commit = current_memory_head(self.config.memory_root)
                    self._retrieved_head = memory_commit
                break
            else:
                raise RuntimeError("Memory changed during both filtered retrieval attempts; retry the query")
            session.save_json(json.dumps({
                "session_id": session_id,
                "memory_commit": memory_commit,
                "source_fingerprint": result.fingerprint,
                "entries": {entry.key: entry.version for entry in result.entries},
            }, ensure_ascii=False).encode("utf-8"))
            # Every query already allows previously returned content, including --include-returned calls.
            return output

    def _run_retrieve_fallback(self, session_id: str, message: str, *, include_returned: bool) -> str:
        config = replace(
            self.config,
            retrieve_backend="agent",
            embedding=None,
            retrieve_decision=None,
            retrieve_filter=None,
        )
        fallback = RightMemoryRuntime(config, codex_runner=self._codex_runner)
        fallback._active_trace = self._active_trace
        try:
            run = fallback._run_session_cli_agent if config.runtime_mode == "cli-agent" else fallback._run_session_model
            return run(session_id, message, include_returned=include_returned)
        finally:
            try:
                fallback._finish_retrieve_sync()
            finally:
                fallback.cleanup()

    def _run_session_model(
        self,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
        include_returned: bool = False,
    ):
        with self.sessions.locked(session_id) as session:
            self._pull_file_views_for_retrieve()
            prepared = self._prepare_retrieve_turn(
                session_id,
                message,
                include_returned=include_returned,
            )
            if self.config.role == "retrieve":
                retrieve_history = (
                    self._load_message_history(prepared.model_history_json)
                    if prepared.model_history_json is not None
                    else None
                )
                self._trace("history_loaded", message_count=len(retrieve_history or []))
            else:
                history_json = session.load_json()
                history = self._load_message_history(history_json) if history_json is not None else None
                self._trace("history_loaded", message_count=len(history or []))
            if on_started is not None:
                on_started()
            self._trace("model_started")
            if self.config.role == "retrieve":
                completed = self._run_retrieve_model(prepared)
                self._trace("model_finished", output=completed.rendered.text)
                self._record_successful_retrieve_turn(session_id, prepared, completed)
                return completed.rendered.text
            result = self.agent.run_sync(
                prepared.message,
                message_history=history,
                model_settings=self._model_settings(),
                usage_limits=self._usage_limits(),
            )
            output = self._result_output(result)
            self._trace("model_finished", output=output)
            session.save_json(self._dump_message_history(result))
            self._trace("history_saved", path=str(session.paths.history))
            return result

    def _run_session_cli_agent(
        self,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
        process_local: bool = False,
        include_returned: bool = False,
    ) -> str:
        with self.sessions.locked(session_id):
            self._pull_file_views_for_retrieve()
            if process_local:
                continuation = self.agent.has_process_session()
            elif self.config.role == "retrieve":
                continuation = (
                    session_id != NO_SESSION_RIGHTMEMORY_SESSION_ID
                    and self.agent.has_saved_session(session_id)
                )
            else:
                continuation = False
            prepared = self._prepare_retrieve_turn(
                session_id,
                message,
                cli_agent_phase="resume" if continuation else "new",
                include_returned=include_returned,
            )
            if on_started is not None:
                on_started()
            self._trace("model_started")
            if self.config.role == "retrieve":
                if process_local:
                    run_agent = lambda request: self.agent.run_process_turn(
                        request,
                        prefix_context=prepared.prefix_context,
                    )
                    retry_has_context = True
                elif session_id == NO_SESSION_RIGHTMEMORY_SESSION_ID:
                    run_agent = lambda request: self.agent.run_one_shot_turn(
                        session_id,
                        request,
                        prefix_context=prepared.prefix_context,
                    )
                    retry_has_context = False
                else:
                    run_agent = lambda request: self.agent.run_session_turn(
                        session_id,
                        request,
                        prefix_context=prepared.prefix_context,
                    )
                    retry_has_context = True
                completed = self._run_retrieve_cli_agent(
                    prepared,
                    run_agent=run_agent,
                    retry_has_context=retry_has_context,
                )
                self._trace("model_finished", output=completed.rendered.text)
                self._record_successful_retrieve_turn(session_id, prepared, completed)
                return completed.rendered.text
            if process_local:
                result = self.agent.run_process_turn(prepared.message)
            else:
                result = self.agent.run_one_shot_turn(session_id, prepared.message)
            self._trace("model_finished", output=str(result))
            return result

    def _run_retrieve_model(
        self,
        prepared: PreparedRetrieveTurn,
    ) -> CompletedRetrieveTurn:
        history = self._retrieve_message_history(prepared)
        active_token = _ACTIVE_RETRIEVE_TURN.set(prepared)
        try:
            result = self.agent.run_sync(
                format_query_block(prepared.query),
                message_history=history or None,
                model_settings=self._model_settings(),
                usage_limits=self._usage_limits(),
            )
        finally:
            _ACTIVE_RETRIEVE_TURN.reset(active_token)
        selection = self._coerce_retrieve_selection(getattr(result, "output", result))
        rendered = self._render_retrieve_selection(prepared, selection)
        return CompletedRetrieveTurn(
            rendered=rendered,
            model_history_json=self._dump_message_history(result),
        )

    def _run_retrieve_cli_agent(
        self,
        prepared: PreparedRetrieveTurn,
        *,
        run_agent: Callable[[str], str],
        retry_has_context: bool,
    ) -> CompletedRetrieveTurn:
        request = prepared.message
        for attempt in range(self.config.max_tool_retries + 1):
            raw = run_agent(request)
            try:
                selection = parse_retrieve_selection_json(str(raw))
                rendered = self._render_retrieve_selection(
                    prepared,
                    selection,
                )
                return CompletedRetrieveTurn(rendered, None)
            except RetrieveSelectionError as exc:
                if attempt >= self.config.max_tool_retries:
                    raise
                retry_original = "" if retry_has_context else prepared.message
                request = _retrieve_retry_request(retry_original, str(exc))
        raise AssertionError("unreachable retrieve retry state")

    def _coerce_retrieve_selection(self, value: object) -> RetrieveSelection:
        if isinstance(value, RetrieveSelection):
            return value
        if isinstance(value, str):
            raise RetrieveSelectionError(
                "standalone retrieve must finish through the native terminal selector, not text"
            )
        try:
            return RetrieveSelection.model_validate(value)
        except Exception as exc:
            raise RetrieveSelectionError(f"terminal output is not a valid retrieve selection: {exc}") from exc

    def _render_retrieve_selection(
        self,
        prepared: PreparedRetrieveTurn,
        selection: RetrieveSelection,
    ) -> RenderedRetrieveSelection:
        renderer = RetrieveSelectionRenderer(
            self.config.memory_root,
            max_output_chars=self.config.retrieve_max_output_chars,
        )
        return renderer.render(
            selection,
        )

    def _retrieve_message_history(self, prepared: PreparedRetrieveTurn) -> list[Any]:
        history = (
            self._load_message_history(prepared.model_history_json)
            if prepared.model_history_json is not None
            else []
        )
        if not prepared.context_parts:
            return history
        try:
            from pydantic_ai.messages import ModelRequest, UserPromptPart
        except ImportError as exc:
            raise RuntimeError("install standalone dependencies with: pip install -e .") from exc
        history.append(
            ModelRequest(
                parts=[
                    UserPromptPart(content=part)
                    for part in prepared.context_parts
                ]
            )
        )
        return history

    def _run_prune_turn_direct(self, session_id: str, pruner_config: PrunerConfig):
        status = prune_due_status(
            self.config.memory_root,
            replace(pruner_config, memory_root=self.config.memory_root),
        )
        if not status.due:
            return status.message
        message = build_pruner_message(status)
        if self.config.runtime_mode == "cli-agent":
            return self._run_session_cli_agent(session_id, message)
        return self._run_session_model(session_id, message)

    def _run_session_turn_isolated(
        self,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
        operation_id: str | None = None,
        external_finalizer: str | None = None,
    ):
        def run_in_operation(worktree: Path, state_root: Path):
            if on_started is None:
                return self._run_session_turn_in_worktree(worktree, state_root, session_id, message)
            return self._run_session_turn_in_worktree(
                worktree,
                state_root,
                session_id,
                message,
                on_started=on_started,
            )

        return self._run_isolated_operation(
            session_id,
            operation_id,
            {"kind": "semantic-turn", "message": message},
            run_in_operation,
            external_finalizer=external_finalizer,
        )

    def _run_prune_turn_isolated(
        self,
        session_id: str,
        pruner_config: PrunerConfig,
        *,
        operation_id: str | None = None,
    ):
        return self._run_isolated_operation(
            session_id,
            operation_id,
            {"kind": "prune-turn"},
            lambda worktree, state_root: self._run_prune_turn_in_worktree(
                worktree,
                state_root,
                session_id,
                pruner_config,
            ),
        )

    def _run_isolated_operation(
        self,
        session_id: str,
        operation_id: str | None,
        operation_input: dict[str, object],
        run_in_operation: Callable[[Path, Path], Any],
        *,
        external_finalizer: str | None = None,
    ):
        clean_operation_id = operation_id or f"{self.config.role}-{uuid.uuid4().hex}"
        operation_input = {
            **operation_input,
            "role": self.config.role,
            "session_id": session_id,
        }
        pressure_points = (
            memory_change_pressure_points(self.config.memory_root)
            if self.config.role == "update"
            else None
        )
        supervisor = IsolatedWriteSupervisor(self.config.memory_root, self.config.role)
        state = _IsolatedStateOverlay(
            self.config.state_root,
            self.config.role,
            session_id,
            operation_id=clean_operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        store = SemanticOperationStore(self.config.memory_root)

        def run_in_worktree(worktree: Path):
            with state as state_root:
                return run_in_operation(worktree, state_root)

        tracked_operation = False
        with self.sessions.locked(session_id):
            try:
                recover_prepared = getattr(supervisor, "recover_prepared", None)
                if callable(recover_prepared):
                    recover_prepared()
                self._recover_pending_session_state(
                    session_id,
                    exclude=clean_operation_id,
                )
                existing = store.read(clean_operation_id)
                if existing is None or existing.phase == "running":
                    store.clear_effect_state(clean_operation_id, PUBLISH_EFFECT)
                result = supervisor.run(
                    run_in_worktree,
                    operation_id=clean_operation_id,
                    operation_input=operation_input,
                    effects_for_outcome=lambda paths, commits: self._operation_effect_plan(
                        session_id,
                        paths,
                        commits,
                        pressure_points=pressure_points,
                    ),
                    prepare_effects=self._prepare_operation_effects,
                    external_finalizer=external_finalizer,
                )
                self._last_write_result = result
                if store.read(clean_operation_id) is None:
                    # Keep test/custom supervisors compatible with the runtime seam.
                    state.promote()
                    cleanup = getattr(state, "cleanup", None)
                    if callable(cleanup):
                        cleanup()
                else:
                    tracked_operation = True
                    self._run_operation_effects(
                        clean_operation_id,
                        state,
                        effect_names={STATE_EFFECT},
                    )
            except Exception:
                record = store.read(clean_operation_id)
                if record is None or record.phase == "running":
                    state.archive_failed_provider_session()
                    cleanup = getattr(state, "cleanup", None)
                    if callable(cleanup):
                        cleanup()
                raise

        if tracked_operation:
            self._run_operation_effects(
                clean_operation_id,
                state,
                exclude_effects={STATE_EFFECT},
            )
            self._retry_pending_operation_effects(exclude=clean_operation_id)
        return result.output

    def _operation_effect_plan(
        self,
        session_id: str,
        changed_paths: tuple[str, ...],
        commits_landed: int,
        *,
        pressure_points: float | None,
    ) -> tuple[OperationEffect, ...]:
        effects = [OperationEffect(STATE_EFFECT, metadata={"session_id": session_id})]
        effects.append(OperationEffect(PUBLISH_EFFECT))
        if (
            self.config.role == "update"
            and commits_landed
            and _changed_memory_paths(changed_paths)
        ):
            if pressure_points is None:
                raise RuntimeError("update pressure points were not prepared")
            effects.append(
                OperationEffect(
                    PRESSURE_EFFECT,
                    metadata={
                        "insight_points": pressure_points,
                    },
                )
            )
        return tuple(effects)

    def _run_operation_effects(
        self,
        operation_id: str,
        state: _IsolatedStateOverlay,
        *,
        effect_names: set[str] | None = None,
        exclude_effects: set[str] | None = None,
    ) -> None:
        store = SemanticOperationStore(self.config.memory_root)
        try:
            with store.effects_locked(operation_id):
                record = store.read(operation_id)
                if record is None:
                    raise FileNotFoundError(f"semantic operation does not exist: {operation_id}")
                if record.phase not in FINAL_PHASES:
                    return
                effects = store.list_pending_effects(operation_id)
                for effect in effects:
                    if effect_names is not None and effect.name not in effect_names:
                        continue
                    if exclude_effects is not None and effect.name in exclude_effects:
                        continue
                    try:
                        self._apply_operation_effect(record, effect, state)
                        store.mark_effect(operation_id, effect.name, "done")
                        if effect.name == PRESSURE_EFFECT:
                            try:
                                forget_memory_change_pressure_operation(
                                    self.config.memory_root,
                                    operation_id,
                                )
                            except Exception:
                                pass
                    except Exception as exc:
                        try:
                            store.mark_effect(
                                operation_id,
                                effect.name,
                                "failed",
                                error=f"{type(exc).__name__}: {exc}",
                            )
                        except Exception:
                            pass
                        self._warn_operation_effect_failure(operation_id, effect.name, exc)
                latest = store.read(operation_id)
                if latest is not None and any(
                    effect.name == PUBLISH_EFFECT and effect.status == "done"
                    for effect in latest.effects
                ):
                    try:
                        store.clear_effect_state(operation_id, PUBLISH_EFFECT)
                    except Exception:
                        pass
        except Exception as exc:
            self._warn_operation_effect_failure(operation_id, "effect-replay", exc)

    def _recover_pending_session_state(self, session_id: str, *, exclude: str) -> None:
        store = SemanticOperationStore(self.config.memory_root)

        def pending_state_records() -> list[SemanticOperationRecord]:
            records = []
            for record in store.list_outstanding_records():
                if (
                    record.operation_id == exclude
                    or record.phase not in FINAL_PHASES
                    or record.input_data.get("role") != self.config.role
                    or record.input_data.get("session_id") != session_id
                    or not any(
                        effect.name == STATE_EFFECT and effect.status != "done"
                        for effect in record.effects
                    )
                ):
                    continue
                records.append(record)
            return records

        records = pending_state_records()
        records.sort(
            key=lambda record: (
                record.outcome.sequence if record.outcome is not None else 0,
                record.operation_id,
            )
        )
        for record in records:
            state = _IsolatedStateOverlay(
                self.config.state_root,
                self.config.role,
                session_id,
                operation_id=record.operation_id,
                seed_provider_session=self.config.runtime_mode != "cli-agent",
            )
            self._run_operation_effects(
                record.operation_id,
                state,
                effect_names={STATE_EFFECT},
            )

        if pending_state_records():
            raise RuntimeError(
                f"previous semantic session state is still pending for {self.config.role}/{session_id}"
            )

    def _warn_operation_effect_failure(self, operation_id: str, effect_name: str, exc: Exception) -> None:
        self._trace(
            "operation_effect_failed",
            operation_id=operation_id,
            effect=effect_name,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        print(
            f"Warning: semantic operation {operation_id} is saved, but effect "
            f"{effect_name} is pending: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )

    def _apply_operation_effect(
        self,
        record: SemanticOperationRecord,
        effect: OperationEffect,
        state: _IsolatedStateOverlay,
    ) -> None:
        outcome = record.outcome
        if outcome is None:
            raise RuntimeError(f"completed operation has no outcome: {record.operation_id}")
        if effect.name == STATE_EFFECT:
            state.promote_if_current(record.operation_id, outcome.sequence)
            return
        apply_memory_operation_effect(self.config.memory_root, record, effect)

    def _retry_pending_operation_effects(self, *, exclude: str) -> None:
        store = SemanticOperationStore(self.config.memory_root)
        try:
            candidates = [
                record
                for record in store.list_outstanding_records()
                if record.operation_id != exclude
                and record.phase in FINAL_PHASES
                and record.input_data.get("role") == self.config.role
                and store.list_pending_effects(record.operation_id)
            ]
        except Exception as exc:
            self._warn_operation_effect_failure(exclude, "pending-effect-scan", exc)
            return
        if not candidates:
            return

        # One durable round-robin step keeps retries bounded without starvation.
        try:
            record = store.choose_effect_retry(f"role:{self.config.role}", candidates)
        except Exception as exc:
            self._warn_operation_effect_failure(exclude, "effect-retry-cursor", exc)
            return
        if record is None:
            return
        session_id = record.input_data.get("session_id")
        if not isinstance(session_id, str):
            return
        state = _IsolatedStateOverlay(
            self.config.state_root,
            self.config.role,
            session_id,
            operation_id=record.operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        with self.sessions.locked(session_id):
            self._run_operation_effects(
                record.operation_id,
                state,
                effect_names={STATE_EFFECT},
            )
        self._run_operation_effects(
            record.operation_id,
            state,
            exclude_effects={STATE_EFFECT},
        )

    def _run_prune_turn_in_worktree(
        self,
        worktree: Path,
        state_root: Path,
        session_id: str,
        pruner_config: PrunerConfig,
    ):
        status = prune_due_status(worktree, replace(pruner_config, memory_root=worktree))
        if not status.due:
            return status.message
        return self._run_session_turn_in_worktree(worktree, state_root, session_id, build_pruner_message(status))

    def _run_session_turn_in_worktree(
        self,
        worktree: Path,
        state_root: Path,
        session_id: str,
        message: str,
        *,
        on_started: Callable[[], None] | None = None,
    ):
        nested_config = replace(
            self.config,
            memory_root=worktree,
            state_root=state_root,
            fresh_provider_session=self.config.runtime_mode == "cli-agent",
            sync=replace(self.config.sync, memory_root=worktree, enabled=False),
        )
        nested = RightMemoryRuntime(
            nested_config, codex_runner=self._codex_runner,
            curation_config_root=self._curation_config_root,
            curation_mode=self._curation_mode,
        )
        nested._active_trace = self._active_trace
        try:
            if nested.config.runtime_mode == "cli-agent":
                if on_started is None:
                    run_cli = lambda: nested._run_session_cli_agent(session_id, message)
                else:
                    run_cli = lambda: nested._run_session_cli_agent(session_id, message, on_started=on_started)
                result, _post_sync = nested._run_locked_turn(
                    run_cli
                )
                return result
            if on_started is None:
                run_model = lambda: nested._run_session_model(session_id, message)
            else:
                run_model = lambda: nested._run_session_model(session_id, message, on_started=on_started)
            result, _post_sync = nested._run_locked_turn(run_model)
            return result
        finally:
            nested.cleanup()

    def _run_locked_turn(self, run_model: Callable[[], Any], *, isolate_write: bool = False) -> tuple[Any, Any | None]:
        if isolate_write:
            return self._run_isolated_locked_turn(run_model)
        if self.config.role not in AUTOMATIC_WRITE_ROLES or not self.config.sync.enabled:
            with self._memory_write_lock():
                return run_model(), None

        repaired = False
        while True:
            preflight_repair = self._sync_preflight_locked()
            if preflight_repair is None:
                with self._memory_write_lock():
                    result = run_model()
                self._sync_after_semantic_turn()
                return result, None
            if repaired:
                raise RuntimeError(
                    f"sync repair did not clear {preflight_repair.status} state: {preflight_repair.message}"
                )
            self._run_sync_reconciler(preflight_repair)
            repaired = True

    def _run_isolated_locked_turn(self, run_model: Callable[[], Any]) -> tuple[Any, Any | None]:
        if self.config.role not in AUTOMATIC_WRITE_ROLES:
            return run_model(), None

        dirty_main_repaired = False
        repaired = False
        while True:
            if self.config.sync.enabled:
                preflight_repair = self._sync_preflight_locked()
                if preflight_repair is not None:
                    if repaired:
                        raise RuntimeError(
                            f"sync repair did not clear {preflight_repair.status} state: {preflight_repair.message}"
                        )
                    self._run_sync_reconciler(preflight_repair)
                    repaired = True
                    continue
            try:
                result = run_model()
            except MainMemoryDirtyError as exc:
                if dirty_main_repaired:
                    paths = ", ".join(exc.paths) if exc.paths else "memory files"
                    raise RuntimeError(f"dirty-main repair did not clear memory files: {paths}") from exc
                self._run_dirty_main_reconciler(exc.paths)
                dirty_main_repaired = True
                continue
            if self.config.sync.enabled:
                self._sync_after_semantic_turn()
            return result, None

    def _should_isolate_write_turn(self) -> bool:
        return self.config.role in AUTOMATIC_WRITE_ROLES and self.config.memory_root == self.config.state_root

    def _sync(self) -> SyncManager:
        if self._sync_manager is None:
            self._sync_manager = SyncManager(self.config.sync)
        return self._sync_manager

    def _sync_preflight_locked(self):
        result = self._sync().pull(repair=self._repair_sync_candidate)
        self._finish_sync_repair(result)
        if result.status == SYNC_DIRTY_STATUS:
            return result
        if result.status in {"conflict", "repair_required"}:
            raise RuntimeError(result.message)
        return None

    def _sync_after_semantic_turn(self):
        if self.config.role not in AUTOMATIC_WRITE_ROLES or not self.config.sync.enabled:
            return None
        result = self._sync().push(repair=self._repair_sync_candidate)
        self._finish_sync_repair(result)
        return None

    def sync_push(self) -> str:
        """Push committed memory changes to the configured Git upstream."""
        result = self._sync().push(repair=self._repair_sync_candidate)
        self._finish_sync_repair(result)
        return result.context_block()

    def _repair_sync_candidate(
        self,
        candidate_root: Path,
        result: SyncResult,
        operation_id: str,
    ) -> SyncRepairOutcome:
        reconciler_config = load_config("sync-reconciler", memory_root=self.config.memory_root)
        if reconciler_config.memory_root != self.config.memory_root:
            raise ValueError(
                "sync-reconciler memory root mismatch: "
                f"current runtime uses {self.config.memory_root}, "
                f"sync-reconciler uses {reconciler_config.memory_root}"
            )
        runtime = RightMemoryRuntime(reconciler_config, codex_runner=self._codex_runner)
        state = _IsolatedStateOverlay(
            reconciler_config.state_root,
            "sync-reconciler",
            SYNC_REPAIR_SESSION_ID,
            operation_id=operation_id,
            seed_provider_session=reconciler_config.runtime_mode != "cli-agent",
        )
        try:
            with state as state_root:
                output = runtime._run_session_turn_in_worktree(
                    candidate_root,
                    state_root,
                    SYNC_REPAIR_SESSION_ID,
                    self._sync().repair_message(result),
                )
        finally:
            runtime.cleanup()
        return SyncRepairOutcome(
            str(output),
            effects=(
                OperationEffect(
                    STATE_EFFECT,
                    metadata={"role": "sync-reconciler", "session_id": SYNC_REPAIR_SESSION_ID},
                ),
            ),
        )

    def _finish_sync_repair(self, result: SyncResult) -> None:
        store = SemanticOperationStore(self.config.memory_root)
        records: dict[str, SemanticOperationRecord] = {}
        operation_id = result.operation_id
        if isinstance(operation_id, str) and operation_id:
            try:
                record = store.read(operation_id)
            except Exception as exc:
                print(
                    f"warning: could not inspect sync repair state for {operation_id}: {exc}",
                    file=sys.stderr,
                )
            else:
                if record is not None and record.input_data.get("kind") == "sync-repair":
                    records[record.operation_id] = record
        try:
            for record in store.list_outstanding_records():
                if (
                    record.phase in FINAL_PHASES
                    and record.outcome is not None
                    and record.input_data.get("kind") == "sync-repair"
                    and any(effect.name == STATE_EFFECT and effect.status != "done" for effect in record.effects)
                ):
                    records[record.operation_id] = record
        except Exception as exc:
            print(
                f"warning: could not scan pending sync repair state: {exc}",
                file=sys.stderr,
            )

        ordered = sorted(
            records.values(),
            key=lambda record: (
                record.outcome.sequence if record.outcome is not None else 0,
                record.operation_id,
            ),
        )
        for record in ordered:
            self._finish_sync_repair_record(store, record)

    def _finish_sync_repair_record(
        self,
        store: SemanticOperationStore,
        record: SemanticOperationRecord,
    ) -> None:
        operation_id = record.operation_id
        if record.phase not in FINAL_PHASES or record.outcome is None:
            return
        try:
            pending = {effect.name for effect in store.list_pending_effects(operation_id)}
        except Exception as exc:
            print(
                f"warning: could not inspect pending sync repair state for {operation_id}: {exc}",
                file=sys.stderr,
            )
            return
        if STATE_EFFECT not in pending:
            return
        state = _IsolatedStateOverlay(
            self.config.state_root,
            "sync-reconciler",
            SYNC_REPAIR_SESSION_ID,
            operation_id=operation_id,
            seed_provider_session=self.config.runtime_mode != "cli-agent",
        )
        sessions = MessageSessionStore(self.config.state_root, "sync-reconciler")
        try:
            with sessions.locked(SYNC_REPAIR_SESSION_ID):
                state.promote_if_current(operation_id, record.outcome.sequence)
            store.mark_effect(operation_id, STATE_EFFECT, "done")
        except Exception as exc:
            try:
                store.mark_effect(
                    operation_id,
                    STATE_EFFECT,
                    "failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception:
                pass
            print(
                f"warning: sync repair state remains pending for {operation_id}: {exc}",
                file=sys.stderr,
            )

    def _run_sync_reconciler(self, result) -> None:
        reconciler_config = load_config("sync-reconciler", memory_root=self.config.memory_root)
        if reconciler_config.memory_root != self.config.memory_root:
            raise ValueError(
                "sync-reconciler memory root mismatch: "
                f"current runtime uses {self.config.memory_root}, sync-reconciler uses {reconciler_config.memory_root}"
            )
        runtime = RightMemoryRuntime(reconciler_config, codex_runner=self._codex_runner)
        try:
            runtime.run_session_turn(SYNC_REPAIR_SESSION_ID, self._sync().repair_message(result))
        finally:
            runtime.cleanup()

    def _run_dirty_main_reconciler(self, paths: tuple[str, ...]) -> None:
        result = SyncResult(
            "dirty",
            "local main memory has uncommitted changes before automatic semantic work",
            list(paths),
        )
        self._run_sync_reconciler(result)

    @property
    def _is_curation_task(self) -> bool:
        return (
            self.config.role in {CURATION_PARENT_ROLE, *DOMAIN_ROLES.values()}
            and self._curation_task_id is not None
        )

    def _memory_write_lock(self):
        # Curation leases protect the parent and each domain attempt. Distinct
        # domains can edit their assigned files in the shared candidate concurrently.
        if self._is_curation_task or self.config.role in {"historian", "retrieve"}:
            return nullcontext()
        return MemoryWriteLock(self.config.memory_root)

    def _prepare_retrieve_turn(
        self,
        session_id: str,
        message: str,
        *,
        cli_agent_phase: str | None = None,
        include_returned: bool = False,
    ) -> PreparedRetrieveTurn:
        if self.config.role != "retrieve":
            return PreparedRetrieveTurn(
                message=message,
                query=message,
                context_parts=(),
                prefix_context=None,
                memory_commit=None,
                model_history_json=None,
            )
        if cli_agent_phase not in {None, "new", "resume"}:
            raise ValueError("cli_agent_phase must be new, resume, or None")
        if cli_agent_phase == "new":
            self.retrieve_context.reset(session_id)
        snapshot = load_daily_snapshot(self.config.memory_root)
        state = self.retrieve_context.load(session_id)
        new_conversation = (
            cli_agent_phase == "new"
            or (cli_agent_phase is None and state.model_history_json is None)
        )
        current_commit = current_memory_head(self.config.memory_root)
        self._retrieved_head = current_commit
        base_commit = (
            snapshot.base_commit
            if new_conversation
            else state.delivered_memory_commit
        )
        diff = memory_diff_since(self.config.memory_root, base_commit, current_commit)
        diff_block = format_memory_diff_block(diff)

        renderer = RetrieveSelectionRenderer(
            self.config.memory_root,
            max_output_chars=self.config.retrieve_max_output_chars,
        )
        updated_block = format_updated_material_block(
            renderer.changed_delivery_labels(
                state.delivery_coverage,
            )
        )
        current_material_block = ""
        if include_returned:
            current_selection = renderer.current_delivery_selection(
                state.delivery_coverage,
            )
            if (
                current_selection.ids
                or current_selection.sources
            ):
                context_renderer = RetrieveSelectionRenderer(
                    self.config.memory_root,
                    max_output_chars=sys.maxsize,
                )
                current_material = context_renderer.render(
                    current_selection,
                )
                current_material_block = format_current_material_block(
                    current_material.text
                )
        prefix_context = snapshot.text if cli_agent_phase == "new" else None
        from .learning_retrieval import format_learning_index

        context_parts = tuple(
            part
            for part in (
                snapshot.text if new_conversation and prefix_context is None else "",
                diff_block,
                format_learning_index(self.config.memory_root),
                updated_block,
                current_material_block,
            )
            if part.strip()
        )
        request = build_retrieve_request_text(
            context_parts=context_parts,
            query=message,
        )
        return PreparedRetrieveTurn(
            message=request,
            query=message,
            context_parts=context_parts,
            prefix_context=prefix_context,
            memory_commit=current_commit,
            model_history_json=(
                state.model_history_json
                if cli_agent_phase is None
                else None
            ),
        )

    def _record_successful_retrieve_turn(
        self,
        session_id: str,
        prepared: PreparedRetrieveTurn,
        completed: CompletedRetrieveTurn,
    ) -> None:
        if self.config.role != "retrieve":
            return
        self.retrieve_context.record_success(
            session_id,
            memory_commit=prepared.memory_commit,
            model_history_json=completed.model_history_json,
            delivery=completed.rendered.delivery,
        )

    def _pull_file_views_for_retrieve(self) -> None:
        if self.config.role != "retrieve":
            return
        try:
            self._retrieve_sync_result = self._sync().refresh_for_retrieve()
        except Exception as exc:
            self._retrieve_sync_result = SyncResult(
                "error",
                f"retrieve sync refresh failed: {type(exc).__name__}: {exc}",
            )
            print(f"warning: {self._retrieve_sync_result.message}", file=sys.stderr)
        with MemoryWriteLock(self.config.memory_root):
            pull_all_file_views(self.config.memory_root)

    def _finish_retrieve_sync(self) -> None:
        if self.config.role != "retrieve":
            return
        result = self._retrieve_sync_result
        self._retrieve_sync_result = None
        if result is None:
            return

        head, self._retrieved_head = self._retrieved_head, None
        try:
            from .curation_worker import CurationWorker, wake_configured_curation
            if result.status in {"synced", "ahead"}:
                wake_configured_curation(self.config.memory_root)
            elif head:
                wake_configured_curation(self.config.memory_root, retrieved_head=head)
            else:
                # A stopped worker can have local deadlines even when sync is
                # disabled, offline, or the next remote check is not due.
                CurationWorker(self.config.memory_root).recover()
        except Exception as exc:
            print(f"warning: could not wake curation worker after retrieve: {exc}", file=sys.stderr)

        if retrieve_sync_needs_deferred(result):
            try:
                schedule_deferred_sync(self.config.memory_root)
            except Exception as exc:
                print(
                    f"warning: could not schedule deferred sync after retrieve: {exc}",
                    file=sys.stderr,
                )

    def _publish_file_views_after_write(
        self,
        *,
        raise_on_failure: bool = False,
        operation_id: str | None = None,
    ) -> None:
        if self.config.memory_root.resolve() != self.config.state_root.resolve():
            # A prepared curator worktree is unpublished; its coordinator owns
            # publication and the durable effect outbox after the claim lands.
            return
        if self.config.role not in AUTOMATIC_WRITE_ROLES or self.config.role in CURATOR_ROLES:
            return
        if operation_id is None:
            results = publish_approved_file_views(self.config.memory_root)
        else:
            store = SemanticOperationStore(self.config.memory_root)
            record = store.read(operation_id)
            if record is None or record.outcome is None or record.phase not in FINAL_PHASES:
                raise RuntimeError(f"semantic operation has no durable publish outbox: {operation_id}")
            results = publish_file_view_outbox(
                store.effect_state_root(operation_id, PUBLISH_EFFECT),
                operation_id=operation_id,
                credential_root=self.config.memory_root,
            )
        record_file_view_publish_results(self.config.memory_root, results, trigger=f"{self.config.role}-write")
        failures = [result for result in results if getattr(result, "status", None) == "failed"]
        if raise_on_failure and failures:
            detail = "; ".join(f"{result.view_id}: {result.message}" for result in failures)
            raise RuntimeError(f"file-view publish failed: {detail}")

    def _prepare_operation_effects(self, operation_id: str, source_root: Path) -> None:
        store = SemanticOperationStore(self.config.memory_root)
        prepare_file_view_publish_outbox(
            source_root,
            store.effect_state_root(operation_id, PUBLISH_EFFECT),
        )

    def _build_agent(self):
        try:
            from pydantic_ai import Agent
        except ImportError as exc:
            raise RuntimeError("install standalone dependencies with: pip install -e .") from exc

        instructions = build_instructions(
            self.config.memory_root, self.config.role, curation_mode=self._curation_mode,
            curation_task=self._is_curation_task,
        )
        if self._curation_mode == "maintain" and self.config.role in DOMAIN_ROLES.values():
            budget = self.count_curation_tokens()
            instructions += (
                f"\n\nRetained-text budget for {budget['domain']}: "
                f"{budget['retained_text_tokens']:,} of {budget['token_limit']:,} "
                f"{budget['encoding']} tokens. Use count_curation_tokens to recount edited state.\n"
            )
        model = build_model(self.config)
        kwargs: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "tools": self._agent_tools(),
            "retries": self.config.max_tool_retries,
        }
        if self._is_curation_task:
            from .curation_harness import curation_capabilities

            kwargs["capabilities"] = curation_capabilities(
                self.tools, context_window=model.context_window,
                recount=self.count_curation_tokens if self._curation_mode == "maintain" else None,
                trace=self._trace if self.config.debug_trace else None,
            )
        if self.config.role == "retrieve":
            kwargs["output_type"] = RetrieveSelection
        agent = Agent(**kwargs)
        if self.config.role == "retrieve":
            agent.output_validator(self._validate_retrieve_output)
        return agent

    def _validate_retrieve_output(
        self,
        selection: RetrieveSelection,
    ) -> RetrieveSelection:
        prepared = _ACTIVE_RETRIEVE_TURN.get()
        if prepared is None:
            raise RuntimeError("retrieve output validation requires an active retrieve turn")
        try:
            self._render_retrieve_selection(prepared, selection)
        except RetrieveSelectionError as exc:
            from pydantic_ai import ModelRetry

            raise ModelRetry(str(exc)) from exc
        return selection

    def _build_cli_agent(self) -> CliAgentExecutor:
        if self.config.agent_cli is None:
            raise RuntimeError("cli-agent runtime requires agent_cli config")
        kwargs: dict[str, Any] = {
            "state_root": self.config.state_root,
            "curation_config_root": self._curation_config_root,
            "curation_mode": self._curation_mode,
            "fresh_provider_session": self.config.fresh_provider_session,
            "trace_event": self._trace,
        }
        return CliAgentExecutor(
            self.config.memory_root,
            self.config.role,
            self.config.agent_cli,
            codex_runner=self._codex_runner,
            **kwargs,
        )

    def _agent_tools(self) -> list[Callable[..., Any]]:
        if self._is_curation_task:
            return self._curation_tools()
        if self.config.role == "retrieve":
            return [
                self._agent_tool(self.tools.read_detail),
                self._agent_tool(self.tools.read_markdown),
                self._agent_tool(self.tools.read_skill),
                self._agent_tool(self.tools.read_mf),
                self._agent_tool(self.tools.read_learning),
                self._agent_tool(self.tools.search_learning),
            ]
        read_tools = [
            self._agent_tool(self.tools.glob),
            self._agent_tool(self.tools.grep),
            self._agent_tool(self.tools.read),
            self._agent_tool(self.tools.read_command),
            self._agent_tool(self.tools.outline_file),
        ]
        if self.config.role in {CURATION_PARENT_ROLE, *DOMAIN_ROLES.values()}:
            read_tools.extend([
                self._agent_tool(self.tools.read_learning),
                self._agent_tool(self.tools.search_learning),
            ])
            if self._curation_mode == "maintain":
                read_tools.append(self._agent_tool(self.count_curation_tokens))
        if self.config.role != "insight":
            read_tools.append(self._agent_tool(self.tools.validate_memory))
        if self.config.role in HISTORY_READ_ROLES:
            read_tools.extend(
                [
                    self._agent_tool(self.tools.git_log),
                    self._agent_tool(self.tools.git_show_file),
                ]
            )
        if self.config.role == "historian":
            return read_tools
        write_tools = [
            *read_tools,
            self._agent_tool(self.tools.edit_file),
            self._agent_tool(self.tools.create_file),
            self._agent_tool(self.tools.delete_file),
            self._agent_tool(self.tools.rename_file),
            self._agent_tool(self.tools.git_status),
            self._agent_tool(self.tools.git_diff),
            self._agent_tool(self.tools.git_add),
            self._agent_tool(self.tools.git_commit),
        ]
        if self.config.role == "sync-reconciler":
            write_tools.append(self._agent_tool(self.tools.git_discard))
        if self.config.role == "shared-view-builder":
            write_tools.extend(
                [
                    self._agent_tool(self.tools.create_extractive_file_view),
                    self._agent_tool(self.tools.create_generative_file_view),
                    self._agent_tool(self.tools.create_question_view),
                ]
            )
        if self.config.sync.enabled and self.config.role in SYNC_TOOL_ROLES:
            write_tools.append(self._agent_tool(self.sync_push))
        return write_tools

    def _curation_tools(self) -> list[Callable[..., Any]]:
        tools = [
            self._agent_tool(self.tools.create_file),
            self._agent_tool(self.tools.rename_file),
            self._agent_tool(self.tools.delete_file),
        ]
        if self._curation_mode == "update":
            from .curation_history import history_search_description

            search = self._agent_tool(self.search_past_candidates)
            search.__doc__ = history_search_description(self.config.state_root)
            tools.extend([self._agent_tool(self.tools.read_learning), search])
        elif self._curation_mode == "maintain":
            tools.append(self._agent_tool(self.count_curation_tokens))
        if self.config.role == CURATION_PARENT_ROLE:
            dispatch = self._agent_tool(self.run_curator)

            @wraps(dispatch)
            async def run_curator_tool(domain: str, instructions: str = "") -> dict[str, Any]:
                # Pydantic AI forbids running another agent from a synchronous tool.
                return await asyncio.to_thread(dispatch, domain, instructions)

            tools.extend([
                run_curator_tool,
                self._agent_tool(self.tools.git_status),
                self._agent_tool(self.tools.git_diff),
                self._agent_tool(self.tools.validate_memory),
                self._agent_tool(self.tools.git_add),
                self._agent_tool(self.tools.git_commit),
            ])
        return tools

    def search_past_candidates(self, need: str, limit: int = 10, offset: int = 0) -> dict[str, Any]:
        if self._curation_mode != "update" or self._curation_task_id is None:
            raise ValueError("candidate history requires an update task")
        from .learning_service import LearningService

        return LearningService(self.config.state_root).search_past_candidates(
            self._curation_task_id, need, limit, offset,
        )

    def run_curator(self, domain: str, instructions: str = "") -> dict[str, Any]:
        """Run the requested domain curator on this task's shared worktree."""
        if self.config.role != CURATION_PARENT_ROLE or self._curation_task_id is None:
            raise ValueError("running a domain curator requires an active parent curation task")
        from .learning_service import LearningService

        return LearningService(self.config.state_root).run_child(
            self._curation_task_id, domain, instructions=instructions,
        )

    def count_curation_tokens(self, domain: str | None = None) -> dict[str, Any]:
        """Measure edited retained text against a domain's limit. The parent supplies the domain."""
        from .curation_budget import domain_budget

        role_domain = next((key for key, role in DOMAIN_ROLES.items() if role == self.config.role), None)
        domain = role_domain if domain is None else domain
        if domain not in self.tools.curation_domains or (self.config.role != CURATION_PARENT_ROLE and domain != role_domain):
            raise ValueError("choose a curation domain this role can recount: memory, guidance, or skills")
        return domain_budget(
            self.config.memory_root, domain, state_root=self._curation_config_root,
        )

    def _agent_tool(self, tool: Callable[..., Any]) -> Callable[..., Any]:
        wrapped = _retryable_tool(tool)
        if self.config.debug_trace:
            wrapped = self._traceable_tool(wrapped)
        return wrapped

    def _traceable_tool(self, tool: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(tool)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self._trace("tool_started", tool=tool.__name__)
            try:
                result = tool(*args, **kwargs)
            except Exception as exc:
                self._trace("tool_failed", tool=tool.__name__, error_type=type(exc).__name__, error=str(exc))
                raise
            self._trace("tool_finished", tool=tool.__name__, result=_short_trace_value(result))
            return result

        return wrapper

    def _model_settings(self) -> dict[str, Any] | None:
        if not self.config.model_kwargs:
            return None
        unsupported = sorted(set(self.config.model_kwargs) - _supported_model_settings())
        if unsupported:
            joined = ", ".join(unsupported)
            raise ValueError(f"unsupported Pydantic AI model setting(s) in [model.kwargs]: {joined}")
        return dict(self.config.model_kwargs)

    def _usage_limits(self):
        try:
            from pydantic_ai import UsageLimits
        except ImportError as exc:
            raise RuntimeError("install standalone dependencies with: pip install -e .") from exc

        return UsageLimits(request_limit=MODEL_REQUEST_LIMIT)


    @property
    def last_write_result(self) -> IsolatedWriteResult | None:
        return self._last_write_result

    def cleanup(self) -> None:
        try:
            cleanup = getattr(self.agent, "cleanup", None)
            if callable(cleanup):
                cleanup()
        finally:
            if self._owns_codex_runner and self._codex_runner is not None:
                self._codex_runner.close()
                self._owns_codex_runner = False

    def _trace_model_id(self) -> str | None:
        if self.config.model_id is not None:
            return self.config.model_id
        if self.config.agent_cli is not None:
            return self.config.agent_cli.model
        return None

    @contextmanager
    def _debug_trace(self, session_id: str):
        if not self.config.debug_trace:
            yield None
            return
        previous = self._active_trace
        trace = DebugTrace(self.config.state_root, self.config.role, session_id)
        self._active_trace = trace
        try:
            yield trace
        finally:
            self._active_trace = previous

    def _trace(self, event: str, **fields: Any) -> None:
        if self._active_trace is not None:
            self._active_trace.append(event, **fields)

    def _load_message_history(self, data: bytes) -> list[Any]:
        try:
            from pydantic_ai.messages import ModelMessagesTypeAdapter
        except ImportError as exc:
            raise RuntimeError("install standalone dependencies with: pip install -e .") from exc
        return list(ModelMessagesTypeAdapter.validate_json(data))

    def _dump_message_history(self, result: Any) -> bytes:
        all_messages_json = getattr(result, "all_messages_json", None)
        if not callable(all_messages_json):
            raise RuntimeError("Pydantic AI result does not expose all_messages_json()")
        return self._sanitize_message_history_json(bytes(all_messages_json()))

    def _store_message_history_from_result(self, result: Any) -> None:
        all_messages_json = getattr(result, "all_messages_json", None)
        if callable(all_messages_json):
            self._message_history = self._load_message_history(self._dump_message_history(result))
            return
        all_messages = getattr(result, "all_messages", None)
        if callable(all_messages):
            self._message_history = list(all_messages())

    def _result_output(self, result: Any) -> str:
        output = getattr(result, "output", None)
        output = output if output is not None else result
        text = str(output)
        return _strip_visible_thinking(text)

    def _sanitize_message_history_json(self, data: bytes) -> bytes:
        try:
            value = json.loads(data)
        except json.JSONDecodeError:
            return data
        return json.dumps(_sanitize_message_history_value(value), ensure_ascii=False).encode()


class _IsolatedStateOverlay:
    def __init__(
        self,
        state_root: Path,
        role: str,
        session_id: str,
        *,
        operation_id: str | None = None,
        seed_provider_session: bool = True,
    ):
        self.state_root = state_root
        self.role = role
        self.session_id = session_id
        self.seed_provider_session = seed_provider_session
        if operation_id is None:
            self.overlay_root = state_root / ".runtime" / "isolated-state" / f"{role}-{uuid.uuid4().hex}"
        else:
            self.overlay_root = SemanticOperationStore(state_root).state_root(operation_id)

    def __enter__(self) -> Path:
        _ensure_runtime_gitignore(self.state_root / ".runtime")
        shutil.rmtree(self.overlay_root, ignore_errors=True)
        self._seed()
        return self.overlay_root

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        return None

    def cleanup(self) -> None:
        shutil.rmtree(self.overlay_root, ignore_errors=True)

    def promote_if_current(self, operation_id: str, sequence: int) -> bool:
        session_store = MessageSessionStore(self.state_root, self.role)
        history = session_store.paths(self.session_id).history
        watermark = (
            self.state_root
            / ".runtime"
            / "operations"
            / "session-state"
            / self.role
            / history.relative_to(session_store.root)
        )
        current_key: tuple[int, str] | None = None
        if watermark.exists():
            data = json.loads(watermark.read_text(encoding="utf-8"))
            current_id = data.get("operation_id") if isinstance(data, dict) else None
            current_sequence = data.get("sequence") if isinstance(data, dict) else None
            if not isinstance(current_id, str) or type(current_sequence) is not int or current_sequence < 1:
                raise ValueError(f"invalid semantic session-state watermark: {watermark}")
            current_key = (current_sequence, current_id)
        if current_key is not None and current_key > (sequence, operation_id):
            self.cleanup()
            return False

        # Write the ordering fence first. A crash then safely retries the same promotion.
        _write_state_json_file(
            {"operation_id": operation_id, "sequence": sequence},
            watermark,
        )
        self.promote()
        self.cleanup()
        return True

    def promote(self) -> None:
        _ensure_runtime_gitignore(self.state_root / ".runtime")
        for relative_path in [*self._promoted_paths(), *self._provider_thread_paths()]:
            _copy_state_file(self.overlay_root / relative_path, self.state_root / relative_path)

    def archive_failed_provider_session(self) -> None:
        if self.seed_provider_session:
            return
        for relative_path in self._provider_thread_paths():
            _copy_state_file(self.overlay_root / relative_path, self.state_root / relative_path)
        source = ProviderSessionStore(self.overlay_root, self.role).path(self.session_id)
        if not source.exists():
            return
        data = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"provider session record must be a JSON object: {source}")
        archive_session_id = f"failed-isolated-{self.role}-{uuid.uuid4().hex}"
        data["rightmemory_session_id"] = archive_session_id
        destination = ProviderSessionStore(self.state_root, self.role).path(archive_session_id)
        _write_state_json_file(data, destination)

    def _seed(self) -> None:
        for relative_path in self._seeded_paths():
            _copy_state_file(self.state_root / relative_path, self.overlay_root / relative_path)
        _ensure_runtime_gitignore(self.overlay_root / ".runtime")

    def _seeded_paths(self) -> list[Path]:
        paths = [
            MessageSessionStore(self.state_root, self.role).paths(self.session_id).history.relative_to(self.state_root)
        ]
        if self.seed_provider_session:
            paths.append(
                ProviderSessionStore(self.state_root, self.role).path(self.session_id).relative_to(self.state_root)
            )
        return paths

    def _promoted_paths(self) -> list[Path]:
        return [
            MessageSessionStore(self.state_root, self.role).paths(self.session_id).history.relative_to(self.state_root),
            ProviderSessionStore(self.state_root, self.role).path(self.session_id).relative_to(self.state_root),
        ]

    def _provider_thread_paths(self) -> list[Path]:
        root = ProviderThreadStore(self.overlay_root).root
        if not root.exists():
            return []
        return [path.relative_to(self.overlay_root) for path in sorted(root.glob("*/*.json"))]


def _copy_state_file(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    if not source.is_file():
        raise RuntimeError(f"runtime state path is not a file: {source}")
    _ensure_durable_directory(destination.parent)
    tmp_path = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(source, tmp_path)
        _fsync_file(tmp_path)
        os.replace(tmp_path, destination)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    _fsync_directory(destination.parent)


def _write_state_json_file(data: dict[str, Any], destination: Path) -> None:
    _ensure_durable_directory(destination.parent)
    tmp_path = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    content = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, destination)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    _fsync_directory(destination.parent)


def _changed_memory_paths(paths: tuple[str, ...]) -> bool:
    return any(path == "MEMORY.md" or (path.startswith("MEMORY_") and path.endswith(".md")) for path in paths)


def build_model(config: RuntimeConfig):
    if not config.model_id:
        raise RuntimeError("standalone runtime requires model_id")
    if config.model_id.startswith("anthropic/"):
        return _build_anthropic_model(config)
    return _build_openai_compatible_model(config)


def _build_openai_compatible_model(config: RuntimeConfig):
    try:
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.deepseek import DeepSeekProvider
        from pydantic_ai.providers.openai import OpenAIProvider
    except ImportError as exc:
        raise RuntimeError("install standalone dependencies with: pip install -e .") from exc

    provider_kwargs: dict[str, str] = {}
    if config.api_base is not None:
        provider_kwargs["base_url"] = config.api_base
    if config.api_key is not None:
        provider_kwargs["api_key"] = config.api_key
    provider = OpenAIProvider(**provider_kwargs)
    model_name = _openai_model_name(config.model_id)
    profile = (
        DeepSeekProvider.model_profile(model_name)
        if model_name.startswith("deepseek-")
        else None
    )
    return OpenAIChatModel(model_name, provider=provider, profile=profile)


def _build_anthropic_model(config: RuntimeConfig):
    try:
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider
    except ImportError as exc:
        raise RuntimeError("install standalone dependencies with: pip install -e .") from exc

    provider_kwargs: dict[str, str] = {}
    if config.api_base is not None:
        provider_kwargs["base_url"] = config.api_base
    if config.api_key is not None:
        provider_kwargs["api_key"] = config.api_key
    provider = AnthropicProvider(**provider_kwargs)
    model_name = config.model_id.removeprefix("anthropic/")
    return AnthropicModel(model_name, provider=provider)


def _openai_model_name(model_id: str) -> str:
    if model_id.startswith("hosted_vllm/"):
        return model_id.removeprefix("hosted_vllm/")
    if model_id.startswith("openai/"):
        return model_id.removeprefix("openai/")
    return model_id


def _supported_model_settings() -> set[str]:
    try:
        from pydantic_ai.settings import ModelSettings
    except ImportError:
        return SUPPORTED_MODEL_SETTINGS
    annotations = getattr(ModelSettings, "__annotations__", {})
    return set(annotations) or SUPPORTED_MODEL_SETTINGS


def _retryable_tool(tool: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(tool)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return tool(*args, **kwargs)
        except RECOVERABLE_TOOL_ERRORS as exc:
            from pydantic_ai import ModelRetry

            raise ModelRetry(str(exc)) from exc

    return wrapper


def _short_trace_value(value: Any) -> str:
    text = str(value)
    if len(text) > 1000:
        return text[:1000] + "...[truncated]"
    return text


def _retrieve_retry_request(original: str, error: str) -> str:
    return (
        f"{original.rstrip()}\n\n"
        "# Retrieve selection validation error\n\n"
        f"{error}\n\n"
        "Inspect more source context if needed, then submit one replacement selection. "
        "Do not add prose or reuse the invalid selection.\n"
    )


def _sanitize_message_history_value(value: Any, *, in_model_response: bool = False) -> Any:
    if isinstance(value, list):
        return [_sanitize_message_history_value(item, in_model_response=in_model_response) for item in value]
    if isinstance(value, dict):
        child_in_model_response = in_model_response or value.get("kind") == "response"
        sanitized = {
            key: _sanitize_message_history_value(item, in_model_response=child_in_model_response)
            for key, item in value.items()
        }
        if (
            in_model_response
            and sanitized.get("part_kind") == "text"
            and isinstance(sanitized.get("content"), str)
        ):
            sanitized["content"] = _strip_visible_thinking(sanitized["content"])
        return sanitized
    return value


def _strip_visible_thinking(text: str) -> str:
    if THINK_END_TAG in text:
        text = text.rsplit(THINK_END_TAG, 1)[1]
    while THINK_START_TAG in text:
        start = text.find(THINK_START_TAG)
        end = text.find(THINK_END_TAG, start + len(THINK_START_TAG))
        if end < 0:
            text = text[:start]
            break
        text = text[:start] + text[end + len(THINK_END_TAG) :]
    return text.lstrip()

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
import tomllib
from urllib.parse import urlsplit


MEMORY_ROOT_ENV = "RIGHTMEMORY_ROOT"
MEMORY_ROOT = Path(os.environ.get(MEMORY_ROOT_ENV, "~/.rightmemory")).expanduser()
_STATE_ROOT_UNSET = cast(Path, object())
CONFIG_PATH = MEMORY_ROOT / "rightmemory.toml"
ROLES = {
    "historian",
    "insight",
    "pruner",
    "retrieve",
    "shared-view-builder",
    "sync-reconciler",
}
CURATOR_ROLES = {"guidance-curator", "skills-curator"}
CURATION_PARENT_ROLE = "curation-parent"
RUNTIME_ROLES = ROLES | CURATOR_ROLES | {"update", CURATION_PARENT_ROLE}
MODEL_FALLBACK_ROLES = (
    "update",
    "insight",
    "pruner",
    "sync-reconciler",
    "historian",
    "shared-view-builder",
)
DEFAULT_MAX_TOOL_RETRIES = 10
DEFAULT_RETRIEVE_MAX_OUTPUT_CHARS = 100_000
DEFAULT_SYNC_STALE_PULL_HOURS = 24
DEFAULT_PRUNER_GENERATION_COMMITS = 70
DEFAULT_PRUNER_REVIVAL_GRACE_CHECKPOINTS = 2
DEFAULT_INSIGHT_TRIGGER_POINTS = 150.0
DEFAULT_INSIGHT_UPDATE_CANDIDATE_POINTS = 1.0
DEFAULT_INSIGHT_CHECK_INTERVAL_SECONDS = 3000
CODEX_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def default_memory_root() -> Path:
    return Path(os.environ.get(MEMORY_ROOT_ENV, "~/.rightmemory")).expanduser()


def _active_memory_root(memory_root: Path | None) -> Path:
    return MEMORY_ROOT if memory_root is None else Path(memory_root).expanduser()


def _active_config_path(memory_root: Path | None) -> Path:
    if memory_root is None:
        return CONFIG_PATH
    return Path(memory_root).expanduser() / "rightmemory.toml"


@dataclass(frozen=True)
class SyncConfig:
    memory_root: Path = MEMORY_ROOT
    enabled: bool = False
    stale_pull_after_hours: int = DEFAULT_SYNC_STALE_PULL_HOURS


@dataclass(frozen=True)
class InsightWatchConfig:
    memory_root: Path = MEMORY_ROOT
    trigger_points: float = DEFAULT_INSIGHT_TRIGGER_POINTS
    update_candidate_points: float = DEFAULT_INSIGHT_UPDATE_CANDIDATE_POINTS
    check_interval_seconds: int = DEFAULT_INSIGHT_CHECK_INTERVAL_SECONDS


@dataclass(frozen=True)
class PrunerConfig:
    memory_root: Path = MEMORY_ROOT
    generation_commits: int = DEFAULT_PRUNER_GENERATION_COMMITS
    revival_grace_checkpoints: int = DEFAULT_PRUNER_REVIVAL_GRACE_CHECKPOINTS


@dataclass(frozen=True)
class CurationBatchConfig:
    memory_root: Path = MEMORY_ROOT
    trigger_candidates: int = 15
    target_batch_candidates: int = 30
    max_wait_seconds: int = 86_400


@dataclass(frozen=True)
class CurationHistoryConfig:
    recent_candidates: int = 50
    max_candidates: int = 150
    max_age_days: int = 90


@dataclass(frozen=True)
class CurationMaintenanceConfig:
    enabled: bool = False
    weekly: bool = False
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class CurationTokenLimits:
    memory: int = 16_000
    guidance: int = 4_000
    skills: int = 24_000

    def for_domain(self, domain: str) -> int:
        if domain not in {"memory", "guidance", "skills"}:
            raise ValueError(f"unknown curation domain: {domain}")
        return getattr(self, domain)


@dataclass(frozen=True)
class AgentCliConfig:
    provider: str
    model: str | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class EmbeddingRetrieveConfig:
    url: str
    api_key: str | None = field(default=None, repr=False)
    candidate_count: int = 40
    result_count: int = 10
    timeout_seconds: float = 60.0


@dataclass(frozen=True)
class DecisionRetrieveConfig:
    url: str
    api_key: str | None = field(default=None, repr=False)
    model: str | None = None
    threshold: float = 0.2
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class RuntimeConfig:
    role: str
    model_id: str | None = None
    runtime_mode: str = "standalone"
    agent_cli: AgentCliConfig | None = None
    api_base: str | None = None
    api_key: str | None = None
    model_kwargs: dict[str, Any] = field(default_factory=dict)
    memory_root: Path = MEMORY_ROOT
    state_root: Path = _STATE_ROOT_UNSET
    max_tool_retries: int = DEFAULT_MAX_TOOL_RETRIES
    retrieve_max_output_chars: int = DEFAULT_RETRIEVE_MAX_OUTPUT_CHARS
    debug_trace: bool = False
    sync: SyncConfig = field(default_factory=SyncConfig)
    fresh_provider_session: bool = False
    retrieve_backend: str = "agent"
    embedding: EmbeddingRetrieveConfig | None = None
    retrieve_decision: DecisionRetrieveConfig | None = None
    retrieve_filter: AgentCliConfig | None = None

    def __post_init__(self) -> None:
        if self.state_root is _STATE_ROOT_UNSET:
            object.__setattr__(self, "state_root", self.memory_root)


def load_config(role: str, memory_root: Path | None = None) -> RuntimeConfig:
    role = _role(role)
    root = _active_memory_root(memory_root)
    data = _load_raw_config(memory_root)

    if not root.exists():
        raise FileNotFoundError(f"RightMemory memory root does not exist: {root}")

    _reject_unknown_keys(data, _top_level_keys(), "top-level")
    role_section = _role_section(data, role)
    if role == "retrieve":
        backend = role_section.get("backend", "agent")
        if backend not in ("agent", "embedding"):
            raise ValueError("[retrieve].backend must be agent or embedding")
        if backend == "embedding":
            config = RuntimeConfig(
                role=role,
                memory_root=root,
                state_root=root,
                retrieve_backend="embedding",
                embedding=_embedding_config(role_section.get("embedding")),
                retrieve_decision=(
                    _retrieve_decision_config(role_section["decision"])
                    if "decision" in role_section
                    else None
                ),
                retrieve_filter=_retrieve_filter_config(role_section["filter"]) if "filter" in role_section else None,
                retrieve_max_output_chars=_retrieve_max_output_chars(role, role_section),
                debug_trace=_debug_trace(data.get("debug", {})),
                sync=_sync_config(data.get("sync", {}), memory_root=root),
            )
            if _has_executor_config(role_section) or "agent_cli" in data:
                fallback = _executor_runtime_config(role, data, role_section, root)
                return replace(fallback, retrieve_backend="embedding", embedding=config.embedding,
                               retrieve_decision=config.retrieve_decision,
                               retrieve_filter=config.retrieve_filter)
            return config
        if "embedding" in role_section:
            raise ValueError('[retrieve.embedding] requires backend = "embedding"')
        if "decision" in role_section:
            raise ValueError('[retrieve.decision] requires backend = "embedding"')
        if "filter" in role_section:
            raise ValueError('[retrieve.filter] requires backend = "embedding"')
    return _executor_runtime_config(role, data, role_section, root)


def _executor_runtime_config(
    role: str, data: dict[str, Any], role_section: dict[str, Any], root: Path,
) -> RuntimeConfig:
    executor_role = role
    if role != "retrieve" and not _has_executor_config(role_section):
        inherited = _fallback_executor_section(data, role)
        if inherited is not None:
            executor_role, role_section = inherited

    has_model = "model" in role_section
    has_agent_cli = "agent_cli" in role_section
    if has_model and has_agent_cli:
        raise ValueError(
            f"[{executor_role}] must not define both [{executor_role}.model] and [{executor_role}.agent_cli]"
        )

    model_section = role_section.get("model") if has_model else None
    if model_section is None:
        return _agent_cli_runtime_config(
            role,
            data,
            role_section,
            executor_role=executor_role,
            memory_root=root,
        )
    if not isinstance(model_section, dict):
        config_path = root / "rightmemory.toml"
        raise ValueError(f"{config_path} must contain a [{executor_role}.model] table")
    _reject_unknown_keys(model_section, {"model_id", "api_base", "api_key", "kwargs"}, f"[{executor_role}.model]")

    model_id = _required_string(model_section, "model_id")
    api_base = _optional_string(model_section, "api_base")
    api_key = _optional_string(model_section, "api_key")
    model_kwargs = _model_kwargs(model_section.get("kwargs", {}))
    reserved_kwargs = {"model_id", "api_base", "api_key"}
    collisions = reserved_kwargs.intersection(model_kwargs)
    if collisions:
        joined = ", ".join(sorted(collisions))
        raise ValueError(f"[model.kwargs] must not redefine reserved model config keys: {joined}")

    return RuntimeConfig(
        role=role,
        model_id=model_id,
        runtime_mode="standalone",
        api_base=api_base,
        api_key=api_key,
        model_kwargs=model_kwargs,
        memory_root=root,
        state_root=root,
        max_tool_retries=DEFAULT_MAX_TOOL_RETRIES,
        retrieve_max_output_chars=_retrieve_max_output_chars(role, role_section),
        debug_trace=_debug_trace(data.get("debug", {})),
        sync=_sync_config(data.get("sync", {}), memory_root=root),
    )


def load_insight_watch_config(memory_root: Path | None = None) -> InsightWatchConfig:
    root = _active_memory_root(memory_root)
    data = _load_raw_config(memory_root)

    if not root.exists():
        raise FileNotFoundError(f"RightMemory memory root does not exist: {root}")

    _reject_unknown_keys(data, _top_level_keys(), "top-level")
    section = data.get("insight", {})
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError("[insight] must be a TOML table")
    _reject_unknown_keys(section, {"model", "agent_cli", "watch"}, "[insight]")

    watch = section.get("watch", {})
    if watch is None:
        watch = {}
    if not isinstance(watch, dict):
        raise ValueError("[insight.watch] must be a TOML table")
    _reject_unknown_keys(
        watch,
        {"trigger_points", "update_candidate_points", "check_interval_seconds"},
        "[insight.watch]",
    )

    return InsightWatchConfig(
        memory_root=root,
        trigger_points=_positive_number(
            watch,
            "trigger_points",
            DEFAULT_INSIGHT_TRIGGER_POINTS,
            "[insight.watch]",
        ),
        update_candidate_points=_positive_number(
            watch,
            "update_candidate_points",
            DEFAULT_INSIGHT_UPDATE_CANDIDATE_POINTS,
            "[insight.watch]",
        ),
        check_interval_seconds=_positive_integer(
            watch,
            "check_interval_seconds",
            DEFAULT_INSIGHT_CHECK_INTERVAL_SECONDS,
            "[insight.watch]",
        ),
    )


def load_pruner_config(memory_root: Path | None = None) -> PrunerConfig:
    root = _active_memory_root(memory_root)
    data = _load_raw_config(memory_root)

    if not root.exists():
        raise FileNotFoundError(f"RightMemory memory root does not exist: {root}")

    _reject_unknown_keys(data, _top_level_keys(), "top-level")
    section = data.get("pruner", {})
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError("[pruner] must be a TOML table")
    _reject_unknown_keys(
        section,
        {"model", "agent_cli", "generation_commits", "revival_grace_checkpoints"},
        "[pruner]",
    )

    return PrunerConfig(
        memory_root=root,
        generation_commits=_positive_integer(
            section,
            "generation_commits",
            DEFAULT_PRUNER_GENERATION_COMMITS,
            "[pruner]",
        ),
        revival_grace_checkpoints=_positive_integer(
            section,
            "revival_grace_checkpoints",
            DEFAULT_PRUNER_REVIVAL_GRACE_CHECKPOINTS,
            "[pruner]",
        ),
    )


def load_sync_config(memory_root: Path | None = None) -> SyncConfig:
    root = _active_memory_root(memory_root)
    data = _load_raw_config(memory_root)
    if not root.exists():
        raise FileNotFoundError(f"RightMemory memory root does not exist: {root}")
    _reject_unknown_keys(data, _top_level_keys(), "top-level")
    return _sync_config(data.get("sync", {}), memory_root=root)


def _curation_section(memory_root: Path | None) -> dict[str, object]:
    root = _active_memory_root(memory_root)
    data = _load_raw_config(memory_root)
    if not root.is_dir():
        raise FileNotFoundError(f"RightMemory memory root does not exist: {root}")
    _reject_unknown_keys(data, _top_level_keys(), "top-level")
    section = data.get("curation", {})
    if not isinstance(section, dict):
        raise ValueError("[curation] must be a TOML table")
    _reject_unknown_keys(section, {"batch", "token_limits", "history", "maintenance"}, "[curation]")
    return section


def load_curation_maintenance_config(memory_root: Path) -> CurationMaintenanceConfig:
    settings = _curation_section(memory_root).get("maintenance", {})
    if not isinstance(settings, dict):
        raise ValueError("[curation.maintenance] must be a TOML table")
    _reject_unknown_keys(settings, {"enabled", "weekly", "reasoning_effort"}, "[curation.maintenance]")
    enabled = settings.get("enabled", False)
    weekly = settings.get("weekly", False)
    if not isinstance(enabled, bool):
        raise ValueError("[curation.maintenance].enabled must be a boolean")
    if not isinstance(weekly, bool):
        raise ValueError("[curation.maintenance].weekly must be a boolean")
    effort = _optional_reasoning_effort("[curation.maintenance]", settings.get("reasoning_effort"))
    return CurationMaintenanceConfig(enabled=enabled, weekly=enabled and weekly, reasoning_effort=effort)


def load_curation_role_config(role: str, memory_root: Path, *, mode: str) -> RuntimeConfig:
    """Resolve the configured parent or domain worker for the claimed task's mode."""
    config = load_config(role, memory_root=memory_root)
    agent = config.agent_cli
    if mode == "maintain" and agent is not None and agent.provider == "codex":
        effort = load_curation_maintenance_config(memory_root).reasoning_effort
        if effort is not None:
            return replace(config, agent_cli=replace(agent, reasoning_effort=effort))
    return config


def load_curation_history_config(memory_root: Path) -> CurationHistoryConfig:
    history = _curation_section(memory_root).get("history", {})
    if not isinstance(history, dict):
        raise ValueError("[curation.history] must be a TOML table")
    defaults = vars(CurationHistoryConfig())
    _reject_unknown_keys(history, set(defaults), "[curation.history]")
    values = {**defaults, **history}
    for key, value in values.items():
        minimum = 0 if key == "max_candidates" else 1
        if type(value) is not int or value < minimum:
            raise ValueError(f"[curation.history].{key} must be an integer of at least {minimum}")
    return CurationHistoryConfig(**values)


def history_embedding_config(memory_root: Path) -> EmbeddingRetrieveConfig | None:
    """Use the existing embedding endpoint without requiring a retrieval agent."""
    retrieve = _role_section(_load_raw_config(memory_root), "retrieve")
    if retrieve.get("backend") == "embedding":
        return _embedding_config(retrieve.get("embedding"))
    return None


def load_curation_batch_config(memory_root: Path | None = None) -> CurationBatchConfig:
    root = _active_memory_root(memory_root)
    batch = _curation_section(memory_root).get("batch", {})
    if not isinstance(batch, dict):
        raise ValueError("[curation.batch] must be a TOML table")
    _reject_unknown_keys(
        batch, {"trigger_candidates", "target_batch_candidates", "max_wait_seconds"},
        "[curation.batch]",
    )
    defaults = CurationBatchConfig(memory_root=root)
    trigger = _positive_integer(batch, "trigger_candidates", defaults.trigger_candidates, "[curation.batch]")
    target = _positive_integer(batch, "target_batch_candidates", defaults.target_batch_candidates, "[curation.batch]")
    wait = _positive_integer(batch, "max_wait_seconds", defaults.max_wait_seconds, "[curation.batch]")
    if target < trigger:
        raise ValueError("[curation.batch] requires target_batch_candidates >= trigger_candidates")
    return CurationBatchConfig(root, trigger, target, wait)


def load_curation_token_limits(memory_root: Path | None = None) -> CurationTokenLimits:
    limits = _curation_section(memory_root).get("token_limits", {})
    if not isinstance(limits, dict):
        raise ValueError("[curation.token_limits] must be a TOML table")
    _reject_unknown_keys(limits, {"memory", "guidance", "skills"}, "[curation.token_limits]")
    defaults = CurationTokenLimits()
    return CurationTokenLimits(**{
        domain: _positive_integer(limits, domain, defaults.for_domain(domain), "[curation.token_limits]")
        for domain in ("memory", "guidance", "skills")
    })


def _load_raw_config(memory_root: Path | None = None) -> dict[str, object]:
    config_path = _active_config_path(memory_root)
    if config_path.exists():
        with config_path.open("rb") as handle:
            return tomllib.load(handle)
    return {}


def _reject_unknown_keys(data: dict[str, object], allowed: set[str], context: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        joined = ", ".join(sorted(unknown))
        raise ValueError(f"unsupported {context} config key(s): {joined}")


def _top_level_keys() -> set[str]:
    return {*RUNTIME_ROLES, "agent_cli", "debug", "sync", "curation"}


def _role_section(data: dict[str, object], role: str) -> dict[str, object]:
    section = data.get(role, {})
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError(f"[{role}] must be a TOML table")
    _reject_unknown_keys(section, _allowed_role_keys(role), f"[{role}]")
    return section


def _allowed_role_keys(role: str) -> set[str]:
    allowed = {"model", "agent_cli"}
    if role == "insight":
        allowed.add("watch")
    if role == "pruner":
        allowed.update({"generation_commits", "revival_grace_checkpoints"})
    if role == "retrieve":
        allowed.update({"max_output_chars", "backend", "embedding", "decision", "filter"})
    return allowed


def _has_executor_config(section: dict[str, object]) -> bool:
    return "model" in section or "agent_cli" in section


def _retrieve_filter_config(value: object) -> AgentCliConfig:
    context = "[retrieve.filter]"
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be a TOML table")
    _reject_unknown_keys(value, {"model", "reasoning_effort"}, context)
    model = value.get("model", "gpt-6-luna")
    effort = value.get("reasoning_effort", "medium")
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"{context}.model must be a non-empty string")
    if not isinstance(effort, str) or effort.strip() not in CODEX_REASONING_EFFORTS:
        raise ValueError(f"{context}.reasoning_effort must be one of: {', '.join(sorted(CODEX_REASONING_EFFORTS))}")
    return AgentCliConfig(provider="codex", model=model.strip(), reasoning_effort=effort.strip())


def _service_url(data: dict[str, object], context: str) -> str:
    value = data.get("url")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context}.url must be a non-empty string")
    url = value.strip().rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError(f"{context}.url must be an HTTP(S) service URL without credentials, query, or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError(f"{context}.url has an invalid port") from exc
    return url


def _optional_table_string(data: dict[str, object], key: str, context: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context}.{key} must be a non-empty string when set")
    return value.strip()


def _retrieve_decision_config(value: object) -> DecisionRetrieveConfig:
    context = "[retrieve.decision]"
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be a TOML table")
    _reject_unknown_keys(value, {"url", "api_key", "model", "threshold", "timeout_seconds"}, context)
    url = _service_url(value, context)
    raw_threshold = value.get("threshold", 0.2)
    if (isinstance(raw_threshold, bool) or not isinstance(raw_threshold, (int, float))
            or not math.isfinite(raw_threshold) or raw_threshold <= 0.0 or raw_threshold > 1.0):
        raise ValueError(f"{context}.threshold must be a number in (0, 1]")
    return DecisionRetrieveConfig(
        url=url,
        api_key=_optional_table_string(value, "api_key", context),
        model=_optional_table_string(value, "model", context),
        threshold=float(raw_threshold),
        timeout_seconds=_positive_number(value, "timeout_seconds", 30.0, context),
    )


def _embedding_config(value: object) -> EmbeddingRetrieveConfig:
    context = "[retrieve.embedding]"
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be a TOML table")
    _reject_unknown_keys(value, {"url", "api_key", "candidate_count", "result_count", "timeout_seconds"}, context)
    url = _service_url(value, context)
    candidates = _positive_integer(value, "candidate_count", 40, context)
    results = _positive_integer(value, "result_count", 10, context)
    if results > candidates:
        raise ValueError(f"{context} requires result_count <= candidate_count")
    return EmbeddingRetrieveConfig(
        url=url,
        api_key=_optional_table_string(value, "api_key", context),
        candidate_count=candidates,
        result_count=results,
        timeout_seconds=_positive_number(value, "timeout_seconds", 60.0, context),
    )


def _fallback_executor_section(data: dict[str, object], role: str) -> tuple[str, dict[str, object]] | None:
    defaults = data.get("agent_cli")
    candidates = MODEL_FALLBACK_ROLES
    if isinstance(defaults, dict) and "model" in defaults:
        # Only curation inherits Update ahead of the configured general model.
        if role != CURATION_PARENT_ROLE and role not in CURATOR_ROLES:
            return None
        candidates = ("update",)
    for candidate in candidates:
        if candidate == role:
            continue
        section = _role_section(data, candidate)
        if _has_executor_config(section):
            return candidate, section
    return None


def _required_string(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"[model].{key} must be a non-empty string")
    return value.strip()


def _optional_string(data: dict[str, object], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"[model].{key} must be a non-empty string when set")
    return value.strip()


def _model_kwargs(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("[model.kwargs] must be a TOML table")
    return dict(value)


def _positive_number(data: dict[str, object], key: str, default: float, context: str) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{context}.{key} must be a positive number")
    return float(value)


def _positive_integer(data: dict[str, object], key: str, default: int, context: str) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{context}.{key} must be a positive integer")
    return value


def _agent_cli_runtime_config(
    role: str,
    data: dict[str, object],
    role_section: dict[str, object],
    *,
    executor_role: str,
    memory_root: Path,
) -> RuntimeConfig:
    global_section = data.get("agent_cli", {})
    if global_section is None:
        global_section = {}
    if not isinstance(global_section, dict):
        raise ValueError("[agent_cli] must be a TOML table")
    _reject_unknown_keys(global_section, {"provider", "model", "reasoning_effort"}, "[agent_cli]")
    default_provider = global_section.get("provider")
    if "model" in global_section or "reasoning_effort" in global_section:
        if default_provider not in ("codex", "claude"):
            raise ValueError("[agent_cli] defaults require a provider")
        if "reasoning_effort" in global_section and default_provider != "codex":
            raise ValueError('[agent_cli].reasoning_effort requires provider = "codex"')

    role_cli = role_section.get("agent_cli", {})
    if role_cli is None:
        role_cli = {}
    if not isinstance(role_cli, dict):
        raise ValueError(f"[{executor_role}.agent_cli] must be a TOML table")
    _reject_unknown_keys(
        role_cli,
        {"provider", "model", "reasoning_effort"},
        f"[{executor_role}.agent_cli]",
    )

    provider = role_cli.get("provider", global_section.get("provider"))
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError(f"[agent_cli].provider or [{executor_role}.agent_cli].provider must be a non-empty string")
    provider = provider.strip()
    if provider not in {"codex", "claude"}:
        raise ValueError("agent_cli provider must be one of: claude, codex")

    # A role switching providers must not receive another provider's model.
    defaults = global_section if provider == default_provider else {}
    model = _optional_agent_cli_model(executor_role, role_cli.get("model", defaults.get("model")))
    reasoning_effort = _optional_reasoning_effort(
        f"[{executor_role}.agent_cli]",
        role_cli.get("reasoning_effort", defaults.get("reasoning_effort")),
    )
    if reasoning_effort is not None and provider != "codex":
        raise ValueError(f"[{executor_role}.agent_cli].reasoning_effort requires provider = \"codex\"")
    return RuntimeConfig(
        role=role,
        model_id=None,
        runtime_mode="cli-agent",
        agent_cli=AgentCliConfig(
            provider=provider,
            model=model,
            reasoning_effort=reasoning_effort,
        ),
        memory_root=memory_root,
        state_root=memory_root,
        max_tool_retries=DEFAULT_MAX_TOOL_RETRIES,
        retrieve_max_output_chars=_retrieve_max_output_chars(role, role_section),
        debug_trace=_debug_trace(data.get("debug", {})),
        sync=_sync_config(data.get("sync", {}), memory_root=memory_root),
    )


def _optional_agent_cli_model(role: str, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"[{role}.agent_cli].model must be a non-empty string when set")
    return value.strip()


def _optional_reasoning_effort(context: str, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() not in CODEX_REASONING_EFFORTS:
        joined = ", ".join(sorted(CODEX_REASONING_EFFORTS))
        raise ValueError(f"{context}.reasoning_effort must be one of: {joined}")
    return value.strip()


def _retrieve_max_output_chars(role: str, role_section: dict[str, object]) -> int:
    if role != "retrieve":
        return DEFAULT_RETRIEVE_MAX_OUTPUT_CHARS
    return _positive_integer(
        role_section,
        "max_output_chars",
        DEFAULT_RETRIEVE_MAX_OUTPUT_CHARS,
        "[retrieve]",
    )


def _debug_trace(value: object) -> bool:
    if value is None:
        return False
    if not isinstance(value, dict):
        raise ValueError("[debug] must be a TOML table")
    _reject_unknown_keys(value, {"trace"}, "[debug]")
    trace = value.get("trace", False)
    if not isinstance(trace, bool):
        raise ValueError("[debug].trace must be a boolean")
    return trace


def _sync_config(section: object, *, memory_root: Path) -> SyncConfig:
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError("[sync] must be a TOML table")
    _reject_unknown_keys(section, {"enabled", "stale_pull_after_hours"}, "[sync]")

    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("[sync].enabled must be a boolean")

    stale_pull_after_hours = section.get("stale_pull_after_hours", DEFAULT_SYNC_STALE_PULL_HOURS)
    if (
        isinstance(stale_pull_after_hours, bool)
        or not isinstance(stale_pull_after_hours, int)
        or stale_pull_after_hours < 1
    ):
        raise ValueError("[sync].stale_pull_after_hours must be a positive integer")

    return SyncConfig(
        memory_root=memory_root,
        enabled=enabled,
        stale_pull_after_hours=stale_pull_after_hours,
    )


def _role(value: str) -> str:
    role = value.strip().lower()
    if role not in RUNTIME_ROLES:
        joined = ", ".join(sorted(RUNTIME_ROLES))
        raise ValueError(f"role must be one of: {joined}")
    return role

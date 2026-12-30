"""Local maintenance readiness for the configured curation worker."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import load_curation_maintenance_config
from .curation_budget import domain_budget
from .learning import LEARNING_DOMAINS


AUTOMATIC_MAINTENANCE_SCOPE = "Automatic maintenance of Memory, Agent Guidance, and Work Skills"


def is_automatic_maintenance(notice: dict) -> bool:
    return (notice.get("mode") == "maintain" and notice.get("scope") == AUTOMATIC_MAINTENANCE_SCOPE
            and notice.get("domain") == "all")


def maintenance_status(
    root: Path, *, source: Path | None = None, now: datetime | None = None,
) -> dict:
    """Check current lengths, also usable on a synchronized claim worktree."""
    config = load_curation_maintenance_config(root)
    budgets = {domain: domain_budget(source or root, domain, state_root=root)
               for domain in LEARNING_DOMAINS}
    oversized = [domain for domain, budget in budgets.items()
                 if 2 * budget["retained_text_tokens"] >= 3 * budget["token_limit"]]
    weekly_at = None
    reason = ""
    if config.weekly:
        from .learning_service import LearningService

        last = LearningService(root).latest_completions().get("maintain_all")
        baseline = (datetime.fromisoformat(last["completed_at"]) if last else
                    datetime.fromtimestamp((root / "rightmemory.toml").stat().st_mtime, UTC))
        weekly_at = baseline + timedelta(days=7)
        if (now or datetime.now(UTC)) >= weekly_at:
            reason = "weekly maintenance due"
    if config.enabled and oversized:
        reason = "at least 150% of limit in " + ", ".join(oversized)
    return {
        "enabled": config.enabled, "weekly": config.weekly, "budgets": budgets,
        "due": bool(reason), "reason": reason,
        "weekly_at": weekly_at.isoformat() if weekly_at else None,
    }

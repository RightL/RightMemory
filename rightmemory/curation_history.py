"""Read-only evidence for an active Update. Never part of the pending batch."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

from .config import history_embedding_config, load_curation_history_config
from .curation_batch import MAX_BATCH_EVIDENCE_CHARS
from .learning import LearningCandidate, LearningClaim, processed_learning_candidates


MAX_RECENT_EVIDENCE_CHARS = 120_000

_LITERAL_GUIDE = (
    "Use space-separated terms likely to appear in the original text. "
    "Any term can match. Records matching more terms rank higher."
)


def history_search_description(root: Path, *, cli: bool = False) -> str:
    """Describe the search available to this curator without contacting the service."""
    try:
        if not load_curation_history_config(root).max_candidates:
            return "History search is disabled for this memory root."
        semantic = history_embedding_config(root) is not None
    except (OSError, ValueError):
        # An optional search configuration must not block other tools.
        return "History search is unavailable. Check the history and retrieval settings."
    query = (
        "Describe what you want to find in natural language. Results are ranked by semantic relevance, "
        "even when the original wording or subject matter differs."
        if semantic else _LITERAL_GUIDE
    )
    need, offset = ("--need", "--offset") if cli else ("need", "offset")
    return (
        "During an active Update, search earlier interactions beyond the recent observations already provided. "
        f"{query}\n\nTo continue a truncated record, pass its candidate_id as {need} and its next_offset as {offset}."
    )


@dataclass(frozen=True)
class CandidateHistory:
    recent: list[LearningCandidate]
    older: list[LearningCandidate]

    @classmethod
    def load(cls, root: Path, claim: LearningClaim) -> CandidateHistory:
        config = load_curation_history_config(root)
        if config.max_candidates == 0:
            return cls([], [])
        candidates = processed_learning_candidates(
            root, claim, max_age_days=config.max_age_days, limit=config.max_candidates,
        )
        return cls(candidates[:config.recent_candidates], candidates[config.recent_candidates:])

    def recent_rows(self, current: list[dict]) -> list[list]:
        """Keep session relationships, with full IDs only when needed to page."""
        sessions = {item["session_id"]: item["session_id"] for item in current}
        rows = []
        for item in history_rows(self.recent, max_chars=MAX_RECENT_EVIDENCE_CHARS):
            session = sessions.setdefault(item["session_id"], len(sessions) + 1)
            row = [item["submitted_at"][:10], session, item["evidence"]]
            if "next_offset" in item:
                row.extend((item["candidate_id"], item["next_offset"]))
            rows.append(row)
        return rows

    def search(self, root: Path, need: str, limit: int = 10, offset: int = 0) -> dict:
        if not isinstance(need, str) or not need.strip():
            raise ValueError("describe the earlier evidence to look for")
        if type(limit) is not int or not 1 <= limit <= 10 or type(offset) is not int or offset < 0:
            raise ValueError("history search requires a limit from 1 to 10 and a nonnegative offset")
        need = need.strip()
        if re.fullmatch("[0-9a-f]{64}", need):
            item = next((c for c in self.recent + self.older if c.candidate_id == need), None)
            if item is None:
                raise ValueError("candidate is outside this update's history")
            return {"backend": "id", "matches": history_rows([item], offset=offset)}
        if offset:
            raise ValueError("use a candidate ID to read more evidence")
        if not self.older:
            return {"backend": "empty", "matches": []}
        config = history_embedding_config(root)
        if config:
            from .embedding_retrieval import EmbeddingRetriever, EmbeddingServiceError
            from .retrieval_index import RetrievalEntry

            index = {c.candidate_id: c for c in self.older}
            entries = tuple(RetrievalEntry(key, c.evidence, key) for key, c in index.items())
            ranker = EmbeddingRetriever(
                root, root, replace(config, result_count=min(limit, config.candidate_count)),
                max_output_chars=MAX_BATCH_EVIDENCE_CHARS,
            )
            try:
                ranked = ranker.rank(need, entries, history=True)
                return {"backend": "embedding", "matches": history_rows([index[e.key] for e in ranked])}
            except EmbeddingServiceError:
                pass
        # Keep offline roots usable without starting another agent.
        terms = set(need.casefold().split())
        scores = []
        for item in self.older:
            text = item.evidence.casefold()
            hits = sum(term in text for term in terms)
            if hits:
                scores.append((hits, item))
        scores.sort(key=lambda pair: -pair[0])
        result = {
            "backend": "literal_fallback" if config else "literal",
            "matches": history_rows([item for _, item in scores[:limit]]),
        }
        if config:
            result["hint"] = "Semantic search was unavailable. This search used literal matching. " + _LITERAL_GUIDE
        return result


def history_rows(
    candidates: list[LearningCandidate], *, offset: int = 0, max_chars: int = MAX_BATCH_EVIDENCE_CHARS,
) -> list[dict]:
    """Share the context budget across records. Preserve IDs for lossless paging."""
    remaining = max_chars
    sizes = {}
    for index, item in enumerate(sorted(candidates, key=lambda c: len(c.evidence))):
        size = min(len(item.evidence), remaining // (len(candidates) - index))
        sizes[item.candidate_id] = size
        remaining -= size
    rows = []
    for item in candidates:
        end = offset + sizes[item.candidate_id]
        row = {
            "candidate_id": item.candidate_id, "session_id": item.session_id,
            "submitted_at": item.submitted_at, "evidence": item.evidence[offset:end],
        }
        if end < len(item.evidence):
            row["next_offset"] = end
        rows.append(row)
    return rows

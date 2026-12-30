from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache, lru_cache
from pathlib import Path, PurePosixPath

from .git_storage import (
    git as _git, git_blobs, git_result as _git_result, prepare_file_addition,
    require_repository_root as _require_repository_root,
)
from .graph import MEMORY_DETAIL_FILE_RE, MEMORY_SKILL_FILE_RE
from .session import MemoryWriteLock, _ensure_runtime_gitignore, _fsync_directory


LEARNING_DIRECTORY = "learning"
LEARNING_DOMAINS = ("memory", "guidance", "skills")
DOMAIN_ROLES = {"memory": "update", "guidance": "guidance-curator", "skills": "skills-curator"}
CURATION_SCOPES = ("all", *LEARNING_DOMAINS)
FIXED_CORRECTION_COLLECTION_PATHS = {
    "MEMORY_agent-corrections-design.md",
    "MEMORY_agent-corrections-writing.md",
}
_ID_RE = re.compile(r"[0-9a-f]{64}")
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class LearningCandidate:
    candidate_id: str
    session_id: str
    request_id: str | None
    submitted_at: str
    evidence: str

    @property
    def evidence_sha256(self) -> str:
        return _sha256(self.evidence)


@dataclass(frozen=True)
class LearningSubmission:
    candidate_id: str
    created: bool
    pending_domains: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class LearningClaim:
    domain: str
    holder: str
    token: str
    task_id: str
    base_commit: str
    candidate_ids: tuple[str, ...]
    candidate_hashes: tuple[str, ...]
    mode: str = "update"
    scope: str = ""


@dataclass(frozen=True)
class _Receipt:
    candidate_id: str
    session_id: str
    request_id: str | None
    evidence_sha256: str

    @classmethod
    def from_candidate(cls, candidate: LearningCandidate) -> _Receipt:
        return cls(
            candidate.candidate_id,
            candidate.session_id,
            candidate.request_id,
            candidate.evidence_sha256,
        )


@dataclass
class LearningState:
    candidates: dict[str, LearningCandidate]
    receipts: dict[str, dict[str, _Receipt]]
    withdrawn: dict[str, _Receipt]
    claims: dict[str, LearningClaim]
    batches: dict[str, tuple[str, ...]]
    candidate_files: list[Path]
    curated_files: list[Path]
    errors: list[str]

    def pending(self, domain: str | None = None) -> tuple[LearningCandidate, ...]:
        if domain is not None:
            curation_domains(domain)
        return tuple(
            item for item in sorted(self.candidates.values(), key=lambda c: (c.submitted_at, c.candidate_id))
            if item.candidate_id not in self.withdrawn
            and not _fully_processed(self, _Receipt.from_candidate(item))
            and (domain is None or not _processed_for(self, domain, item.candidate_id))
        )


def submit_learning(
    root: Path,
    session_id: str,
    evidence: str,
    *,
    request_id: str | None = None,
) -> LearningSubmission:
    """Capture shared evidence in Git without admitting it into curated state.

    A request id identifies one immutable submission within its session. Without
    one, identical evidence in the same session is the same submission. Retries
    remain idempotent after completion or withdrawal because receipts retain
    the submission identity and evidence hash.
    """
    root = Path(root).resolve()
    session_id = _identifier(session_id, "session id")
    request_id = None if request_id is None else _identifier(request_id, "request id")
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("learning evidence must be a non-empty string")
    evidence_hash = _sha256(evidence)
    candidate_id = _candidate_id(session_id, request_id, evidence_hash)
    expected = _Receipt(candidate_id, session_id, request_id, evidence_hash)
    _require_repository_root(root)
    for directory in (root / ".runtime", root / ".runtime" / "worktrees"):
        if directory.is_symlink():
            raise ValueError("learning runtime directory must not be a symbolic link")
    _ensure_runtime_gitignore(root / ".runtime")

    with MemoryWriteLock(root):
        start_head = _git(root, "rev-parse", "HEAD")
        state = read_learning_state(root)
        _require_clean_identity(root, candidate_id)
        existing = _existing_submission(state, expected)
        if existing is not None:
            return existing
        candidate = LearningCandidate(
            candidate_id, session_id, request_id,
            datetime.now(UTC).isoformat().replace("+00:00", "Z"), evidence,
        )
        commit = prepare_file_addition(
            root, start_head, _candidate_path(candidate_id),
            _render_json(_candidate_data(candidate)), "learning: capture evidence",
        )
        # A fresh identity cannot change existing receipts, batches or claims.
        # Local edits can mask an invalid committed base, so check it separately
        # only when the validated learning files differ from that base.
        changed = _git(root, "diff", "--name-only", "-z", start_head, "--", LEARNING_DIRECTORY)
        if changed or _git(root, "ls-files", "--others", "-z", "--", LEARNING_DIRECTORY):
            _validate_committed_learning(root, start_head)
            read_learning_state(root)
        _require_clean_identity(root, candidate_id)
        if _git(root, "rev-parse", "HEAD") != start_head:
            raise RuntimeError("main HEAD changed during learning capture")
        _git(root, "merge", "--ff-only", "--no-overwrite-ignore", commit)
        return LearningSubmission(candidate_id, True, LEARNING_DOMAINS, "pending")


def _validate_committed_learning(root: Path, commit: str) -> None:
    worktree = root / ".runtime" / "worktrees" / f"learning-{uuid.uuid4().hex}"
    relative = worktree.relative_to(root).as_posix()
    if _git_result(root, "check-ignore", "-q", relative).returncode != 0:
        raise RuntimeError(f"runtime worktree path is not ignored by git: {relative}")
    try:
        _git(root, "worktree", "add", "--detach", str(worktree), commit)
        read_learning_state(worktree)
    finally:
        _git_result(root, "worktree", "remove", "--force", str(worktree))


def list_learning_candidates(
    root: Path, *, domain: str | None = None
) -> tuple[LearningCandidate, ...]:
    return read_learning_state(Path(root)).pending(domain)


def processed_learning_candidates(
    root: Path, claim: LearningClaim, *, max_age_days: int, limit: int,
) -> list[LearningCandidate]:
    """Recover completed evidence from this update's ancestry, newest submission first."""
    state = read_learning_state(root)
    if claim.mode != "update" or claim != state.claims.get(claim.domain):
        raise ValueError("history requires the current update claim")
    receipts = frozenset(
        receipt for key, receipt in state.receipts["memory"].items()
        if key not in state.withdrawn and _fully_processed(state, receipt)
    )
    if not receipts or not limit:
        return []
    window = _processed_window(root, claim, receipts, max_age_days, limit)
    # A long-running task can cross the age boundary after the first read.
    since = datetime.now(UTC) - timedelta(days=max_age_days)
    return [item for item in window if datetime.fromisoformat(item.submitted_at) >= since]


@lru_cache(maxsize=1)
def _processed_window(
    root: Path, claim: LearningClaim, receipts: frozenset[_Receipt], max_age_days: int, limit: int,
) -> tuple[LearningCandidate, ...]:
    """Reuse one Git scan across curators. A withdrawal changes the eligible receipts."""
    eligible = {item.candidate_id: item for item in receipts}
    until = datetime.now(UTC)
    since = until - timedelta(days=max_age_days)
    # Each retirement deletes the source. Read its preimage, including retirements
    # on merged branches, without searching unrelated refs or keeping a second store.
    log = _git(
        root, "log", f"--since=@{int(since.timestamp())}", "--format=", "--raw", "--no-abbrev",
        "--no-renames", "--full-history", "-m", "--diff-filter=D", claim.base_commit, "--", "learning/candidates/",
    )
    blobs = {}
    for line in log.splitlines():
        match = re.fullmatch(r":100(?:644|755) 000000 ([0-9a-f]+) 0+ D\tlearning/candidates/([0-9a-f]{64})\.json", line)
        if match and match[2] in eligible:
            blobs.setdefault(match[2], match[1])
    history = []
    keys = list(blobs)
    for offset in range(0, len(keys), limit):
        chunk = keys[offset:offset + limit]
        for key, raw in zip(chunk, git_blobs(root, (blobs[k] for k in chunk)), strict=True):
            candidate = _parse_candidate(_parse_json(raw))
            if _Receipt.from_candidate(candidate) != eligible[key]:
                raise ValueError(f"historical candidate does not match its processing receipts: {key}")
            if since <= datetime.fromisoformat(candidate.submitted_at) <= until:
                history.append(candidate)
        # Processing order can differ from submission order across sessions.
        history.sort(key=lambda c: (datetime.fromisoformat(c.submitted_at), c.candidate_id), reverse=True)
        del history[limit:]
    return tuple(history)


def record_learning_processed(
    root: Path, domain: str, candidate_ids: Iterable[str]
) -> tuple[Path, ...]:
    """Record completion and retire fully processed sources in one transaction.

    The coordinator owns publication with the validated semantic result. Returned
    paths include added receipts and deleted sources; none are model-editable.
    """
    _require_domain(domain)
    root = Path(root)
    state = read_learning_state(root)
    identifiers = _candidate_ids(candidate_ids)
    if any(domain in curation_domains(active.domain) and set(identifiers).intersection(active.candidate_ids)
           for active in state.claims.values()):
        raise ValueError("release the verified domain claim before recording its completion")
    prepared: list[tuple[str, _Receipt]] = []
    for candidate_id in identifiers:
        if candidate_id in state.withdrawn:
            raise ValueError(f"learning candidate was withdrawn: {candidate_id}")
        candidate = state.candidates.get(candidate_id)
        existing = state.receipts[domain].get(candidate_id)
        if candidate is None:
            if existing is None:
                raise ValueError(f"unknown learning candidate: {candidate_id}")
            continue
        receipt = _Receipt.from_candidate(candidate)
        if existing is None:
            prepared.append((_receipt_path(domain, candidate_id), receipt))
    for relative, receipt in prepared:
        _write_json(root, relative, vars(receipt))
    return tuple(root / relative for relative, _receipt in prepared) + retire_processed_learning(root)


def validate_learning_candidate_deletion(
    root: Path, relative_path: str, original_text: str
) -> None:
    """Check a source deletion against its original blob and current receipts."""
    parts = _path_parts(relative_path)
    if parts is None or not _is_candidate_path(parts):
        raise ValueError(f"not a learning candidate path: {relative_path}")
    original = _parse_candidate(_parse_json(original_text))
    if original.candidate_id != PurePosixPath(relative_path).stem:
        raise ValueError("learning candidate filename does not match its identity")
    state = read_learning_state(Path(root))
    identity = _Receipt.from_candidate(original)
    if not _fully_processed(state, identity) and state.withdrawn.get(original.candidate_id) != identity:
        raise ValueError(f"learning candidate is neither processed by all domains nor withdrawn: {original.candidate_id}")


def retire_processed_learning(root: Path) -> tuple[Path, ...]:
    """Normalize active evidence after completion or sync; keep identity receipts."""
    root = Path(root)
    state = read_learning_state(root)
    paths: list[Path] = []
    for candidate_id, candidate in sorted(state.candidates.items()):
        if _fully_processed(state, _Receipt.from_candidate(candidate)) or candidate_id in state.withdrawn:
            paths.append(root / _candidate_path(candidate_id))
    for domain, identifiers in sorted(state.batches.items()):
        if all(_processed_for(state, domain, item) or item in state.withdrawn for item in identifiers):
            paths.append(root / _batch_path(domain))
    for path in paths:
        path.unlink()
        _fsync_directory(path.parent)
    return tuple(paths)


def withdraw_learning_candidate(root: Path, candidate_id: str) -> tuple[Path, ...]:
    """Exclude unclaimed or previously processed evidence from future curation."""
    _require_candidate_id(candidate_id)
    root = Path(root)
    state = read_learning_state(root)
    if any(candidate_id in claim.candidate_ids for claim in state.claims.values()):
        raise ValueError("learning candidate belongs to an active curator task")
    if candidate_id in state.withdrawn:
        return retire_processed_learning(root)
    candidate = state.candidates.get(candidate_id)
    if candidate is None:
        receipt = state.receipts["memory"].get(candidate_id)
        if receipt is None or not _fully_processed(state, receipt):
            raise ValueError(f"unknown learning candidate: {candidate_id}")
    else:
        receipt = _Receipt.from_candidate(candidate)
    relative = _withdrawn_path(candidate_id)
    _write_json(root, relative, vars(receipt))
    return (root / relative, *retire_processed_learning(root))


def learning_claims(root: Path) -> tuple[LearningClaim, ...]:
    return tuple(read_learning_state(Path(root)).claims.values())


def learning_batch_candidate_ids(root: Path, domain: str) -> tuple[str, ...]:
    curation_domains(domain)
    return read_learning_state(Path(root)).batches.get(domain, ())


def write_learning_batch(root: Path, domain: str, candidate_ids: Iterable[str]) -> Path:
    """Record a trigger's full admitted pool in the caller's Git transaction."""
    curation_domains(domain)
    root = Path(root)
    identifiers = _candidate_ids(candidate_ids)
    if not identifiers:
        raise ValueError("learning batch must admit candidate evidence")
    state = read_learning_state(root)
    existing = state.batches.get(domain)
    if existing is not None and existing != identifiers and any(
        not _processed_for(state, domain, item) and item not in state.withdrawn for item in existing
    ):
        raise ValueError("learning domain already has an admitted batch")
    if any(item not in state.candidates or item in state.withdrawn or _processed_for(state, domain, item)
           for item in identifiers) and existing != identifiers:
        raise ValueError("learning batch references unavailable pending evidence")
    path = _batch_path(domain)
    _write_json(root, path, {"domain": domain, "candidate_ids": identifiers})
    return root / path


def write_learning_claim(root: Path, claim: LearningClaim) -> Path:
    root = Path(root)
    claim = parse_learning_claim(vars(claim))
    state = read_learning_state(root)
    existing = state.claims.get(claim.domain)
    if existing is not None and existing != claim:
        raise ValueError("learning domain already has an active claim")
    for candidate_id, evidence_hash in zip(claim.candidate_ids, claim.candidate_hashes):
        if candidate_id not in state.candidates or candidate_id in state.withdrawn:
            raise ValueError(f"claim references unavailable candidate: {candidate_id}")
        if _processed_for(state, claim.domain, candidate_id):
            raise ValueError(f"claim references already processed candidate: {candidate_id}")
        if state.candidates[candidate_id].evidence_sha256 != evidence_hash:
            raise ValueError(f"claim evidence hash does not match candidate: {candidate_id}")
    relative = _claim_path(claim.domain)
    _write_json(root, relative, vars(claim))
    return root / relative


def remove_learning_claim(root: Path, claim: LearningClaim) -> Path:
    root = Path(root)
    state = read_learning_state(root)
    if state.claims.get(claim.domain) != claim:
        raise ValueError("learning claim is no longer current")
    path = root / _claim_path(claim.domain)
    path.unlink()
    _fsync_directory(path.parent)
    return path


def learning_validation_errors(root: Path) -> list[str]:
    return _read_state(Path(root)).errors


def learning_candidate_files(root: Path) -> tuple[Path, ...]:
    root = Path(root)
    return tuple(root / _candidate_path(candidate.candidate_id) for candidate in list_learning_candidates(root))


def learning_curated_files(root: Path) -> tuple[Path, ...]:
    """Return curated Markdown and skill assets, excluding sources and receipts."""
    return tuple(sorted(read_learning_state(Path(root)).curated_files))


def learning_readable_files(root: Path) -> tuple[Path, ...]:
    state = read_learning_state(Path(root))
    candidates = [Path(root) / _candidate_path(item.candidate_id) for item in state.pending()]
    return tuple(sorted([*candidates, *state.curated_files]))


def learning_files(root: Path) -> tuple[Path, ...]:
    """Return every validated regular learning file, including internal state."""
    root = Path(root)
    state = read_learning_state(root)
    receipts = [
        root / _receipt_path(domain, candidate_id)
        for domain in LEARNING_DOMAINS
        for candidate_id in state.receipts[domain]
    ]
    internal = [
        *(root / _withdrawn_path(candidate_id) for candidate_id in state.withdrawn),
        *(root / _claim_path(domain) for domain in state.claims),
        *(root / _batch_path(domain) for domain in state.batches),
    ]
    return tuple(sorted([*state.candidate_files, *state.curated_files, *receipts, *internal]))


def is_learning_path(relative_path: str) -> bool:
    """Recognize canonical learning files, including internal source receipts."""
    parts = _path_parts(relative_path)
    return parts is not None and (
        _is_candidate_path(parts)
        or _is_receipt_path(parts)
        or _is_withdrawn_path(parts)
        or _is_claim_path(parts)
        or _is_batch_path(parts)
        or _learning_owner(parts) is not None
    )


def is_learning_evidence_path(relative_path: str) -> bool:
    parts = _path_parts(relative_path)
    return parts is not None and (
        _is_candidate_path(parts) or _is_receipt_path(parts) or _is_withdrawn_path(parts)
    )


def is_learning_state_path(relative_path: str) -> bool:
    """Program-owned evidence, receipts, claims and admissions; never model output."""
    parts = _path_parts(relative_path)
    return is_learning_evidence_path(relative_path) or (
        parts is not None and (_is_claim_path(parts) or _is_batch_path(parts))
    )


def merge_learning_evidence(relative_path: str, *versions: str | bytes) -> str:
    """Reconcile copies of immutable evidence, never infer or rewrite its content."""
    parts = _path_parts(relative_path)
    if not versions or parts is None or not is_learning_evidence_path(relative_path):
        raise ValueError("learning evidence merge requires a canonical path and source versions")
    if _is_candidate_path(parts):
        candidates = [_parse_candidate(_parse_json(text)) for text in versions]
        identities = [_Receipt.from_candidate(candidate) for candidate in candidates]
        if any(identity != identities[0] for identity in identities):
            raise ValueError("conflicting learning evidence for the same submission identity")
        selected = min(
            candidates,
            key=lambda candidate: (
                datetime.fromisoformat(candidate.submitted_at[:-1] + "+00:00"),
                candidate.submitted_at,
            ),
        )
        data = _candidate_data(selected)
    else:
        receipts = [_parse_receipt(_parse_json(text)) for text in versions]
        if any(receipt != receipts[0] for receipt in receipts):
            raise ValueError("conflicting processed receipts for the same submission identity")
        data = vars(receipts[0])
    if data["candidate_id"] != PurePosixPath(relative_path).stem:
        raise ValueError("learning evidence filename does not match its identity")
    return _render_json(data)


def learning_evidence_sha256(root: Path) -> str:
    """Bind raw sources and program-owned receipts across a curated-content repair."""
    root = Path(root)
    entries = [
        (path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in learning_files(root)
        if is_learning_state_path(path.relative_to(root).as_posix())
    ]
    return _sha256(json.dumps(entries, ensure_ascii=False, separators=(",", ":")))


def curation_owner(relative_path: str) -> str | None:
    """The one domain that edits and budgets a document, or None for non-curated files."""
    if relative_path in FIXED_CORRECTION_COLLECTION_PATHS:
        return "guidance"
    if MEMORY_SKILL_FILE_RE.fullmatch(relative_path):
        return "skills"
    if relative_path == "MEMORY.md" or MEMORY_DETAIL_FILE_RE.fullmatch(relative_path):
        return "memory"
    return _learning_owner(_path_parts(relative_path))


def learning_write_path(domain: str, relative_path: str) -> bool:
    """Recognize curator-owned content; all candidate lifecycle files are program-owned."""
    _require_domain(domain)
    return _learning_owner(_path_parts(relative_path)) == domain


def _learning_owner(parts: tuple[str, ...] | None) -> str | None:
    if parts is None or len(parts) < 3 or parts[0] != LEARNING_DIRECTORY:
        return None
    if parts[1] == "guidance" and parts[-1].endswith(".md"):
        return "guidance"
    if parts[1] == "experiences" and parts[-1].endswith(".md"):
        return "skills"
    if parts[1] == "skills" and len(parts) >= 4 and _SLUG_RE.fullmatch(parts[2]):
        return "skills"
    return None


def _load_processed_receipts(root: Path, paths: list[Path], state: LearningState) -> None:
    # Domains often store identical receipts. Reuse parsed bytes within this scan
    # while checking each file's type and name independently.
    @cache
    def parse(raw: bytes) -> _Receipt:
        return _parse_receipt(_parse_json(raw.decode("utf-8")))

    def read_receipt(path: Path) -> _Receipt | str:
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError("must not be a symbolic link")
            if not stat.S_ISREG(mode):
                raise ValueError("must be a regular file")
            receipt = parse(path.read_bytes())
            if receipt.candidate_id != path.stem:
                raise ValueError("filename does not match receipt identity")
            return receipt
        except (OSError, UnicodeError, ValueError) as exc:
            return str(exc)

    # Overlap cold Windows file opens. Only the caller updates state, in traversal order.
    parallel = os.name == "nt" and len(paths) >= 64
    with ThreadPoolExecutor(max_workers=12) if parallel else nullcontext() as pool:
        read = pool.map if pool else map
        for path, receipt in zip(paths, read(read_receipt, paths), strict=True):
            if isinstance(receipt, str):
                state.errors.append(f"{path.relative_to(root).as_posix()}: {receipt}")
            else:
                state.receipts[path.parent.name][receipt.candidate_id] = receipt


def _read_state(root: Path) -> LearningState:
    state = LearningState({}, {domain: {} for domain in LEARNING_DOMAINS}, {}, {}, {}, [], [], [])
    learning_root = root / LEARNING_DIRECTORY
    if not learning_root.exists() and not learning_root.is_symlink():
        return state
    skill_directories: set[str] = set()
    receipt_files: list[Path] = []

    def visit(path: Path) -> None:
        relative = path.relative_to(root).as_posix()
        parts = _path_parts(relative)
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError("must not be a symbolic link")
            if stat.S_ISDIR(mode):
                if parts is None or not _valid_directory(parts):
                    raise ValueError("not a learning directory")
                if len(parts) == 3 and parts[1] == "skills":
                    skill_directories.add(parts[2])
                for child in sorted(path.iterdir(), key=lambda item: item.name):
                    if _is_receipt_path((*parts, child.name)):
                        receipt_files.append(child)
                    else:
                        visit(child)
                return
            if not stat.S_ISREG(mode):
                raise ValueError("must be a regular file")
            if parts is None:
                raise ValueError("invalid learning path")
            if _is_candidate_path(parts):
                candidate = _parse_candidate(_parse_json(path.read_text(encoding="utf-8")))
                if candidate.candidate_id != path.stem:
                    raise ValueError("filename does not match candidate identity")
                state.candidates[candidate.candidate_id] = candidate
                state.candidate_files.append(path)
            elif _is_withdrawn_path(parts):
                receipt = _parse_receipt(_parse_json(path.read_text(encoding="utf-8")))
                if receipt.candidate_id != path.stem:
                    raise ValueError("filename does not match withdrawal identity")
                state.withdrawn[receipt.candidate_id] = receipt
            elif _is_claim_path(parts):
                claim = parse_learning_claim(_parse_json(path.read_text(encoding="utf-8")))
                if claim.domain != path.stem:
                    raise ValueError("filename does not match claim domain")
                state.claims[claim.domain] = claim
            elif _is_batch_path(parts):
                data = _parse_json(path.read_text(encoding="utf-8"))
                _require_fields(data, {"domain", "candidate_ids"}, "learning batch")
                curation_domains(data["domain"])
                if data["domain"] != path.stem:
                    raise ValueError("filename does not match batch domain")
                raw_ids = data["candidate_ids"]
                if not isinstance(raw_ids, list):
                    raise ValueError("learning batch candidate ids must be a list")
                identifiers = _candidate_ids(raw_ids)
                if not identifiers or len(identifiers) != len(raw_ids):
                    raise ValueError("learning batch candidate ids must be non-empty and unique")
                state.batches[data["domain"]] = identifiers
            elif _learning_owner(parts) is not None:
                if path.suffix.lower() == ".md":
                    path.read_text(encoding="utf-8")
                state.curated_files.append(path)
            else:
                raise ValueError("not a learning content path")
        except (OSError, UnicodeError, ValueError) as exc:
            state.errors.append(f"{relative}: {exc}")

    visit(learning_root)
    _load_processed_receipts(root, receipt_files, state)
    for slug in sorted(skill_directories):
        path = root / LEARNING_DIRECTORY / "skills" / slug / "SKILL.md"
        if path not in state.curated_files:
            state.errors.append(f"learning/skills/{slug}: missing regular SKILL.md")
    all_receipt_ids = set(state.withdrawn).union(*(receipts.keys() for receipts in state.receipts.values()))
    for candidate_id in sorted(all_receipt_ids):
        receipts = [
            state.receipts[domain][candidate_id]
            for domain in LEARNING_DOMAINS
            if candidate_id in state.receipts[domain]
        ]
        withdrawal = state.withdrawn.get(candidate_id)
        identities = receipts + ([] if withdrawal is None else [withdrawal])
        candidate = state.candidates.get(candidate_id)
        expected = _Receipt.from_candidate(candidate) if candidate is not None else identities[0]
        if any(receipt != expected for receipt in identities):
            state.errors.append(f"learning/processed: receipts do not match candidate {candidate_id}")
        if candidate is None and withdrawal is None and len(receipts) != len(LEARNING_DOMAINS):
            state.errors.append(f"learning/candidates/{candidate_id}.json: missing unprocessed evidence")
    known_ids = set(state.candidates) | all_receipt_ids
    for domain, identifiers in state.batches.items():
        for candidate_id in identifiers:
            if candidate_id not in known_ids:
                state.errors.append(f"learning/batches/{domain}.json: unknown candidate {candidate_id}")
    for domain, claim in state.claims.items():
        if claim.mode == "update" and domain in state.batches and not set(claim.candidate_ids).issubset(state.batches[domain]):
            state.errors.append(f"learning/claims/{domain}.json: evidence is outside admitted batch")
        for candidate_id, evidence_hash in zip(claim.candidate_ids, claim.candidate_hashes):
            if candidate_id not in state.candidates or candidate_id in state.withdrawn:
                state.errors.append(f"learning/claims/{domain}.json: unavailable candidate {candidate_id}")
            elif _processed_for(state, domain, candidate_id):
                state.errors.append(f"learning/claims/{domain}.json: candidate already processed {candidate_id}")
            elif state.candidates[candidate_id].evidence_sha256 != evidence_hash:
                state.errors.append(f"learning/claims/{domain}.json: candidate evidence changed {candidate_id}")
    return state


def parse_learning_claim(data: object) -> LearningClaim:
    _require_fields(data, set(LearningClaim.__dataclass_fields__), "learning claim")
    assert isinstance(data, dict)
    domain = data["domain"]
    curation_domains(domain)
    for name in ("holder", "token"):
        if not isinstance(data[name], str) or re.fullmatch(r"[0-9a-f]{32}", data[name]) is None:
            raise ValueError(f"invalid learning claim {name}")
    task_id = data["task_id"]
    if not isinstance(task_id, str) or re.fullmatch(rf"{domain}-[0-9a-f]{{32}}", task_id) is None:
        raise ValueError("invalid learning claim task id")
    base = data["base_commit"]
    if not isinstance(base, str) or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base) is None:
        raise ValueError("invalid learning claim base commit")
    mode = data["mode"]
    if not isinstance(mode, str) or mode not in {"update", "maintain"} or not isinstance(data["scope"], str):
        raise ValueError("invalid learning claim task scope")
    ids = data["candidate_ids"]
    if not isinstance(ids, (list, tuple)):
        raise ValueError("learning claim candidate ids must be a list")
    ids = _candidate_ids(ids)
    if len(ids) != len(data["candidate_ids"]):
        raise ValueError("learning claim candidate ids must be unique")
    if (mode == "update") != bool(ids):
        raise ValueError("only candidate updates claim a non-empty evidence batch")
    hashes = data["candidate_hashes"]
    if not isinstance(hashes, (tuple, list)) or len(hashes) != len(ids):
        raise ValueError("learning claim evidence hashes must match its candidates")
    if any(not isinstance(value, str) or _ID_RE.fullmatch(value) is None for value in hashes):
        raise ValueError("invalid learning claim evidence hash")
    return LearningClaim(domain, data["holder"], data["token"], task_id, base, ids, tuple(hashes), mode, data["scope"])


def read_learning_state(root: Path) -> LearningState:
    state = _read_state(root)
    if state.errors:
        raise ValueError("invalid learning store:\n- " + "\n- ".join(state.errors))
    return state


def _parse_candidate(data: object) -> LearningCandidate:
    fields = {"candidate_id", "session_id", "request_id", "submitted_at", "evidence", "evidence_sha256"}
    _require_fields(data, fields, "learning candidate")
    assert isinstance(data, dict)
    identity = _parse_receipt({name: data[name] for name in _Receipt.__dataclass_fields__})
    evidence = data["evidence"]
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("evidence must be a non-empty string")
    if _sha256(evidence) != identity.evidence_sha256:
        raise ValueError("evidence hash does not match candidate content")
    submitted_at = data["submitted_at"]
    if not isinstance(submitted_at, str) or not submitted_at.endswith("Z"):
        raise ValueError("submitted_at must be a UTC timestamp")
    try:
        parsed_time = datetime.fromisoformat(submitted_at[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError("submitted_at must be a UTC timestamp") from exc
    if parsed_time.utcoffset() != UTC.utcoffset(parsed_time):
        raise ValueError("submitted_at must be a UTC timestamp")
    return LearningCandidate(
        identity.candidate_id,
        identity.session_id,
        identity.request_id,
        submitted_at,
        evidence,
    )


def _parse_receipt(data: object) -> _Receipt:
    _require_fields(data, set(_Receipt.__dataclass_fields__), "learning receipt")
    assert isinstance(data, dict)
    candidate_id = data["candidate_id"]
    _require_candidate_id(candidate_id)
    session_id = _identifier(data["session_id"], "session id")
    if session_id != data["session_id"]:
        raise ValueError("session id must not have surrounding whitespace")
    request_id = data["request_id"]
    if request_id is not None and _identifier(request_id, "request id") != request_id:
        raise ValueError("request id must not have surrounding whitespace")
    evidence_hash = data["evidence_sha256"]
    if not isinstance(evidence_hash, str) or _ID_RE.fullmatch(evidence_hash) is None:
        raise ValueError("evidence_sha256 must be a SHA-256 hash")
    if candidate_id != _candidate_id(session_id, request_id, evidence_hash):
        raise ValueError("candidate id does not match its submission identity")
    return _Receipt(candidate_id, session_id, request_id, evidence_hash)


def _candidate_data(candidate: LearningCandidate) -> dict[str, object]:
    return {**vars(candidate), "evidence_sha256": candidate.evidence_sha256}


def _candidate_id(session_id: str, request_id: str | None, evidence_hash: str) -> str:
    identity = (
        [session_id, "request", request_id]
        if request_id is not None
        else [session_id, "evidence", evidence_hash]
    )
    return _sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\x00\r\n"):
        raise ValueError(f"{label} must be a non-empty single line")
    return value.strip()


def _require_domain(domain: str) -> None:
    if domain not in LEARNING_DOMAINS:
        raise ValueError(f"unknown learning domain: {domain}")


def curation_domains(scope: str) -> tuple[str, ...]:
    """Domains owned by a parent task; `all` is a scope, not a fourth domain."""
    if scope not in CURATION_SCOPES:
        raise ValueError(f"unknown curation domain scope: {scope}")
    return LEARNING_DOMAINS if scope == "all" else (scope,)


def _processed_for(state: LearningState, domain: str, candidate_id: str) -> bool:
    return all(candidate_id in state.receipts[item] for item in curation_domains(domain))


def _require_candidate_id(candidate_id: str) -> None:
    if not isinstance(candidate_id, str) or _ID_RE.fullmatch(candidate_id) is None:
        raise ValueError("learning candidate id must be a SHA-256 hash")


def _candidate_ids(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError("candidate_ids must be a collection of candidate ids")
    result = tuple(values)
    for value in result:
        _require_candidate_id(value)
    return tuple(dict.fromkeys(result))


def _candidate_path(candidate_id: str) -> str:
    return f"learning/candidates/{candidate_id}.json"


def _receipt_path(domain: str, candidate_id: str) -> str:
    return f"learning/processed/{domain}/{candidate_id}.json"


def _withdrawn_path(candidate_id: str) -> str:
    return f"learning/withdrawn/{candidate_id}.json"


def _claim_path(domain: str) -> str:
    return f"learning/claims/{domain}.json"


def _batch_path(domain: str) -> str:
    return f"learning/batches/{domain}.json"


def _fully_processed(state: LearningState, receipt: _Receipt) -> bool:
    return all(state.receipts[domain].get(receipt.candidate_id) == receipt for domain in LEARNING_DOMAINS)


def _existing_submission(state: LearningState, expected: _Receipt) -> LearningSubmission | None:
    candidate_id = expected.candidate_id
    candidate = state.candidates.get(candidate_id)
    actual = (
        _Receipt.from_candidate(candidate)
        if candidate is not None
        else state.withdrawn.get(candidate_id) or next(
            (
                state.receipts[domain][candidate_id]
                for domain in LEARNING_DOMAINS
                if candidate_id in state.receipts[domain]
            ),
            None,
        )
    )
    if actual is None:
        return None
    if actual != expected:
        raise ValueError("learning request id was already submitted with different evidence")
    pending = () if candidate_id in state.withdrawn else tuple(
        domain for domain in LEARNING_DOMAINS if candidate_id not in state.receipts[domain]
    )
    status = "withdrawn" if candidate_id in state.withdrawn else ("pending" if pending else "completed")
    return LearningSubmission(candidate_id, False, pending, status)


def _require_clean_identity(root: Path, candidate_id: str) -> None:
    paths = [
        _candidate_path(candidate_id),
        _withdrawn_path(candidate_id),
        *(_receipt_path(domain, candidate_id) for domain in LEARNING_DOMAINS),
    ]
    changed = _git(root, "status", "--porcelain", "-z", "--untracked-files=no", "--", *paths)
    untracked = _git(root, "ls-files", "--others", "-z", "--", *paths)
    if changed or untracked:
        raise RuntimeError(f"learning submission has uncommitted changes: {candidate_id}")


def _path_parts(relative: str) -> tuple[str, ...] | None:
    if not isinstance(relative, str) or any(char in relative for char in "\\:\x00\r\n"):
        return None
    parts = tuple(relative.split("/"))
    if not parts or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
        return None
    if PurePosixPath(relative).is_absolute():
        return None
    return parts


def _is_candidate_path(parts: tuple[str, ...]) -> bool:
    return (
        len(parts) == 3
        and parts[:2] == ("learning", "candidates")
        and parts[2].endswith(".json")
        and _ID_RE.fullmatch(parts[2][:-5]) is not None
    )


def _is_receipt_path(parts: tuple[str, ...]) -> bool:
    return (
        len(parts) == 4
        and parts[:2] == ("learning", "processed")
        and parts[2] in LEARNING_DOMAINS
        and parts[3].endswith(".json")
        and _ID_RE.fullmatch(parts[3][:-5]) is not None
    )


def _is_withdrawn_path(parts: tuple[str, ...]) -> bool:
    return (
        len(parts) == 3 and parts[:2] == ("learning", "withdrawn")
        and parts[2].endswith(".json") and _ID_RE.fullmatch(parts[2][:-5]) is not None
    )


def _is_claim_path(parts: tuple[str, ...]) -> bool:
    return (
        len(parts) == 3 and parts[:2] == ("learning", "claims")
        and parts[2].endswith(".json") and parts[2][:-5] in CURATION_SCOPES
    )


def _is_batch_path(parts: tuple[str, ...]) -> bool:
    return (
        len(parts) == 3 and parts[:2] == ("learning", "batches")
        and parts[2].endswith(".json") and parts[2][:-5] in CURATION_SCOPES
    )


def _valid_directory(parts: tuple[str, ...]) -> bool:
    if parts == ("learning",):
        return True
    if len(parts) < 2 or parts[0] != "learning":
        return False
    kind = parts[1]
    if kind in {"candidates", "withdrawn", "claims", "batches"}:
        return len(parts) == 2
    if kind == "processed":
        return len(parts) == 2 or (len(parts) == 3 and parts[2] in LEARNING_DOMAINS)
    if kind in {"guidance", "experiences"}:
        return True
    if kind == "skills":
        return len(parts) == 2 or _SLUG_RE.fullmatch(parts[2]) is not None
    return False


def _require_fields(data: object, fields: set[str], label: str) -> None:
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError(f"{label} has invalid fields")


def _parse_json(text: str | bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"duplicate JSON field: {key}")
            result[key] = value
        return result

    def constant(value: str) -> None:
        raise ValueError(f"invalid JSON number: {value}")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def _render_json(data: dict[str, object]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def _write_json(root: Path, relative: str, data: dict[str, object]) -> None:
    path = root / relative
    parent = root
    for segment in PurePosixPath(relative).parts[:-1]:
        parent /= segment
        parent.mkdir(exist_ok=True)
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError(f"learning directory must be a regular directory: {parent}")
        _fsync_directory(parent.parent)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"learning content must be a regular file: {path}")
    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(_render_json(data).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)

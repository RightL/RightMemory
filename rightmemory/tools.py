from __future__ import annotations

import re
import subprocess
from hashlib import sha256
from pathlib import Path

from .config import CURATION_PARENT_ROLE
from .corrections import (
    CORRECTION_COLLECTION_MAX_ENTRIES,
    validate_agent_correction_markdown,
    validate_corrections_markdown,
)
from .graph import (
    MEMORY_DETAIL_FILE_RE,
    MEMORY_SKILL_FILE_RE,
    PURSUIT_DETAIL_FILE_RE,
    build_graph_manifest,
    resolve_backing_reference,
    validate_item_id,
    without_examples,
)
from .learning import (
    DOMAIN_ROLES,
    FIXED_CORRECTION_COLLECTION_PATHS,
    curation_domains,
    curation_owner,
    is_learning_path,
    is_learning_state_path,
    learning_validation_errors,
)
from .learning_retrieval import learning_search_excerpt, read_learning_page, search_learning_sources
from .share_models import ShareFilePart, ShareQuestionPart, ShareRelationship, load_shares, save_shares, validate_share_id
from .share_results import normalize_share_capability
from .shared_view_files import (
    render_file_view,
    validate_file_view_recipe_source,
    write_extractive_file_view_recipe,
    write_generative_file_view,
)
from .shared_view_models import load_connections, validate_heading_id
from .shared_view_package import FileViewPackageError, validate_file_view_package
from .shared_view_questions import validate_question_view_source, write_question_view


FULL_READ_LINE_LIMIT = 200
READ_TOOL_LINE_LIMIT = 2000
READ_CHAR_LIMIT = 50_000
COMMIT_MESSAGE_LINE_LIMIT = 120

INSIGHT_LOG_FILE_RE = re.compile(r"^insight_logs/[A-Za-z0-9_.-]+\.md$")
SHARED_VIEW_REGISTRY_PATH = "shared_views.toml"
SHARE_REGISTRY_PATH = "shares.toml"
SHARED_VIEW_DEFINITION_FILE_RE = re.compile(
    r"^shared_views/[A-Za-z0-9_.-]+/(?:view\.md|retriever\.md|recipe\.toml|question\.toml|\.gitignore)$"
)
RUNTIME_SHARED_VIEW_PATH_PREFIX = ".runtime/shared_views/"
RUNTIME_SHARED_VIEW_IMPORTS_PATH_PREFIX = ".runtime/shared_views/imports/"
GIT_REVISION_RE = re.compile(r"^[A-Za-z0-9_.^~/-]+$")
PRUNE_SUBJECT_PREFIX = "prune:"
UPDATE_WRITE_ROLES = {"update"}
PURSUIT_MAP_WRITE_ROLES = {"pursuit-map"}
CURATOR_DOMAINS = {"guidance-curator": "guidance", "skills-curator": "skills"}
CURATOR_READ_ROLES = {*DOMAIN_ROLES.values(), CURATION_PARENT_ROLE}
CORRECTIONS_READ_ROLES = {"sync-reconciler", *CURATOR_READ_ROLES}
LEARNING_READ_ROLES = {"retrieve", *CORRECTIONS_READ_ROLES}
INSIGHT_ROLES = {"insight"}
SYNC_RECONCILER_ROLES = {"sync-reconciler"}
SHARED_VIEW_BUILDER_ROLES = {"shared-view-builder"}
INSIGHT_READ_PATHS = ("MEMORY.md", "MEMORY_*.md", "insight_logs/*.md")
CURATION_READ_PATHS = (
    "MEMORY.md", "MEMORY_*.md", "PURSUITS.md", "PURSUIT_*.md", "corrections.md",
    "learning/guidance/*.md", "learning/experiences/*.md", "learning/skills/*/*",
)
CORRECTIONS_PATH = "corrections.md"
_INTERNAL_PATHS = (".git", ".runtime", "rightmemory.toml")
CORRECTIONS_CAPACITY_ERROR_RE = re.compile(
    rf"^corrections\.md contains \d+ entries; at most "
    rf"{CORRECTION_COLLECTION_MAX_ENTRIES} are allowed$"
)


def _file_page(text: str, offset: int, limit: int, column: int) -> tuple[list[str], tuple[int, int] | None]:
    """Return one page of source text and the exact position of the next character."""
    lines = text.splitlines() or [""]
    if offset > len(lines) or column > len(lines[offset - 1]) + 1:
        raise ValueError(f"position outside file ({len(lines)} lines)")
    page = []
    remaining = READ_CHAR_LIMIT
    for number in range(offset, min(offset + limit, offset + READ_TOOL_LINE_LIMIT, len(lines) + 1)):
        start = column - 1 if number == offset else 0
        line = lines[number - 1]
        part = line[start:start + remaining]
        page.append(part)
        if start + len(part) < len(line):
            return page, (number, start + len(part) + 1)
        remaining -= len(part) + 1
        if remaining <= 0:
            break
    following = offset + len(page)
    return page, (following, 1) if following <= len(lines) else None


class MemoryTools:
    def __init__(self, memory_root: Path, role: str | None = None, *, curation_scope: str = "all"):
        self.memory_root = memory_root.resolve()
        self.role = role
        self.curation_domains = curation_domains(curation_scope)
        self._read_signatures: dict[Path, tuple[bytes, bool]] = {}

    def read_file(self, path: str, offset: int = 1, limit: int = READ_TOOL_LINE_LIMIT, column: int = 1) -> str:
        """Read numbered lines. Use the returned offset and column to continue a long page (both start at 1)."""
        resolved = self._allowed_read_path(path)
        if min(offset, limit, column) < 1:
            raise ValueError("offset, limit and column start at 1")
        if not resolved.is_file():
            raise FileNotFoundError(f"file not found: {path}")
        if resolved.stat().st_size > 64 * 1024 * 1024:
            raise ValueError(f"{path} exceeds the 64 MiB file limit")
        data = resolved.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None or "\x00" in text:
            return f"{path} is a binary or non-UTF-8 file ({len(data):,} bytes)"
        page, next_position = _file_page(text, offset, limit, column)
        self.record_version(resolved, data)
        output = "\n".join(f"{number}: {line}" for number, line in enumerate(page, offset))
        if next_position:
            line, column = next_position
            output += f"\n[continue with offset={line}, column={column}]"
        return output

    def read_skill(self, skill_id: str) -> str:
        """Read a complete MEMORY_SKILL body by S# id."""
        clean_id = self._validate_memory_reference_id(skill_id)
        reference = resolve_backing_reference(self.memory_root, clean_id, "S#")
        if reference is None or not self._is_safe_read_file(reference.path):
            return self._missing_skill_message(clean_id)
        return self._read_text(reference.path)

    def read_learning(self, source_id: str, offset: int = 0, limit: int = 12_000) -> str:
        """Read learning content with source line numbers and bounded character pagination."""
        if self.role is not None and self.role not in LEARNING_READ_ROLES:
            raise ValueError("learning retrieval is unavailable to this role")
        page = read_learning_page(self.memory_root, source_id, offset=offset, limit=limit)
        lines = [f"Source: {page.source.source_id}", f"Kind: {page.source.kind}",
                 f"Characters: {page.offset}-{page.offset + len(page.text)} of {page.total_chars}", ""]
        lines.extend(f"{number}: {line}" for number, line in enumerate(page.text.splitlines(), page.start_line))
        if page.next_offset is not None:
            lines.append(f"[continues; next offset: {page.next_offset}; boundary lines may be partial]")
        return "\n".join(lines)

    def search_learning(self, query: str, offset: int = 0, limit: int = 20) -> str:
        """Find learning sources by literal terms; an empty query browses all pages."""
        if self.role is not None and self.role not in LEARNING_READ_ROLES:
            raise ValueError("learning retrieval is unavailable to this role")
        page = search_learning_sources(self.memory_root, query, offset=offset, limit=limit)
        lines = [f"Matched sources: {page.total}"]
        for source in page.sources:
            relative = source.path.relative_to(self.memory_root).as_posix()
            lines.append(f"- `{source.source_id}` ({source.kind}; {relative}): {learning_search_excerpt(source, query)}")
        if page.next_offset is not None:
            lines.append(f"Next offset: {page.next_offset}")
        return "\n".join(lines)

    def read_mf(self, mf_id: str, resource_id: str | None = None) -> str:
        """Read a validated MF document or one referenced F#, M#, or S# resource."""
        clean_id = self._validate_memory_reference_id(mf_id)
        package_root = (
            self.memory_root
            / RUNTIME_SHARED_VIEW_IMPORTS_PATH_PREFIX
            / clean_id
        )
        connection = load_connections(self.memory_root).get(clean_id)
        expected_view_id = (
            connection.target.view_id
            if connection is not None and connection.target.view_id
            else clean_id
        )
        try:
            validated = validate_file_view_package(
                package_root,
                expected_view_id=expected_view_id,
                namespace_id=clean_id,
            )
        except (FileNotFoundError, OSError, FileViewPackageError):
            return self._missing_mf_message(clean_id)
        if resource_id is None:
            result = self._read_numbered_source(
                package_root / "dist" / "MEMORY.md",
                f"MF#{clean_id}",
            )
            resources = sorted(
                f"{reference.kind}{reference.id}"
                for reference in validated.manifest.backing.values()
            )
            available = "\n".join(f"- {value}" for value in resources) if resources else "- none"
            return f"{result}\n\nAvailable MF resources:\n{available}"

        match = re.fullmatch(r"(F#|M#|S#)([A-Za-z0-9_.-]+)", str(resource_id))
        if match is None:
            raise ValueError("resource_id must be an F#, M#, or S# id")
        marker, inner_id = match.groups()
        validate_item_id(inner_id)
        reference = validated.manifest.backing.get(inner_id)
        if (
            reference is None
            or reference.kind != marker
            or not self._is_safe_read_file(reference.path)
        ):
            raise ValueError(f"unknown or mismatched MF resource: {resource_id}")
        label = f"MF#{clean_id}/{marker}{inner_id}"
        if marker == "S#":
            return self._read_text(reference.path)
        return self._read_numbered_source(reference.path, label)

    def read_detail(self, detail_id: str) -> str:
        """Read the root-relative graph detail file for an F# heading id."""
        clean_id = self._validate_memory_reference_id(detail_id)
        reference = resolve_backing_reference(self.memory_root, clean_id, "F#")
        if reference is None or not self._is_safe_read_file(reference.path):
            return self._missing_typed_backing_message("F# detail", clean_id, "F#")
        relative = reference.path.relative_to(self.memory_root).as_posix()
        text = self._read_text(reference.path).rstrip()
        return f"===== {relative} =====\n{text}"

    def read_markdown(self, markdown_id: str) -> str:
        """Read complete line-numbered free-form Markdown for an M# heading id."""
        clean_id = self._validate_memory_reference_id(markdown_id)
        reference = resolve_backing_reference(self.memory_root, clean_id, "M#")
        if reference is None or not self._is_safe_read_file(reference.path):
            return self._missing_typed_backing_message("M# Markdown", clean_id, "M#")
        return self._read_numbered_source(reference.path, f"M#{clean_id}")

    def create_file(self, path: str, content: str = "") -> str:
        """Create a new file under the RightMemory root."""
        relative_path = self._allowed_write_path(path)
        resolved = self.memory_root / relative_path
        if resolved.exists():
            raise ValueError(f"file already exists: {relative_path}")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        with resolved.open("xb") as handle:
            handle.write(data)
        self.record_version(resolved, data)
        return f"created {relative_path}"

    def delete_file(self, path: str) -> str:
        """Delete a file under the RightMemory root."""
        relative_path = self._allowed_write_path(path)
        resolved = self.memory_root / relative_path
        if not resolved.is_file():
            raise FileNotFoundError(f"file not found: {relative_path}")
        resolved.unlink()
        self._read_signatures.pop(resolved, None)
        return f"deleted {relative_path}"

    def rename_file(self, old_path: str, new_path: str) -> str:
        """Rename a file under the RightMemory root without overwriting an existing file."""
        source_relative = self._allowed_write_path(old_path)
        destination_relative = self._allowed_write_path(new_path)
        source = self.memory_root / source_relative
        destination = self.memory_root / destination_relative
        if not source.is_file():
            raise FileNotFoundError(f"file not found: {source_relative}")
        if destination.exists():
            raise ValueError(f"destination already exists: {destination_relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.rename(destination)
        signature = self._read_signatures.pop(source, None)
        if signature is not None:
            self._read_signatures[destination] = signature
        return f"renamed {source_relative} to {destination_relative}"

    def create_extractive_file_view(
        self,
        view_id: str,
        title: str,
        intent: str,
        include_headings: list[str] | None = None,
        include_nodes: list[str] | None = None,
        include_files: list[str] | None = None,
        exclude_ids: list[str] | None = None,
        publish_hub_url: str | None = None,
        publish_credential_id: str | None = None,
    ) -> str:
        """Create and render a canonical extractive MF# file view, or return actionable validation failures."""
        self._require_shared_view_builder_tool()
        include_headings = include_headings or []
        include_nodes = include_nodes or []
        include_files = include_files or []
        exclude_ids = exclude_ids or []
        errors = self._shared_view_selection_errors(
            include_headings=include_headings,
            include_nodes=include_nodes,
            include_files=include_files,
            exclude_ids=exclude_ids,
        )
        if not (include_headings or include_nodes or include_files):
            errors.append("select at least one include_headings, include_nodes, or include_files entry")
        if errors:
            return "failed: " + "; ".join(errors)
        try:
            write_extractive_file_view_recipe(
                self.memory_root,
                view_id=view_id,
                title=title,
                intent=intent,
                include_headings=include_headings,
                include_nodes=include_nodes,
                include_files=include_files,
                exclude_ids=exclude_ids,
                approved=False,
                publish_hub_url=publish_hub_url,
                publish_credential_id=publish_credential_id,
            )
            recipe = validate_file_view_recipe_source(
                self.memory_root,
                view_id,
                require_selection=True,
                require_publish=bool(publish_hub_url or publish_credential_id),
            )
            render_file_view(self.memory_root, recipe.view_id)
            rendered = self.memory_root / "shared_views" / recipe.view_id / "dist" / "MEMORY.md"
            if not self._file_view_rendered_context(rendered):
                return "failed: selected ids rendered an empty Memory document; choose ids that match memory content"
        except (OSError, ValueError) as exc:
            return f"failed: {exc}"
        return (
            f"success: wrote extractive file view {recipe.view_id} with "
            f"{len(recipe.include_headings)} heading(s), {len(recipe.include_nodes)} node(s), "
            f"{len(recipe.include_files)} file(s), and {len(recipe.exclude_ids)} excluded id(s)"
        )

    def create_generative_file_view(
        self,
        view_id: str,
        title: str,
        intent: str,
        memory_document: str,
        publish_hub_url: str | None = None,
        publish_credential_id: str | None = None,
    ) -> str:
        """Create a generative MF# view from a complete schema-valid Memory document."""
        self._require_shared_view_builder_tool()
        if not str(memory_document).strip():
            return "failed: memory_document must not be empty"
        try:
            write_generative_file_view(
                self.memory_root,
                view_id=view_id,
                title=title,
                intent=intent,
                memory_document=memory_document,
                approved=False,
                publish_hub_url=publish_hub_url,
                publish_credential_id=publish_credential_id,
            )
            recipe = validate_file_view_recipe_source(
                self.memory_root,
                view_id,
                require_selection=False,
                require_publish=bool(publish_hub_url or publish_credential_id),
            )
            rendered = self.memory_root / "shared_views" / recipe.view_id / "dist" / "MEMORY.md"
            if not self._file_view_rendered_context(rendered):
                return "failed: memory_document rendered an empty Memory document"
        except (OSError, ValueError) as exc:
            return f"failed: {exc}"
        return f"success: wrote generative file view {recipe.view_id}"

    def create_question_view(
        self,
        view_id: str,
        title: str,
        intent: str,
        retriever_instructions: str,
        start_timeout_seconds: int = 10,
        answer_timeout_seconds: int = 180,
    ) -> str:
        """Create canonical MQ# question-view source files, or return actionable validation failures."""
        self._require_shared_view_builder_tool()
        try:
            write_question_view(
                self.memory_root,
                view_id=view_id,
                title=title,
                intent=intent,
                retriever_instructions=retriever_instructions,
                approved=False,
                start_timeout_seconds=start_timeout_seconds,
                answer_timeout_seconds=answer_timeout_seconds,
            )
            config = validate_question_view_source(self.memory_root, view_id)
        except (OSError, ValueError) as exc:
            return f"failed: {exc}"
        return (
            f"success: wrote canonical question view {config.view_id} with "
            f"start timeout {config.start_timeout_seconds}s and answer timeout {config.answer_timeout_seconds}s"
        )

    def create_or_update_share_relationship(
        self,
        share_id: str,
        title: str,
        provider_id: str,
        hub_url: str | None = None,
        credential_id: str | None = None,
        capability: str = "auto",
        file_view_id: str | None = None,
        file_intent: str | None = None,
        question_view_id: str | None = None,
        question_intent: str | None = None,
        question_base_url: str | None = None,
        git_url: str | None = None,
        git_branch: str | None = None,
    ) -> str:
        """Create canonical provider share registry data, or return actionable validation failures."""
        self._require_shared_view_builder_tool()
        try:
            clean_share_id = validate_share_id(share_id)
            clean_git_url = str(git_url).strip() if git_url else None
            clean_capability = "file_context" if clean_git_url else normalize_share_capability(capability)
            if clean_capability == "auto":
                clean_capability = _capability_from_selected_views(file_view_id, question_view_id)
            if clean_git_url and clean_capability != "file_context":
                return "failed: Git transport supports file_context capability only"
            if clean_git_url and (question_view_id or question_intent or question_base_url):
                return "failed: Git transport supports file_context capability only"
            parts: list[str] = []
            file_part = None
            question_part = None
            if clean_capability in {"file_context", "both"}:
                if not file_view_id or not file_intent:
                    return "failed: file_context capability requires file_view_id and file_intent"
                try:
                    validate_file_view_recipe_source(self.memory_root, file_view_id, require_selection=False)
                except (OSError, ValueError) as exc:
                    return f"failed: file view source is invalid: {exc}"
                parts.append("file")
                file_part = ShareFilePart(
                    view_id=validate_heading_id(file_view_id),
                    intent=str(file_intent).strip(),
                    approved=False,
                )
            if clean_capability in {"live_questions", "both"}:
                if not question_view_id or not question_intent or not question_base_url:
                    return "failed: live_questions capability requires question_view_id, question_intent, and question_base_url"
                try:
                    validate_question_view_source(self.memory_root, question_view_id)
                except (OSError, ValueError) as exc:
                    return f"failed: question view source is invalid: {exc}"
                parts.append("question")
                question_part = ShareQuestionPart(
                    view_id=validate_heading_id(question_view_id),
                    intent=str(question_intent).strip(),
                    question_base_url=str(question_base_url).strip(),
                    approved=False,
                )
            if not parts:
                return "failed: share capability selected no shareable capability"
            shares = load_shares(self.memory_root)
            if clean_git_url:
                clean_hub_url = None
                clean_credential_id = None
            else:
                if not hub_url or not str(hub_url).strip():
                    return "failed: HTTP share relationship requires hub_url"
                if not credential_id or not str(credential_id).strip():
                    return "failed: HTTP share relationship requires credential_id"
                clean_hub_url = str(hub_url).strip().rstrip("/")
                clean_credential_id = validate_heading_id(credential_id)
            shares[clean_share_id] = ShareRelationship(
                share_id=clean_share_id,
                role="provider",
                title=str(title).strip(),
                provider_id=validate_heading_id(provider_id),
                hub_url=clean_hub_url,
                credential_id=clean_credential_id,
                transport="git" if clean_git_url else "http",
                git_url=clean_git_url,
                git_branch=str(git_branch).strip() if git_branch and str(git_branch).strip() else None,
                state="draft",
                parts=tuple(parts),
                file=file_part,
                question=question_part,
            )
            save_shares(self.memory_root, shares)
        except (OSError, ValueError) as exc:
            return f"failed: {exc}"
        return f"success: wrote share relationship {clean_share_id} with capability {clean_capability}"

    def git_status(self) -> str:
        """Return short git status for the RightMemory root."""
        if self.read_patterns():
            return self._run_git(["git", "status", "--short", "--", *self.read_patterns()])
        return self._run_git(
            ["git", "status", "--short"]
        )

    def git_diff(self, paths: list[str] | None = None) -> str:
        """Return git diff for selected paths, or the whole RightMemory root."""
        command = ["git", "diff"]
        if paths:
            command.append("--")
            for path in paths:
                resolved = self._allowed_read_path(path)
                command.append(resolved.relative_to(self.memory_root).as_posix())
        elif self.read_patterns():
            command.extend(["--", *self.read_patterns()])
        return self._run_git(command)

    def git_log(self, grep: str = r"^prune:", max_count: int = 20) -> str:
        """Return recent git commits matching a message pattern."""
        grep = grep.strip()
        if not grep:
            raise ValueError("grep must not be empty")
        if "\x00" in grep or "\n" in grep:
            raise ValueError("grep must not contain NUL bytes or newlines")
        if isinstance(max_count, bool) or max_count < 1:
            raise ValueError("max_count must be a positive integer")
        max_count = min(max_count, 200)
        if grep == r"^prune:":
            commits = self._prune_subject_commits(max_count)
            if not commits:
                return "no matching commits"
            return "\n".join(
                self._run_git(
                    [
                        "git",
                        "log",
                        "--max-count=1",
                        "--format=commit %H%nsubject %s%n%B%n---",
                        commit_hash,
                    ]
                )
                for commit_hash in commits
            )
        output = self._run_git(
            [
                "git",
                "log",
                f"--max-count={max_count}",
                "--extended-regexp",
                f"--grep={grep}",
                "--format=commit %H%nsubject %s%n%B%n---",
            ]
        )
        return output or "no matching commits"

    def git_show_file(self, revision: str, path: str, max_lines: int = FULL_READ_LINE_LIMIT) -> str:
        """Read a memory file as it existed at a git revision."""
        revision = self._validate_git_revision(revision)
        relative_path = self._allowed_history_path(path)
        if isinstance(max_lines, bool) or max_lines < 1:
            raise ValueError("max_lines must be a positive integer")
        object_type = self._git_path_type_at_revision(revision, relative_path)
        if object_type is None:
            return f"[file not present at revision: {revision}:{relative_path}]"
        if object_type != "blob":
            raise ValueError(f"historical path is not a file at revision: {revision}:{relative_path}")
        text = self._run_git(["git", "show", f"{revision}:{relative_path}"])
        lines = text.splitlines()
        end = min(len(lines), max_lines)
        if not lines:
            return "[empty file]"
        output = self._format_lines(lines, 1, end)
        if end < len(lines):
            output += f"\n[truncated: showing lines 1-{end} of {len(lines)}; raise max_lines for more]"
        return output

    def git_add(self, paths: list[str]) -> str:
        """Stage selected role-owned files under the RightMemory root."""
        if not paths:
            raise ValueError("paths must not be empty")
        relative_paths = []
        has_head = self._git_has_head()
        for path in paths:
            relative_path = self._allowed_commit_path(path)
            head_path_type = self._git_path_type_in_head(relative_path) if has_head else None
            index_path_kind = self._git_path_kind_in_index(relative_path)
            self._reject_stage_directory_path(
                relative_path,
                head_path_type,
                index_path_kind,
            )
            relative_paths.append(relative_path)
        self._run_git(["git", "add", "--", *relative_paths])
        return "staged: " + ", ".join(relative_paths)

    def git_commit(self, message: str, body: str | None = None, allow_empty: bool = False) -> str:
        """Commit staged role-owned files under the RightMemory root."""
        message = self._validate_commit_subject(message)
        body = self._validate_commit_body(body)
        if allow_empty and message != "prune: checkpoint":
            raise ValueError("empty commits are limited to prune: checkpoint")
        staged = self._run_git(["git", "diff", "--cached", "--name-only", "--no-renames", "--"])
        staged_files = [line for line in staged.splitlines() if line]
        if not staged_files and not allow_empty:
            raise ValueError("no staged changes to commit")
        for path in staged_files:
            self._allowed_commit_path(path)

        command = ["git", "commit", "-m", message]
        if allow_empty:
            command.insert(2, "--allow-empty")
        if body is not None:
            command.extend(["-m", body])
        self._run_git(command)
        commit_hash = self._run_git(["git", "rev-parse", "--short", "HEAD"])
        status = self.git_status()
        if status:
            return f"committed {commit_hash}: {message}\n{status}"
        return f"committed {commit_hash}: {message}"

    def git_discard(self, paths: list[str]) -> str:
        """Discard selected role-owned file changes."""
        if not paths:
            raise ValueError("paths must not be empty")
        relative_paths = [self._allowed_commit_path(path) for path in paths]
        has_head = self._git_has_head()
        head_path_types: dict[str, str | None] = {}
        if has_head:
            head_path_types = {
                path: self._git_path_type_in_head(path) for path in relative_paths
            }
        index_path_kinds = {
            path: self._git_path_kind_in_index(path) for path in relative_paths
        }
        for path in relative_paths:
            self._reject_discard_directory_path(
                path,
                head_path_types.get(path),
                index_path_kinds.get(path),
            )
            if (
                head_path_types.get(path) is not None
                and index_path_kinds.get(path) is None
                and self._worktree_file_exists(path)
            ):
                raise ValueError(
                    "cannot discard staged deletion with replacement; "
                    "preserve, move, or copy the replacement elsewhere, "
                    f"or commit it separately before discarding: {path}"
                )
            if head_path_types.get(path) is None and index_path_kinds.get(path) is None:
                raise ValueError(
                    "cannot discard untracked path with git_discard; "
                    f"use delete_file for plain untracked cleanup: {path}"
                )

        if has_head:
            tracked_paths = [
                path for path in relative_paths if head_path_types.get(path) is not None
            ]
            self._run_git(["git", "reset", "--", *relative_paths])
            if tracked_paths:
                self._run_git(["git", "checkout", "--", *tracked_paths])
        else:
            self._run_git(["git", "rm", "-f", "--cached", "--ignore-unmatch", "--", *relative_paths])
            tracked_paths = []

        for path in relative_paths:
            if path not in tracked_paths and index_path_kinds.get(path) is not None:
                self._unlink_worktree_file(path)
        return "discarded: " + ", ".join(relative_paths)

    def validate_memory(self, *, enforce_correction_capacity: bool = True) -> str:
        """Validate the complete RightMemory graph and correction collections."""
        return self.validate_documents(
            learning_errors=learning_validation_errors(self.memory_root),
            enforce_correction_capacity=enforce_correction_capacity,
        )

    def validate_documents(self, *, learning_errors: list[str], enforce_correction_capacity: bool) -> str:
        """Check the graph and corrections and include the caller's Learning diagnostics."""
        manifest = build_graph_manifest(self.memory_root)
        errors = [*manifest.errors, *learning_errors]
        corrections_path = self.memory_root / CORRECTIONS_PATH
        if corrections_path.is_file():
            correction_errors = validate_corrections_markdown(corrections_path.read_text(encoding="utf-8"))
            if not enforce_correction_capacity:
                correction_errors = [
                    error for error in correction_errors if not CORRECTIONS_CAPACITY_ERROR_RE.fullmatch(error)
                ]
            errors.extend(correction_errors)
        for correction_path in sorted(FIXED_CORRECTION_COLLECTION_PATHS):
            path = self.memory_root / correction_path
            if path.is_file():
                errors.extend(
                    validate_agent_correction_markdown(
                        path.read_text(encoding="utf-8"),
                        correction_path,
                    )
                )
        if errors:
            return "validation failed:\n" + "\n".join(f"- {error}" for error in errors)
        return f"validation passed: {len(manifest.items)} ids across {len(manifest.files)} RightMemory files"

    def _require_shared_view_builder_tool(self) -> None:
        if self.role not in SHARED_VIEW_BUILDER_ROLES:
            raise ValueError("shared-view compiler tools are only available to the shared-view-builder role")

    def _shared_view_selection_errors(
        self,
        *,
        include_headings: list[str],
        include_nodes: list[str],
        include_files: list[str],
        exclude_ids: list[str],
    ) -> list[str]:
        errors: list[str] = []
        manifest = build_graph_manifest(self.memory_root)
        memory_ids = {item_id: item.item_kind for item_id, item in manifest.items.items()}
        graph_files = {
            path.relative_to(self.memory_root).as_posix()
            for path in manifest.graph_files
        }
        errors.extend(self._id_selection_errors("include_headings", include_headings, memory_ids, expected_kind="heading"))
        errors.extend(self._id_selection_errors("include_nodes", include_nodes, memory_ids, expected_kind="node"))
        errors.extend(self._id_selection_errors("exclude_ids", exclude_ids, memory_ids, expected_kind=None))
        for value in include_files:
            path = Path(value)
            if path.is_absolute() or ".." in path.parts or path.as_posix() not in graph_files:
                errors.append(f"include_files entry must be a RightMemory graph file: {value}")
        return errors

    def _id_selection_errors(
        self,
        label: str,
        ids: list[str],
        memory_ids: dict[str, str],
        *,
        expected_kind: str | None,
    ) -> list[str]:
        errors: list[str] = []
        seen: set[str] = set()
        for item_id in ids:
            if item_id in seen:
                errors.append(f"{label} contains duplicate id: {item_id}")
                continue
            seen.add(item_id)
            actual_kind = memory_ids.get(item_id)
            if actual_kind is None:
                errors.append(f"{label} id not found in active memory: {item_id}")
            elif expected_kind is not None and actual_kind != expected_kind:
                errors.append(f"{label} id {item_id} is a {actual_kind}, not a {expected_kind}")
        return errors

    def _memory_id_kinds(self) -> dict[str, str]:
        manifest = build_graph_manifest(self.memory_root)
        return {item_id: item.item_kind for item_id, item in manifest.items.items()}

    def _file_view_rendered_context(self, path: Path) -> str:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8").strip()

    def _format_lines(self, lines: list[str], start: int, end: int) -> str:
        selected = lines[start - 1 : end]
        return "\n".join(f"{line_number}: {line}" for line_number, line in enumerate(selected, start=start))

    def _read_numbered_source(self, path: Path, label: str) -> str:
        lines = self._read_text(path).splitlines()
        if not lines:
            return f"Source: {label}\n\n[empty source]"
        return f"Source: {label}\n\n{self._format_lines(lines, 1, len(lines))}"

    def _read_text(self, path: Path) -> str:
        with path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
        if self.role == "retrieve" and path.suffix.lower() == ".md":
            return without_examples(text, keep_line_numbers=True)
        return text

    def _validate_memory_reference_id(self, value: str) -> str:
        clean = value.strip()
        return validate_item_id(clean)

    def _missing_skill_message(self, skill_id: str) -> str:
        return f"Skill not found: {skill_id}\n\n{self._available_skills_block()}"

    def _available_skills_block(self) -> str:
        manifest = build_graph_manifest(self.memory_root)
        ids = sorted(
            reference.id
            for reference in manifest.backing.values()
            if reference.kind == "S#" and self._is_safe_read_file(reference.path)
        )
        if not ids:
            return "Available skills:\n- none"
        return "Available skills:\n" + "\n".join(f"- {item}" for item in ids)

    def _missing_typed_backing_message(self, label: str, item_id: str, kind: str) -> str:
        manifest = build_graph_manifest(self.memory_root)
        ids = sorted(reference.id for reference in manifest.backing.values() if reference.kind == kind)
        available = "\n".join(f"- {value}" for value in ids) if ids else "- none"
        return f"{label} not found: {item_id}\n\nAvailable {label} ids:\n{available}"

    def _missing_mf_message(self, mf_id: str) -> str:
        return f"MF import not found: {mf_id}\n\n{self._available_mf_imports_block()}"

    def _available_mf_imports_block(self) -> str:
        imports_root = self.memory_root / RUNTIME_SHARED_VIEW_IMPORTS_PATH_PREFIX
        if not imports_root.is_dir() or not self._is_under_root(imports_root):
            ids = []
        else:
            connections = load_connections(self.memory_root)
            ids = []
            for path in imports_root.iterdir():
                if not path.is_dir() or not self._is_under_root(path):
                    continue
                connection = connections.get(path.name)
                expected_view_id = (
                    connection.target.view_id
                    if connection is not None and connection.target.view_id
                    else path.name
                )
                try:
                    validate_file_view_package(
                        path,
                        expected_view_id=expected_view_id,
                        namespace_id=path.name,
                    )
                except (FileNotFoundError, OSError, FileViewPackageError):
                    continue
                ids.append(path.name)
            ids.sort()
        if not ids:
            return "Available MF imports:\n- none"
        return "Available MF imports:\n" + "\n".join(f"- {item}" for item in ids)

    def _is_safe_read_file(self, path: Path) -> bool:
        return path.is_file() and self._is_under_root(path)

    def record_version(self, path: Path, data: bytes) -> None:
        self._read_signatures[path] = sha256(data).digest(), b"\r\n" in data

    def edit_target(self, path: str) -> tuple[str, bool]:
        relative = self._allowed_write_path(path)
        version = self._read_signatures.get(self.memory_root / relative)
        if version is None:
            raise ValueError(f"read {relative} before editing it")
        return relative, version[1]

    def check_version(self, path: Path, data: bytes) -> None:
        version = self._read_signatures.get(path)
        if version is None or version[0] != sha256(data).digest():
            relative = path.relative_to(self.memory_root)
            raise ValueError(f"{relative} changed since the last read; read it again before editing")

    def _allowed_commit_path(self, path: str) -> str:
        resolved = self._resolve_path(path)
        relative_path = resolved.relative_to(self.memory_root).as_posix()
        if self._is_allowed_write_path(relative_path):
            return relative_path
        raise ValueError(f"can only stage, commit, or discard {self._write_policy_label()}: {relative_path}")

    def _write_policy_label(self) -> str:
        if self.role == CURATION_PARENT_ROLE:
            return "curated content in " + ", ".join(self.curation_domains)
        if self.role in CURATOR_DOMAINS:
            return f"{CURATOR_DOMAINS[self.role]} learning content within the selected domain"
        if self.role in INSIGHT_ROLES:
            return "insight_logs/*.md"
        if self.role in SYNC_RECONCILER_ROLES:
            return (
                "RightMemory state files (including fixed Agent Correction collections), "
                "shared-view source files, or insight_logs/*.md"
            )
        if self.role in SHARED_VIEW_BUILDER_ROLES:
            return "shared_views/<id> source files"
        if self.role in PURSUIT_MAP_WRITE_ROLES:
            return "PURSUITS.md or PURSUIT_*.md files"
        if self.role in UPDATE_WRITE_ROLES:
            return "MEMORY.md or ordinary MEMORY_*.md context files"
        return "MEMORY.md or ordinary MEMORY_*.md files"

    def _is_allowed_write_path(self, relative_path: str) -> bool:
        if self.role == CURATION_PARENT_ROLE:
            return curation_owner(relative_path) in self.curation_domains
        if self.role in DOMAIN_ROLES.values():
            return DOMAIN_ROLES.get(curation_owner(relative_path)) == self.role
        if is_learning_state_path(relative_path):
            return False
        if relative_path in FIXED_CORRECTION_COLLECTION_PATHS:
            return self.role in SYNC_RECONCILER_ROLES
        if self.role in INSIGHT_ROLES:
            return self._is_insight_log_path(relative_path)
        if self.role in SYNC_RECONCILER_ROLES:
            return (
                self._is_active_rightmemory_path(relative_path)
                or relative_path == CORRECTIONS_PATH
                or relative_path == SHARED_VIEW_REGISTRY_PATH
                or relative_path == SHARE_REGISTRY_PATH
                or self._is_shared_view_definition_path(relative_path)
                or self._is_insight_log_path(relative_path)
                or (
                    is_learning_path(relative_path)
                    and not is_learning_state_path(relative_path)
                )
            )
        if self.role in SHARED_VIEW_BUILDER_ROLES:
            return self._is_shared_view_definition_path(relative_path)
        if self.role in PURSUIT_MAP_WRITE_ROLES:
            return self._is_active_pursuit_path(relative_path)
        if self.role == "pruner" and MEMORY_SKILL_FILE_RE.fullmatch(relative_path):
            return False
        return self._is_active_memory_path(relative_path)

    def _allowed_write_path(self, path: str) -> str:
        resolved = self._resolve_path(path)
        relative_path = resolved.relative_to(self.memory_root).as_posix()
        if self._is_allowed_write_path(relative_path):
            return relative_path
        raise ValueError(f"can only write {self._write_policy_label()}: {relative_path}")

    def _allowed_history_path(self, path: str) -> str:
        raw_path = Path(path)
        if raw_path.is_absolute() or ".." in raw_path.parts:
            raise ValueError("history paths must be relative memory files")
        relative_path = raw_path.as_posix()
        if self._is_active_memory_path(relative_path):
            return relative_path
        raise ValueError(f"can only read historical MEMORY.md or MEMORY_*.md files: {relative_path}")

    def _allowed_read_path(self, path: str) -> Path:
        resolved = self._resolve_path(path)
        relative_path = resolved.relative_to(self.memory_root).as_posix()
        if relative_path.casefold().startswith(RUNTIME_SHARED_VIEW_PATH_PREFIX):
            raise ValueError("runtime shared-view packages are only readable through read_mf")
        if not self._is_allowed_read_relative_file(relative_path):
            raise ValueError(f"file outside this role's document scope: {relative_path}")
        return resolved

    def _is_allowed_read_relative_file(self, relative_path: str) -> bool:
        if relative_path.partition("/")[0].casefold() in _INTERNAL_PATHS:
            return False
        if relative_path.casefold() == CORRECTIONS_PATH:
            return self.role in CORRECTIONS_READ_ROLES
        if self.role in CURATOR_READ_ROLES or self.role == "retrieve":
            return self._is_active_pursuit_path(relative_path) or curation_owner(relative_path) is not None
        if self.role in INSIGHT_ROLES:
            return self._is_active_memory_path(relative_path) or self._is_insight_log_path(relative_path)
        return True

    def read_patterns(self) -> tuple[str, ...]:
        if self.role in CURATOR_READ_ROLES:
            return CURATION_READ_PATHS
        if self.role in INSIGHT_ROLES:
            return INSIGHT_READ_PATHS
        return ()

    def denied_patterns(self) -> tuple[str, ...]:
        denied = list(_INTERNAL_PATHS)
        if self.role not in CORRECTIONS_READ_ROLES:
            denied.append(CORRECTIONS_PATH)
        # Harness wildcards also match slashes. These files live in one directory.
        if self.read_patterns():
            denied.extend(("MEMORY_*/*", "PURSUIT_*/*", "insight_logs/*/*"))
        return tuple(denied)

    def _is_active_memory_path(self, relative_path: str) -> bool:
        return relative_path == "MEMORY.md" or bool(MEMORY_DETAIL_FILE_RE.fullmatch(relative_path))

    def _is_active_pursuit_path(self, relative_path: str) -> bool:
        return relative_path == "PURSUITS.md" or bool(PURSUIT_DETAIL_FILE_RE.fullmatch(relative_path))

    def _is_active_rightmemory_path(self, relative_path: str) -> bool:
        return self._is_active_memory_path(relative_path) or self._is_active_pursuit_path(relative_path)

    def _is_insight_log_path(self, relative_path: str) -> bool:
        return bool(INSIGHT_LOG_FILE_RE.fullmatch(relative_path))

    def _is_shared_view_definition_path(self, relative_path: str) -> bool:
        return bool(SHARED_VIEW_DEFINITION_FILE_RE.fullmatch(relative_path))

    def _validate_git_revision(self, revision: str) -> str:
        revision = revision.strip()
        if not revision:
            raise ValueError("revision must not be empty")
        if revision.startswith("-") or not GIT_REVISION_RE.fullmatch(revision):
            raise ValueError("revision contains unsupported characters")
        return revision

    def _git_path_type_at_revision(self, revision: str, path: str) -> str | None:
        self._run_git(["git", "rev-parse", "--verify", f"{revision}^{{commit}}"])
        process = subprocess.run(
            ["git", "cat-file", "-t", f"{revision}:{path}"],
            cwd=self.memory_root,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if process.returncode != 0:
            return None
        return process.stdout.strip()

    def _prune_subject_commits(self, max_count: int) -> list[str]:
        output = self._run_git(["git", "log", "--format=%H %s"])
        commits: list[str] = []
        for line in output.splitlines():
            commit_hash, separator, subject = line.partition(" ")
            if separator and subject.startswith(PRUNE_SUBJECT_PREFIX):
                commits.append(commit_hash)
                if len(commits) >= max_count:
                    break
        return commits

    def _validate_commit_subject(self, message: str) -> str:
        message = message.strip()
        if not message:
            raise ValueError("commit message must not be empty")
        if "\x00" in message:
            raise ValueError("commit subject must not contain NUL bytes")
        lines = message.splitlines()
        if len(lines) != 1:
            raise ValueError("commit subject must be a single line")
        if len(message) > COMMIT_MESSAGE_LINE_LIMIT:
            raise ValueError(f"commit subject must be <= {COMMIT_MESSAGE_LINE_LIMIT} characters")
        return message

    def _validate_commit_body(self, body: str | None) -> str | None:
        if body is None:
            return None
        body = body.strip()
        if not body:
            return None
        if "\x00" in body:
            raise ValueError("commit body must not contain NUL bytes")
        return body

    def _resolve_path(self, path: str) -> Path:
        raw_path = Path(path)
        if raw_path.is_absolute():
            resolved = raw_path.resolve(strict=False)
        else:
            resolved = (self.memory_root / raw_path).resolve(strict=False)
        if not self._is_under_root(resolved):
            raise ValueError(f"path escapes RightMemory root: {path}")
        return resolved

    def _is_under_root(self, path: Path) -> bool:
        try:
            path.resolve(strict=False).relative_to(self.memory_root)
        except ValueError:
            return False
        return True

    def _run_git(self, command: list[str]) -> str:
        process = subprocess.run(
            command,
            cwd=self.memory_root,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if process.returncode != 0:
            detail = process.stderr.strip() or process.stdout.strip()
            raise RuntimeError(f"git command failed: {detail}")
        return process.stdout.strip()

    def _git_has_head(self) -> bool:
        process = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=self.memory_root,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return process.returncode == 0

    def _git_path_type_in_head(self, path: str) -> str | None:
        process = subprocess.run(
            ["git", "cat-file", "-t", f"HEAD:{path}"],
            cwd=self.memory_root,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if process.returncode != 0:
            return None
        return process.stdout.strip()

    def _git_path_kind_in_index(self, path: str) -> str | None:
        process = subprocess.run(
            ["git", "ls-files", "-z", "--", path],
            cwd=self.memory_root,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if process.returncode != 0:
            detail = process.stderr.strip() or process.stdout.strip()
            raise RuntimeError(f"git command failed: {detail}")
        entries = [entry for entry in process.stdout.split("\0") if entry]
        if not entries:
            return None
        if any(entry == path for entry in entries):
            return "file"
        prefix = path.rstrip("/") + "/"
        if any(entry.startswith(prefix) for entry in entries):
            return "tree"
        return None

    def _reject_discard_directory_path(
        self,
        path: str,
        head_path_type: str | None,
        index_path_kind: str | None,
    ) -> None:
        resolved = self.memory_root / path
        if resolved.exists() and not (resolved.is_file() or resolved.is_symlink()):
            raise ValueError(f"cannot discard directory path: {path}")
        if head_path_type == "tree" or index_path_kind == "tree":
            raise ValueError(f"cannot discard directory path: {path}")

    def _reject_stage_directory_path(
        self,
        path: str,
        head_path_type: str | None = None,
        index_path_kind: str | None = None,
    ) -> None:
        resolved = self.memory_root / path
        if resolved.exists() and not (resolved.is_file() or resolved.is_symlink()):
            raise ValueError(f"cannot stage directory path: {path}")
        if head_path_type == "tree" or index_path_kind == "tree":
            raise ValueError(f"cannot stage directory path: {path}")

    def _unlink_worktree_file(self, path: str) -> None:
        resolved = self.memory_root / path
        if resolved.is_file() or resolved.is_symlink():
            resolved.unlink()
        elif resolved.exists():
            raise RuntimeError(f"cannot discard directory path: {path}")

    def _worktree_file_exists(self, path: str) -> bool:
        resolved = self.memory_root / path
        return resolved.is_file() or resolved.is_symlink()

def _capability_from_selected_views(file_view_id: str | None, question_view_id: str | None) -> str:
    has_file = bool(str(file_view_id or "").strip())
    has_question = bool(str(question_view_id or "").strip())
    if has_file and has_question:
        return "both"
    if has_file:
        return "file_context"
    if has_question:
        return "live_questions"
    return "auto"

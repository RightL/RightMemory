# Updating an Existing RightMemory Root

For routine updates, start with the [existing installation checklist](INSTALL.md#existing-installations).
Use this page when a command, file format or ownership rule has changed.

RightMemory develops against its current model. When an upgrade changes commands, ownership, or stored formats, ask an agent to inspect the actual root using this explanation and the current package references. The product does not carry historical readers, automatic conversion, or template cleanup for older installations. Ordinary installation preserves user data and validates the current format; cleanup is a separate requested task.

## Current Content Ownership

| Content | Current home |
| --- | --- |
| Context about the user, other people, projects, choices, and their reasons | The ordinary Memory graph |
| Guidance about how agents should work with the user | `learning/guidance/` |
| Reusable contrasts between prior agent work and a user redirection | The two fixed Agent Correction collections |
| Useful work cases with partial or contextual lessons | `learning/experiences/` |
| Reusable methods and their supporting resources | `learning/skills/<slug>/SKILL.md` and its assets |

Pursuit remains the user's direction map. Root `corrections.md` remains feedback about RightMemory curation. Read current definitions with `rightmemory reference <name>`, using `schema`, `memory`, `guidance`, `work-skills`, or `agent-correction` as needed.

## What Changed

Insight, Pruner and Historian have been retired. Before upgrading, stop any
running `insight` and `pruner` watchers using the previous installation and
finish pending work. Remove their scheduled commands and the `[insight]`,
`[pruner]` and `[historian]` tables, including subtables, from each affected
configuration. The installer leaves existing configuration untouched and
rejects unsupported keys.

`watch start` now manages only optional sync. Maintain handles cleanup,
without a commit-count trigger or revival checkpoints. Weekly maintenance
remains opt-in. The old `insight_logs/` files and Git history stay on disk.
Open those files directly or ask your agent to inspect Git for past decisions.
The `insight`, `prune` and `history` commands and the Insights web panel and
API have been removed. Curation's search of processed evidence is unchanged.

Retrieve and maintenance counts now skip complete [starter example blocks](../README.md#starter-examples).
Check any real entries you added inside the markers, especially Focus entries in
an older `PURSUITS.md`. Move those entries outside the block to make them
retrievable. Reinstall leaves existing files as found and adds no missing examples.

[Install from a settings file](../README.md#install-from-a-settings-file)
with `--config <settings.toml>` for a fresh store. Add `--codex-mcp`,
`--claude-mcp` or both to connect all projects in the chosen clients
and preapprove Retrieve and Submit by default. Claude Code uses
`rightmemory mcp --root <memory-root>` to keep the store fixed across projects.
Reinstall with the same mode and paths, omitting `--config` and MCP flags.
Existing stores keep their settings and registrations. To connect another
client or change approvals, see [manual MCP setup](MCP.md#manual-registration).

To change models, edit the local `rightmemory.toml`. Use `[agent_cli]` for
general defaults and `[update.agent_cli]` for configured Update and Maintenance.
Explicit role overrides, including `[curation-parent.agent_cli]`, take
precedence. For Update and Maintain, Codex and Claude Code parents now
prefer built-in subagents when the domain can inherit the parent's settings.
Other domains continue to use configured workers.

Update now starts at 20 pending candidates by default and accepts up to
48,000 evidence characters per run. Explicit `[curation.batch]` settings
still apply. If you set only `target_batch_candidates` below 20, also set
`trigger_candidates` at or below that target. History search pages still
hold up to 24,000 evidence characters.

Refresh the runtime dependencies when upgrading a standalone installation.
Standalone file tools now use `pydantic-ai-harness`. If you maintain custom
instructions, use `list_files`, `grep` and `read_file` in place of `glob`,
`outline_file`, `read_command` and `read`. Use `edit_file` with one unique
`old_text` and `new_text` pair or a batch of `replacements`. There is no
`replace_all` flag. For a Markdown outline, search for `^#` with `grep`.
Use `git_status` and `git_diff` for read-only Git inspection. Retrieve and
CLI-agent keep their existing tools.
In Update and Maintenance, each curator edits its own files.
The parent handles validation and Git writes for the selected domains.
Existing model settings and stored content need no changes for these tools.

Refresh the maintenance skills to have the current assistant lead manual
maintenance by default, including in CLI-agent and standalone installations.
Ask explicitly to use the configured models for a manual task.

Automatic maintenance uses a boolean [`enabled`](../README.md#curation-execution-and-recovery)
in `[curation.maintenance]`. If your local `rightmemory.toml` or an installation
template contains `mode` in this table, replace it before upgrading. Use
`enabled = false` for the former `off` or `review` settings. Use `enabled = true`
only for automatic edits and deletions without approval. Retrieval no longer
offers reminders. The installer rejects the old key and leaves the file intact.

Existing stores with no `enabled` key stay off on reinstall, even with
`weekly = true`. For fresh installs with `--config`, pressing Enter at the
maintenance prompt or using `--yes` now enables automatic maintenance unless
the template disables it. In unattended install scripts, replace
`--maintenance review` with `--no-maintenance` and drop `--maintenance automatic`.
External scheduled tasks are independent.
The local completion history shown by `rightmemory status` starts with new completions.

To set a different Codex reasoning effort for configured maintenance,
upgrade the runtime before adding `reasoning_effort` to `[curation.maintenance]`.
Older runtimes reject the key. Omit it to retain each role's existing effort.

There is one submission route: `rightmemory submit` or the MCP tool `rightmemory_submit`. A parent coordinates Memory, guidance, and skills against the same evidence, reviews their combined changes in one isolated worktree, and publishes once. `rightmemory curate begin` and `run` default to `--domain all`; Update requires that scope. Single-domain Maintain remains available with `--domain memory|guidance|skills --mode maintain --scope "..."`. The former `update submit/pull/undo`, `assistant submit/update`, `learning ...`, and `guidance submit` interfaces are removed. Update is still the internal Memory role and default writer configuration name; the new internal `curation-parent` role inherits that configuration unless overridden.

For configured curation, the parent returns its report to the runner, which closes the session before publication. Resume an interrupted configured parent with `curate run` and its original domain and mode. Native parents continue to publish with `curate complete`.

Domain agents now return edits to the parent through `worker-begin` and `worker-complete`, or the configured `worker-run` command. Their return does not publish or mark evidence processed. Finish active tasks with the old runtime before reinstalling; existing unfinished tasks block replacement. Previously retained content and processing receipts remain in place, and pending evidence is considered by the new shared parent workflow. The upgrade does not run maintenance or rewrite existing memory.

Ordinary `rightmemory mcp` now exposes exactly `rightmemory_retrieve` and `rightmemory_submit`. Calls to the removed `rightmemory_begin_curation`, `rightmemory_complete_curation`, `rightmemory_curation_status`, `rightmemory_withdraw_candidate`, and `rightmemory_run_curation` tools use the corresponding `begin`, `complete`, `status`, `withdraw`, and `run` subcommands of `rightmemory curate`. Native `assistant mcp` provides model-free parent and domain-worker controls. Configured worker scheduling now runs the shared parent.

Ordinary MCP submission now returns empty success after local capture and worker wake. The worker handles sync in the background. Check `rightmemory status` for commits awaiting sync. Retrieval and submission can restart interrupted work and surface actionable warnings. A successful sync can bring forward an Update delayed by an offline Git remote. The evidence format is unchanged. Use the CLI to inspect accepted evidence or recover curation.

`learning/candidates/` holds pending evidence. After all three domains finish, the program removes the raw source. Processing records retain identities and hashes. Update can look back at processed submissions in existing Git history, including observations that were never retained as formal memory. The [history window](../README.md#curation-execution-and-recovery) defaults to 90 days and 150 entries, with 50 provided automatically. Set `[curation.history]` field `max_candidates = 0` to disable history. The new `curate search-history` command requires an active Update. Withdrawing a processed submission excludes it from future history lookups and preserves published conclusions. No conversion or backfill is required. Maintenance and ordinary retrieval retain their existing scope.

Older installations may have `AGENT_GUIDANCE_INBOX.md`, a separate `update_queue/`, immutable `update_records/`, or local async outboxes. These are no longer read, processed, or synchronized as active product state. Inspect their actual value and unfinished work before retiring them. Finish work with the old executor when practical, or preserve useful evidence and submit it through the current interface during the requested cleanup. Do not manufacture current processing receipts to make old state look completed.

Review/Reviewer and Dreamer execution, and the separate asynchronous Update worker, are removed. Stop the old background processes before replacing that installation. Remove obsolete `[review]`, `[reviewer]`, `[dreamer]`, and `[update.async]` settings while preserving unrelated configuration. Current validation reports incompatible state; it does not recognize or convert historical `Next` fields or old evidence formats.

Pursuit graph-node bullets with an arrowed edge list are no longer accepted as map leaves. During requested cleanup, represent a retained direction as a heading or keep contextual material as ordinary Markdown, preserving meaningful ids and references. Ordinary lists, plain grouping headings, and standalone Focus references remain supported. Validation reports incompatible lines without converting or deleting them; Memory nodes and imported Memory graphs keep their current syntax.

The Hub's local database also uses the current schema without automatic historical upgrades. If required tables or fields are missing, have the cleanup agent inspect that database and preserve useful data while bringing it to the current schema; normal startup does not rewrite existing data or backfill historical rows.

Inspect local customizations before disabling obsolete installed skills or deleting old package-reference copies. Current daily entries and maintenance skills replace earlier review workflows. `maintain-rightmemory-system` handles maintenance across all three domains; the existing three maintenance skills use the same parent flow for focused requests. The installer only handles the two current daily entries when switching modes; it does not identify historical managed copies by hashes or sweep old role directories.

## Cleanup Judgment

An older root may contain guidance in a Behavior section, instructions behind `S#` headings, or unsettled interactions in an inbox. Reconcile useful content into its current home according to meaning and intended use, preserving valuable concrete context and working references. Copying every old item would carry the same clutter into new directories.

`S#` and `MF#` remain supported graph resources, including imported instructions. Their presence is not a compatibility error. Preserve package-owned imports and relocate an instruction only when its ownership or use needs to change. Fixed Agent Corrections already have a current home and need no second case library.

Use the user-selected root, preserve unrelated edits, and retain a recoverable starting point. Inspect current validation findings and actual content, make the requested cleanup as a coherent change, then run `rightmemory validate --root <root>`. Report what changed and any unresolved evidence before retrying installation. Current active claims and unfinished tasks still use their normal recovery controls; historical cleanup is not permission to replace live work.

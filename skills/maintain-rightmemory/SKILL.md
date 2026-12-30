---
name: maintain-rightmemory
description: "Use when the user explicitly asks to inspect or maintain ordinary RightMemory context, including memory about the user and other people."
---

# Maintain Memory

Use the shared Memory core to improve the requested context. This is the maintenance mode of the same curator that learns from ordinary submissions.

An explicit request to change these surfaces authorizes the requested maintenance. Read-only inspection does not authorize edits. Resolve ordinary local details from the current state, and ask only when a missing target or materially different interpretation prevents a safe change; do not add a routine preview-and-approval ceremony.

Use the user's exact root or profile. Otherwise run `rightmemory status` from the task's working directory and use its reported root. If the root remains unknown, ask rather than guessing.

For a read-only request, inspect relevant Memory and its references, using `rightmemory reference schema` and `rightmemory reference memory`, and report your findings without editing.

For requested changes, act as the parent in this conversation by default. If the user explicitly asks for RightMemory's configured models, skip to **Configured execution**.

```bash
rightmemory curate --root <active-root> begin --domain memory --mode maintain --scope "<requested scope>"
```

Check the returned `executor`, mode, and scope before delegating. If a task is already active, preserve its executor and scope. Do not take over a configured task.

Read the returned `instructions_file`. Prepare the domain contribution with the supplied `worker-begin` command and delegate the returned instructions and shared `worktree` to a native agent. Record its result with `worker-complete`. Review the actual changes before validation, Git commits, and publication. After interruption, confirm workers have ended and resume the same task. Use its `retry_argv` for abandoned or stale work.

Improve future understanding of the user, other people, decisions, and circumstances within the requested scope. Remove trivial or misleading context rather than merely compacting it, and preserve consequential uncertainty or missing context. Agent guidance and correction cases belong to `maintain-agent-guidance`; work experiences and instruction bodies belong to `maintain-work-skills`. Preserve relevant graph references. Pursuit remains read-only; explicit map changes use `maintain-pursuit-map`.

Validate and commit as the task directs, then use its returned completion command. The program's completion receipt confirms publication to the active root. If completion is interrupted, inspect the supplied status command and retry the same task instead of repeating the curation. Maintenance leaves pending candidates and their processing state to Update.

Report the meaningful changes, remaining uncertainty, and actual publication result.

## Configured execution

Use this command only when the user explicitly requests the configured models.

```bash
rightmemory curate --root <active-root> run --domain memory --mode maintain --scope "<requested scope>"
```

Report the result, including any incomplete work. Do not switch models or start a native task after a failure.

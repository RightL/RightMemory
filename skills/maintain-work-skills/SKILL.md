---
name: maintain-work-skills
description: "Use when the user asks to inspect or maintain RightMemory work experiences, reusable procedures, skills, or their supporting resources."
---

# Maintain Work Experience and Skills

Use the shared work-skills core for the requested scope. This is the maintenance mode of the same curator that learns from ordinary submissions.

An explicit request to change these surfaces authorizes the requested maintenance. Read-only inspection does not authorize edits. Resolve ordinary local details from the current state, and ask only when a missing target or materially different interpretation prevents a safe change; do not add a routine preview-and-approval ceremony.

Use the user's exact root or profile. Otherwise run `rightmemory status` from the task's working directory and use its reported root. If the root remains unknown, ask rather than guessing. Read `rightmemory reference work-skills`.

For a read-only request, inspect relevant experiences, skills, and available resources and report your findings without editing.

For requested changes, act as the parent in this conversation by default. If the user explicitly asks for RightMemory's configured models, skip to **Configured execution**.

```bash
rightmemory curate --root <active-root> begin --domain skills --mode maintain --scope "<requested scope>"
```

Check the returned `executor`, mode, and scope before delegating. If a task is already active, preserve its executor and scope. Do not take over a configured task.

Read the returned `instructions_file`. Prepare the domain contribution with the supplied `worker-begin` command and delegate the returned instructions and shared `worktree` to a native agent. Record its result with `worker-complete`. Review the actual changes before validation, Git commits, and publication. After interruption, confirm workers have ended and resume the same task. Use its `retry_argv` for abandoned or stale work.

Judge whether retained work helps a later agent reproduce a meaningful outcome with less user direction. Improve relevant experience, methods, checks, or resources without forcing every case into a skill. Graph-linked S# resources may inform the task; preserve working references while improving instruction bodies within the supplied writable scope.

Validate and commit as the task directs, then use its returned completion command. The program's completion receipt confirms publication to the active root. If completion is interrupted, inspect the supplied status command and retry the same task instead of repeating the curation. Maintenance leaves pending candidates and their processing state to Update.

Report what improved, which outcomes were actually demonstrated, remaining uncertainty, and the actual publication result.

## Configured execution

Use this command only when the user explicitly requests the configured models.

```bash
rightmemory curate --root <active-root> run --domain skills --mode maintain --scope "<requested scope>"
```

Report the result, including any incomplete work. Do not switch models or start a native task after a failure.

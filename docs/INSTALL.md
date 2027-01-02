# Install RightMemory for a user

Use the supplied package's installer, guide and settings together.
Otherwise use the requested checkout or clone
[RightMemory](https://github.com/RightL/RightMemory). Run commands from the
directory containing `install.ps1` and `install.sh`.

## 1. Check the machine before changing it

- Check the OS, `git --version` and `uv --version`. The installer uses uv to
  find or provision Python 3.11+. See [prerequisites](../README.md#prerequisites).
- Locate the requested client and any existing `rightmemory` command.
  Use `Get-Command rightmemory -All` in PowerShell or `type -a rightmemory`
  in Bash. If present, run `rightmemory status` and check the reported root.
  Check `RIGHTMEMORY_ROOT` and any [project profile](../README.md#profiles)
  before assuming this is the intended store.
- Check the intended root (default `~/.rightmemory`) for `.runtime/install.stamp`,
  `rightmemory.toml`, `MEMORY.md`, `PURSUITS.md` and Git history. Check the
  client's skills and MCP registration even if the CLI is missing from `PATH`.
  Inspect only relevant settings. Keep credentials and memory contents private.

If any existing or partial installation turns up, go to
[Existing installations](#existing-installations). Reserve `--config` for a
fresh store in its own directory outside other Git repositories.

## 2. Choose how the user will work

| User's goal | Recommended setup |
| --- | --- |
| Use an existing Codex account across projects | `cli-agent` with `--codex-mcp`. One personal store serves all Codex projects. |
| Use a Claude Code account across projects | `cli-agent` with `--claude-mcp`. Check that `claude` is on PATH. |
| Share one store across Codex and Claude Code | Include both MCP flags in the same installation. Choose the provider separately. |
| Use a model API or a local model server | `standalone` with [API settings](../README.md#standalone-config). |
| Have the current assistant supply its own agents and file tools | Follow [Assistant execution](ASSISTANT_EXECUTION.md). Use `assistant` with both paths and no `--config`. |

For **native assistant execution**, follow the linked setup, skip the TOML
and Codex commands below and go to [verification](#4-verify-and-report).

A client with shell access can use the CLI with any configured backend.
Choose the client and the model provider separately. Recommend the client
already in use if the choice is open. Check sign-in where available and
let the user handle any required sign-in.

### Prepare settings for a fresh store

Use the actual path of a supplied settings file and check that its provider
matches the intended mode. A package's `pyproject.toml` is build metadata.
Without a supplied file, create a private TOML file outside the checkout and
memory root. For an API backend use the [standalone settings](../README.md#standalone-config).
For an existing CLI account, this minimal file uses the provider's model
defaults. Use `"claude"` for Claude Code.

```toml
[agent_cli]
provider = "codex"
```

Honor the user's [model and retrieval choices](../README.md#settings-file-examples).
Omit optional services unless supplied or requested. Leave sync disabled
until the store has a private Git upstream.

### Resolve only the choices still open

Explain the proposed client, scope, data destinations and maintenance behavior
in plain language. Group any unresolved choices in one message. Reuse prior
answers and permissions.

- **Global access.** Confirm which clients should use the store across all
  projects. Each [MCP flag](MCP.md) registers the server, adds global
  instructions and preapproves Retrieve and Submit by default. Choose
  one daily entry per client conversation.
- **Data sharing.** Embedding and reranking can process queries and source text
  from the entire store. Decision receives queries and full candidate entries.
  Confirm any previously unapproved destinations before connecting. Model
  providers also receive the inputs for the roles they run.
- **Maintenance.** Strongly recommend keeping automatic maintenance on for
  fresh stores. Explain that Update can keep adding material indefinitely.
  When any domain reaches $150\%$ of its limit, the worker maintains all
  three domains together and may edit or delete information without further
  approval. Use the default unless the user or their template opts out.
  Weekly maintenance is optional and defaults to off. Updates still run
  when a batch is ready even if automatic maintenance is off.

## 3. Install once

For an agent without interactive input, use `--yes` once the selected changes
are authorized. Set `$settingsFile` to the actual absolute TOML path first.
For interactive setup, omit `--yes` and let the user review the settings.

**Fresh Codex install across all projects**

```powershell
.\install.ps1 --mode cli-agent --config "$settingsFile" --codex-mcp --yes
```

```bash
bash ./install.sh --mode cli-agent --config "$settingsFile" --codex-mcp --yes
```

**Fresh Claude Code install across all projects**

```powershell
.\install.ps1 --mode cli-agent --config "$settingsFile" --claude-mcp --yes
```

```bash
bash ./install.sh --mode cli-agent --config "$settingsFile" --claude-mcp --yes
```

**API models** use `--mode standalone --config "$settingsFile" --yes` with the API settings file.
Use either or both MCP flags with either backend. For a single client's
daily CLI skill, omit the MCP flags and pass the root and that client's skills directory as the
last two arguments. See [all options](../README.md#install-modes).

When the template omits `[curation.maintenance].enabled`, pressing Enter at
the maintenance prompt or using `--yes` enables automatic maintenance.
To opt out, add `--no-maintenance` before any paths. Honor an explicit
`enabled` setting in the template. A conflicting flag stops installation.
Weekly checks require both `enabled = true` and `weekly = true`.

If a service check fails after installation, the store already exists.
Fix the reported issue and rerun the check command printed by the installer.
After a successful install, go to [verification](#4-verify-and-report).

## Existing installations

Read the installed mode and any `codex_mcp=true` or `claude_mcp=true` markers in
`.runtime/install.stamp`. Identify the original root and skills target from
the current setup. If the requested setup already works, proceed to verification.

- **Update.** Check `[curation.maintenance]` in the store's `rightmemory.toml`.
  If it contains `mode`, follow [Upgrading](UPGRADING.md) before reinstalling.
  Preserve existing settings. An omitted `enabled` key stays off on reinstall.
  Use the same installer mode and paths. For example, an existing
  default-path Codex MCP install uses `.\install.ps1 --mode cli-agent` or
  `bash ./install.sh --mode cli-agent`. Omit `--config` and all its dependent
  flags. Reinstall preserves local settings. Check for customized skills before
  refreshing installed files.
- **Change settings or connect MCP.** Apply only the requested changes to the
  local `rightmemory.toml` or follow [manual MCP setup](MCP.md#manual-registration).
  Preserve other settings. A conflicting registration needs inspection.
- **Incomplete or blocked.** Check `rightmemory curate --root "<root>" status`
  for unfinished work. Keep the existing runtime, files and Git history intact
  while resolving any reported blocker. See [Upgrading](UPGRADING.md) before
  repairing incompatible state. Never reset the store to get a fresh install.

## 4. Verify and report

Use the installed command printed by the installer if a new shell cannot find
it. Substitute the actual memory directory below.

```text
rightmemory validate --root "<root>"
rightmemory status
```

1. **Local store.** Check that validation succeeds and status reports the
   intended root. Inspect any issues even when the command exits successfully.
   A worker can be idle until a batch is ready.
2. **Model configuration.** Skip this check for `assistant`. For a fresh
   `--config` installation, check the resolved roles in the installer preview.
   For an existing or edited store, [check the role settings](#check-existing-role-settings)
   locally. A valid store can still lack `rightmemory.toml` or a writer.
3. **Client connection.** For skills, check the expected daily skill in the
   selected directory and confirm the client can load it. For Codex MCP,
   check the command, working directory and `RIGHTMEMORY_ROOT`. For Claude Code,
   run `claude mcp get rightmemory` and check the user scope, connection and
   `--root` path. Check the global instruction and [two tool approvals](MCP.md#manual-registration)
   and preserve existing user choices. After a restart, check for
   `rightmemory_retrieve` and `rightmemory_submit` in a fresh session.
   Report a pending restart if needed.
4. **Live checks.** With `--config` the installer probes configured retrieval
   services using synthetic text. Tool discovery alone proves only visibility.
   Skip live agent calls by default. With permission, `--check-writes` tests
   CLI writers on a disposable store during setup. `rightmemory doctor agent-cli`
   calls multiple roles after configuration and can use substantial allowance.
   Never submit test evidence to the user's personal store.

Report the root, client, maintenance choice, models, checks passed and anything
unverified. Say “provider default” for an unspecified model. A new store has
[starter examples](../README.md#starter-examples). Leave them intact unless
the user requested personalization. Write real content outside the markers.

### Check existing role settings

Run this with the [installed Python](../README.md#runtime-and-command-paths)
(`venv\Scripts\python.exe` on Windows or `venv/bin/python` on Unix) from
outside the source checkout. Substitute the absolute root. This resolves
model choices locally without printing credentials or contacting providers.

```python
from pathlib import Path
from rightmemory.config import load_config, load_curation_role_config

root = Path(r"<root>")
for role in ("retrieve", "curation-parent", "update", "guidance-curator", "skills-curator"):
    config = load_config(role, root)
    if role == "retrieve":
        print("retrieval", config.retrieve_backend)
    agent = config.agent_cli
    if agent:
        print(role, agent.provider, agent.model or "provider default", agent.reasoning_effort or "")
    elif config.model_id:
        print(role, config.model_id)
    if role != "retrieve" and agent and agent.provider == "codex":
        maintenance = load_curation_role_config(role, root, mode="maintain").agent_cli
        if maintenance.reasoning_effort != agent.reasoning_effort:
            print(role, "maintenance effort", maintenance.reasoning_effort)
```

If settings are missing, configure the requested backend in the existing
root with the user's choices. Preserve unrelated settings and recheck.
Successful resolution confirms configuration only. Model access still
requires a live call.

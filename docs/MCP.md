# RightMemory MCP

For native assistant execution, use `rightmemory assistant --root /absolute/memory-root mcp --transport stdio` with the shared `rightmemory-assistant` skill. This transport exposes the model-independent assistant core and returns native-agent handoffs and batch notices. See [Assistant execution](ASSISTANT_EXECUTION.md) for setup, filesystem access, and verification boundaries.

The `rightmemory mcp` server described below keeps the existing internal role backend and its ordinary-agent contract.

## Automatic registration

For a [fresh store](../README.md#install-from-a-settings-file), select
`--codex-mcp`, `--claude-mcp` or both. The installer previews the changes,
registers the installed Python by absolute path, and adds a global usage
instruction in each client. By default it preapproves only
`rightmemory_retrieve` and `rightmemory_submit`. Managed policies can
still require review. A conflicting registration stops setup.

- **Codex** uses `config.toml` in `CODEX_HOME` or `~/.codex`. The working
  directory and `RIGHTMEMORY_ROOT` point at the store. The installer keeps
  an explicit `default_tools_approval_mode` and existing tool settings.
- **Claude Code** uses `claude mcp add --scope user` to register the
  server. The installer adds missing rules to `permissions.allow` in
  `settings.json` and the instruction to `CLAUDE.md` in `CLAUDE_CONFIG_DIR`
  or `~/.claude`. It respects existing allow, ask and deny rules. Check
  for project servers named `rightmemory` because [Claude Code gives
  those registrations precedence](https://code.claude.com/docs/en/mcp#user-scope).

Restart each selected client. Skip manual registration and the daily CLI
skill in that setup. Internal Codex threads disable the `rightmemory`
server and internal Claude Code runs deny its tools so neither can call
back into the same workflow. The optional text filter disables all MCP
servers for its own thread.

## Manual registration

Use this path for a client you want to connect to an existing configured
store, or a fresh install where you omitted that client's MCP flag. Check for an
existing registration first. The client needs the installed command and
the intended root. RightMemory uses the models in that root's
`rightmemory.toml` even when the host runs a different model.

The local MCP stdio server uses the official MCP Python SDK v2.

```bash
rightmemory mcp
```

Use `rightmemory mcp --root <memory-root>` to select one store regardless of
the working directory. Without `--root`, the server resolves its Memory
root once at startup in this order.

1. an explicit `--profile`;
2. the nearest project `.rightmemory-profile`;
3. `RIGHTMEMORY_ROOT`;
4. the default RightMemory root.

Use an explicit profile when the MCP host does not launch the server from the project directory:

```bash
rightmemory --profile my-project mcp
```

For clients that accept JSON, a typical entry looks like this.

```json
{
  "mcpServers": {
    "rightmemory": {
      "command": "rightmemory",
      "args": ["mcp"]
    }
  }
}
```

For a named profile, use `"args": ["--profile", "my-project", "mcp"]`.

Use the absolute installed command if the client cannot find `rightmemory`
on its path.

Replace both placeholders with absolute paths. Use the Python executable
inside the [installed virtual environment](../README.md#runtime-and-command-paths)
(`Scripts\python.exe` on Windows or `bin/python` on Unix). Keep the virtual
environment path even if the executable is a symlink.

For **Claude Code across all projects**, register the server once.

```bash
claude mcp add --scope user rightmemory -- "<runtime-python>" -I -X utf8 -m rightmemory.entrypoint mcp --root "<memory-root>"
```

For automatic approval, merge the following names into `permissions.allow`
in your user `settings.json`. Preserve other entries and any explicit
restrictions. Run `claude mcp get rightmemory` to check the connection.

```json
{
  "permissions": {
    "allow": [
      "mcp__rightmemory__rightmemory_retrieve",
      "mcp__rightmemory__rightmemory_submit"
    ]
  }
}
```

For **Codex across all projects**, the [installer](../rightmemory/mcp_setup.py)
uses the following layout in the active Codex home's `config.toml`.

```toml
[mcp_servers.rightmemory]
command = '<runtime-python>'
cwd = '<memory-root>'
args = ["-I", "-X", "utf8", "-m", "rightmemory.entrypoint", "mcp"]

[mcp_servers.rightmemory.env]
RIGHTMEMORY_ROOT = '<memory-root>'

[mcp_servers.rightmemory.tools.rightmemory_retrieve]
approval_mode = "approve"

[mcp_servers.rightmemory.tools.rightmemory_submit]
approval_mode = "approve"
```

When automatic use is requested, add the following instruction once to the
active guidance file, such as `AGENTS.md` or `CLAUDE.md`. For global Codex
setup the installer uses a nonempty `AGENTS.override.md` when present,
otherwise `AGENTS.md`.

```markdown
Read the RightMemory MCP tool instructions, then automatically use the RightMemory MCP tools according to those instructions.
```

Reload the client and follow the [verification steps](INSTALL.md#4-verify-and-report).
Use one daily entry in each conversation. Skip the CLI orchestration skill
when using ordinary MCP.

## Ordinary-agent tools

`rightmemory_retrieve` retrieves context that could materially affect the work, including relevant pending evidence and complete skills. `rightmemory_submit` records useful evidence once for Memory, guidance, and skills. The submitting agent does not need to choose its final lesson or destination.

These are the two tools exposed by ordinary `rightmemory mcp`. Curation runs through the configured worker; inspection, maintenance, recovery, and withdrawal use the CLI.

Tool and parameter descriptions carry the ordinary-agent contract. An internal MCP client need not load the command-backed daily skill as well; native assistant MCP keeps the shared `rightmemory-assistant` skill for delegation.

Capture favors useful evidence before demanding a settled general rule. Preserve scope and uncertainty, and capture distinct later occurrences when they add evidence. Pending candidates participate in relevant retrieval. At parent publication, the program records processing for all three domains and removes the fully processed raw sources. Useful cases or experiences remain where the curators retained them.

Ordinary `rightmemory_submit` returns empty success once the evidence is committed locally and the configured worker has been signaled. Pending evidence is available to relevant local retrieval immediately. When sync is enabled, the worker pushes the commit even if the batch is still waiting for more evidence. Other devices see the evidence after sync. The parent publishes reviewed changes later.

If the reply is lost, retry with the same session, request ID and exact evidence. A warning that the worker could not start means the evidence is already saved. Submitting or retrieving can wake a stopped worker with unfinished work. Opening the MCP connection alone leaves it idle.

If a push fails, the next worker wake or regular sync can deliver the commit. A blocked push or repeated failure prompts a warning on a later submission or retrieval. The server suppresses unchanged background warnings. Use `rightmemory status` to inspect failures and curation retry times.

Retrieval can wake the worker after a restart. With automatic maintenance
enabled, it can also wake the worker to check whether maintenance is due.
The worker checks sizes in the background and runs maintenance directly
when needed. Retrieval never asks for maintenance approval. See
[maintenance settings](../README.md#curation-execution-and-recovery).

Native assistant MCP also exposes `rightmemory_begin_curation` and `rightmemory_complete_curation` for the parent task. Update selects all three domains. Maintain can select all three or a single domain. Use `rightmemory_begin_curation_worker` to prepare each selected domain in the shared worktree. Record its result with `rightmemory_complete_curation_worker`, using the task ID, domain, and attempt returned by preparation. The parent reviews the combined result, commits any changes, and calls `rightmemory_complete_curation` to publish it.

`rightmemory_curation_status` reports readiness and existing tasks, and `rightmemory_withdraw_candidate` stops unclaimed work or excludes a processed submission from future history lookups. `rightmemory_count_curation_tokens` takes a domain and an optional task ID to measure retained text against the active root's maintenance limit. Updates have no token cap. Responses retain readiness and active-task notices for native delegation. After interruption, inspect the same task and retry its completion. An `effects_pending` notice requires completion recovery without another model turn.

Configured execution uses `rightmemory curate run` for the parent task.
CLI parents prefer `worker-begin` and `worker-complete` for built-in subagents
that can inherit their settings. They use `worker-run` for other domains.
Standalone parents use `run_curator`.

During an active Update, native curators can call
`rightmemory_search_past_candidates(task_id, need, limit=10, offset=0)` to
compare the batch with older observations beyond the recent examples supplied
automatically. To read a longer record, use its ID as `need` and pass
`next_offset` as `offset`. The same [history limits](../README.md#curation-execution-and-recovery)
apply to searches and ID lookups. Ordinary MCP exposes no history tool.

## Scope

The adapters use the same candidate store, domain cores, and curation lifecycle as the CLI. The CLI remains available for inspection, maintenance, task recovery, withdrawal, worker controls, and clients without MCP.

Ordinary curation leaves the user's Pursuit map unchanged. Explicit map requests use the human editor or `maintain-pursuit-map`; no additional MCP map-write tools are provided.

This command currently serves stdio only. RightMemory does not expose a Streamable HTTP MCP endpoint.

The assistant transport also exposes `rightmemory_assistant_sync_repair` with `begin`, `status`, `validate`, and `complete` actions over the same model-free repair service. Native repair notices are relayed to the host main agent for delegation; see [Assistant Execution](ASSISTANT_EXECUTION.md#sync-and-mcp).

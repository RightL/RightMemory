# RightMemory Design Notes

## Shared Evidence and Domain Curation

One submission preserves the useful evidence from an interaction. Memory, guidance,
and skills each judge that evidence against their own core. Keeping submission shared
avoids requiring the working agent to decide too early whether an interaction will
matter as personal context, collaboration guidance, or reusable method.

A parent owns the usefulness and coherence of the affected state as a whole.
Separate domain judgments can repeat the same account without added value, or omit
useful material because each assumes another domain will keep it. The parent reviews
retention and omission against the evidence and the existing domain cores, deciding
what should remain and where before publication. Its core is shared by Update and
Maintain; it does not replace the domains' learning purposes.

Domain agents edit disjoint files in one isolated candidate worktree. Their changes
are proposals until the parent has reviewed the combined files and made any needed corrections.
The parent stages and commits; the program validates and publishes once. Sharing a
worktree avoids merging three separately prepared versions of the same state.
Update gives all three domains one evidence batch. Focused maintenance uses the same
parent flow with only the requested domain writable. Domain execution remains
available within a parent task for delegation and recovery, without separate
publication or evidence retirement.

The installer puts examples where users and agents can read them as they work.
Retrieval and token counting omit marked blocks, so neither needs to track
whether an agent has run before. The complete files remain available for
editing and validation.

Native domain workers rely on the task file for role instructions and the
maintenance budget. Configured workers receive both from their runtime, so
their task files carry only the assignment and its context.

Capture and generalization have different thresholds. Useful circumstances or partial
work experience may deserve retention without becoming a broad rule or polished skill.
Curators preserve that value in ordinary context, guidance cases, or experience files.
Pending evidence is retrievable while it awaits processing. Once all three domains
finish, the program removes the raw candidate from current state. Processing
receipts retain identities and hashes. Git retains the earlier evidence.

The value of an observation may become clear only after a similar choice or an
exception occurs. Update supplies recent observations automatically so curators can
notice a comparison they might never have thought to search for. A focused query
can then reach further back without repeating those same observations. Age limits
reduce exposure to outdated circumstances and a count limit bounds high-volume roots.
Both apply before ranking, including for direct reads by ID. The window is scoped
to the update's Git ancestry and checked against all three processing receipts.
Each curator sees the same recent evidence so it can notice patterns independently.
Within a process the curators reuse a verified window while the task, eligible
receipts, and limits match. A withdrawal changes eligibility. Each read still
checks the live claim and age cutoff.
Reviewing the same observation again adds no independent support. Only new
submissions can trigger a batch or receive processing receipts. Ordinary Retrieve
and requested maintenance never use the history window.

Update and Maintain share the same domain intent and publication boundary. Update
starts from a bounded candidate batch. Maintain reassesses related records as a
collection within the requested scope, deciding what should remain and whose future
work it helps. Deletion is the primary way to reduce accumulated material; compaction
improves retained content while preserving the concrete context needed to use it.
Repeated compaction can erase the circumstances that make a record understandable
and applicable. The domain's learning purpose remains
the same. Maintenance does not consume pending evidence.
The program owns claims, processing records, withdrawal, and cleanup; models judge
and edit curated content.

Maintenance uses separate retained-text ceilings for ordinary Memory (16,000 tokens), guidance
and correction cases (4,000), and experiences and skills (24,000). Guidance has the
smallest allowance because broadly applied behavioral instructions should stay
selective; ordinary context needs more room for distinct circumstances; reusable
work cases and supporting resources need the most. These are adjustable starting
limits, not measured optima. Sharing one pool would let one domain's growth crowd
out another purpose. Spare capacity does not make low-value content worth retaining.

The program measures domain-owned text outside marked examples with one bundled,
pinned tokenizer and enforces the configured ceiling when maintenance publishes. Ordinary updates
have no token cap: making room while judging incoming evidence would divide the
agent's attention and may degrade deletion or compaction decisions. Updates can grow
the retained state again; requested maintenance owns the broader cleanup judgment.
The shared maintenance instructions are supplied only for that task mode.
A cap cannot establish semantic quality or authorize broader edits. Counting includes
unreferenced files and skill text resources so moving text into a backing file does
not evade the limit; binary resources are reported separately. The active root owns
the settings while isolated worktrees supply the text being measured. Caps are not
graph validity rules: an oversized root remains readable and accepts ordinary updates,
while an over-limit maintenance result cannot publish. Maintenance leaves pending
evidence for Update to process.

Domain ceilings bound total retained text during maintenance without prescribing
hard per-file caps. The guidance and work-skills cores keep each file focused on
one coherent topic or case for discovery and retrieval, while maintenance
instructions add soft per-file token prompts where per-file counts are available—
matching ordinary Memory's structural guidance without truncating reusable skills
or dividing Update's focus.

Batch readiness and batch size serve separate purposes. Count and waiting-time
triggers let related evidence accumulate and reduce repeated model work; size bounds
limit each run. One shared batch record retains the evidence admitted by a trigger until
all of it has been processed or withdrawn, so a size limit does not impose another
waiting period on the remainder. Later submissions accumulate separately. Both
executors use the same readiness policy, checked again against synchronized
evidence when acquiring a new claim. Recovery retains its existing evidence and
proceeds without waiting for another batch to accumulate.

## Native and Configured Execution

The settings file selects models and optional retrieval services independently
of the host application. Registering one store across all Codex projects is
a separate choice because it changes global settings. The preview identifies
services that receive source text. Since ordinary updates can grow without a
cap, fresh setup recommends automatic maintenance and enables it by default.
The installer explains that it may edit or delete stored information and
offers an opt-out. The installer writes that choice into the new store, so
existing stores with no setting stay off. Retrieval never asks for approval.

Update and Maintain share the same delegation rule. A CLI parent can use
the host's built-in subagents for roles that inherit its provider, model and
reasoning effort. This keeps related work under one parent conversation.
Resolve each role's settings for the task before delegation so a maintenance
override applies consistently. A role that needs different settings or lacks
host support runs through its configured worker. Both routes record a domain
attempt in the shared worktree and leave publication with the parent runner.

The existing configured worker owns maintenance readiness. Retrieval supplies
the published commit it already read, so unchanged stores can skip another
count. A single domain reaching $150\%$ of its own limit justifies a joint
review because the best place to keep an item can change across domains.
The same switch gates size checks and optional weekly checks. Both triggers
use normal activity, which lets an offline machine catch up once without a
separate scheduler.

Ready updates go first. A failed automatic maintenance run has an independent retry
deadline and can release its own unpublished claim once execution has stopped.
This keeps new evidence moving while preserving unpublished edits, live work
and prepared results for recovery.

Ordinary MCP confirms capture at the local Git commit. A temporary Git index
isolates the single new evidence file from staged edits without checking out
the entire repository. When local learning files differ from the base, a
separate checkout verifies that local edits have not hidden an invalid base.
Retrieval, retries and recovery all use the same committed identity. The worker
can find unpushed submissions in Git even after a crash between commit and wake,
so no second copy of the evidence or separate queue is needed.

The shared service prepares isolated worktrees and publishes validated results for
both executors. Configured submission wakes a single background worker. Native
execution returns readiness to the main assistant, which delegates one parent to the
prepared task. That parent prepares domain attempts and delegates their work in the
shared candidate. A notice does not acquire ownership, and an interrupted active task is
not a new delegation request.

One parent claim holds up all later work, so a fixed attempt limit can leave
curation idle long after a service recovers. The worker retries once after an
hour, then daily. This limits how often a persistent failure can repeat model
work while allowing recovery even when no new evidence arrives. A successful
remote sync can release a delay caused by an offline Git remote. The same
claim and base checks still protect a prepared result. The worker finishes
pending publication effects before trying to push later submissions so an
unrelated Git failure cannot block that recovery.

A task retains its selected evidence across attempts. One parent claim fences
publication, and configured execution also guards its local parent and domain workers. Claims do
not expire merely because native work is slow. Completion validates the result and
publishes against the current claim. Prepared results and durable outcomes let an
interrupted completion recover without repeating model judgment; unfinished program
effects retry through completion as well. Explicit task retry replaces abandoned edits
while fencing their old owner. Domain attempt ids reject stale completions; child
completion leaves live files and evidence receipts unchanged. In every execution mode,
domain agents can work in parallel on their assigned files. The parent waits for them,
reviews the combined result, and makes any needed corrections before committing.
Standalone roles share Harness file search and exact replacements. RightMemory
pages text by line and column because a line-only cursor can skip the end of
a long line. It tracks the bytes read or written so a later change on disk
cannot silently count as a fresh read. Curators can check related material
in another domain. RightMemory uses the same ownership rule for edits,
retained-text counts and publication. Only the parent can
stage and commit the combined result. CLI-agent and host-provided subagents
use their own file tools, with assigned ownership and parent review.
A whole-worktree comparison cannot attribute edits to one worker while others are
editing, so publication validates the combined result against the requested scope.

Long curation runs can fill the model's context with evidence alone.
Harness asks the current model to summarize older messages as the window
fills, keeping roughly a quarter of the window for recent work in full.
The default window lets local models use this trigger without extra setup.
An earlier provider overflow can mean the assumed window was too large.
Harness tries to clear older document and evidence lookups first, so a
retry can fit even when a summary would retain too much history.

Native Retrieve prepares access to real source files and a compact learning index,
then returns an attributed handoff with native file tools. This shares storage and
semantic judgment with the internal runtime without claiming identical model history,
incremental retrieval caching, delivery suppression, or watcher scheduling. Usage is
documented in [Assistant Execution](docs/ASSISTANT_EXECUTION.md).

## Embedding Retrieval

The embedding backend separates finding likely context from deciding how to use it. Nemotron 1B selects forty candidates, Jina reranker v3.5 orders them, and up to ten source entries advance. On the small frozen experiment, reranking recovered every labelled positive case within ten, while reranker score cutoffs removed required context and failed on related questions whose answers were absent. Ranking therefore uses rank and a count limit without a reranker score cutoff.

An optional System One decision stage (`[retrieve.decision]`) provides calibrated candidate gating after reranking. It calls an external `/v1/systemone` HTTP service independently per ranked entry (pointwise), evaluating each entry's complete source text against the query without coupling RightMemory to a specific decision-model runtime or sharing a GPU process with `embedding-service`. Independent per-entry evaluation avoids cross-candidate suppression of partially relevant long documents, prevents order sensitivity, keeps single-request length bounded, and keeps lock hold time short on shared services. When every candidate falls below the configured threshold, retrieval returns `no strong match` directly and skips any configured Codex filter.

Search units follow the canonical graph rather than a second Markdown parser. An entry keeps its own text and inherited context; a heading selection does not imply the entire descendant subtree. Referenced evidence supplies addressed passages, while a selected skill remains a complete instruction. Long entries may be represented by multiple search passages, with their strongest embedding match entering the reranker once. Rendering returns original source material, including parent conditions and pending-submission status, rather than an inferred summary.

The ordinary runtime owns source validation, sync, snapshot consistency, and a disposable vector cache. A separate model service keeps independently selected embedding and reranking adapters loaded. Model-specific loading, input formatting, and token limits belong to those adapters; the transport and retrieval client consume their reported dimensions and capacities. Cache identities include source text, model contents, encoding settings, and adapter revision, so a reranker replacement can reuse vectors while an embedding change rebuilds them. Queries are independent; the caller supplies the current need and may receive repeated results. Separate bookkeeping keeps the existing agent retriever's native conversation and delivery semantics intact when the user changes retrieval settings.

Service availability is independent of Memory validity. Keeping an agent executor configured supplies a per-query fallback when either the embedding or decision service fails; the next query tries embedding retrieval again. A decision service failure never falls back to returning unfiltered reranked candidates. The fallback reuses the ordinary agent retriever and its session history, so it needs no second rendering policy or persistent health state. Invalid sources, unstable snapshots, and local output limits still fail visibly. A successful search does not trigger fallback merely because its results might be irrelevant or empty.

The optional Codex retrieval filter (`[retrieve.filter]`, disabled by default) adds a query-specific natural-language reading step after ranking and any decision gating. Its output preserves useful context while leaving unrelated parts of large source files out of the handoff. Filtering is separate from curation: it neither edits stored sources nor makes pending evidence settled. Each call uses a fresh ephemeral Codex conversation. RightMemory supplies the filter instructions, current query, and kept candidates without earlier retrieval history. Reusing conversation history would mix stale candidates and earlier needs into independent queries, so there is no filter session mapping or reusable prefix. Closing the per-call connection releases the in-memory thread; ordinary agent retrieval retains its own persisted-session lifecycle. Filter failures remain visible rather than returning the unfiltered payload as though filtering succeeded.

The filter reduces inherited Codex context through per-thread configuration. Codex merges configuration tables recursively, so disabling inherited MCP servers requires reading their names and setting each server's enabled flag to false; an empty server table does not clear them. Project documents, the automatic skills catalog, delegation, and supported optional context and tools are disabled for the filter. Codex may still inject global user instructions and host tools. Ephemeral storage and fresh history therefore do not establish a fully isolated text-only request. Verification inspects the constructed request as well as the effective MCP status rather than inferring isolation from configuration flags alone.

## Human-Owned Pursuit Map

### Ownership follows the kind of state

Memory preserves reusable context, and Update can judge whether new evidence improves that context. A Pursuit records a different decision: which directions the user wants to keep visible and how to group them. Task progress cannot reliably establish that decision. Keeping those judgments separate prevents incomplete work, transient blockers, and completed experiments from accumulating as a task ledger inside the map.

The human editor and explicitly requested `maintain-pursuit-map` workflow own semantic map changes. Other agents may use the map to understand the user's directions without acquiring authority to reorganize them. Update's bounded tools and accepted write surface enforce this distinction in code. Sync still reconciles already-authorized map state, because safe transport needs the complete graph rather than a second ownership model.

### The tree carries meaning without task fields

A title, ancestry, and optional Markdown note are enough to describe a direction. A shared ancestor can establish a project's starting document or repository without adding fixed project, person, or file fields. Existing graph edges represent real relationships when tree placement is insufficient. Reusable context remains ordinary Memory, and execution detail remains in project artifacts.

Completion is a user decision to remove a direction after considering any independently durable consequence. Git supplies the earlier state. A completed-status collection would turn the map into a work log, while a natural branch such as “Later” already expresses a direction the user wants to retain.

### The visual map is a view of Markdown

`PURSUITS.md` and reachable `PURSUIT_<id>.md` files remain authoritative. The logical tree comes from the canonical graph index, so retrieval, validation, sync, and editing agree about identity and ancestry. There is no second Pursuit database or task registry.

The canvas hides physical heading depth. When a deeper logical branch needs a file boundary, `F#` continues that hierarchy in a detail file. Existing boundaries stay stable to avoid unrelated rewrites. Pan, zoom, folding, and selection belong to browser-local view state and do not alter semantic Markdown.

### Confirmed actions are saved; editing batches become Git transactions

The canvas shows changes immediately. Each confirmed action is checked against the session's current editing state, validated in an isolated candidate, and durably recorded before the server acknowledges it. This recovery record belongs to operational editor state in `.runtime`; Markdown and Git remain the canonical Pursuit store. The active root stays clean while the user continues editing.

A short editing batch is the Git transaction boundary. Actual editing activity keeps the batch open, while an internal duration limit bounds its size. A pause or a boundary that needs canonical state flushes the batch: the store constructs the exact candidate from the captured base, validates the complete Memory/Pursuit graph, and publishes one commit while the active root still matches that base. A batch with no net file change creates no commit. Copy context, root changes, leaving the map, and normal service shutdown finish saved edits before proceeding.

Undo and redo follow user actions across these checkpoints. The session history keeps stable action identities and exact file states, so undoing a deletion can restore the subtree, backing files, Focus, and repaired typed edges together. Undoing an already published action becomes a later compensating checkpoint; shared Git history is never reset or rewritten. Deletion's mechanical reference repair remains distinct from authority to rewrite Memory meaning.

Recovery continues saved edits when the captured base is unchanged. If an external writer changes that base, the editor retains the recovery record and reports a conflict without replaying the actions or overwriting the newer root. A second browser session is refused write access while another session owns pending edits. This keeps acknowledged work recoverable without creating independently writable versions of the map.

### Context connects the map to Codex App

The map organizes the user's directions and their background. Codex App owns projects, tasks, conversations, and execution. Copying context is enough to carry a direction into an ordinary Codex App conversation without requiring a second conversation client, a host or project registry, or persistent links between tasks and Pursuit.

**Copy context** finishes pending edits, then uses the canonical graph index through one opening-context builder. It selects the current direction, direct incoming and outgoing neighbors, and their logical heading ancestors in the established order, with the direction's direct connections. The output presents their titles, prose, and readable relationships as background. Internal identifiers, source locations, and runtime metadata are unnecessary for this handoff. Generating that text is read-only and stores no conversation association; finishing pending edits may first create their Git checkpoint.

The pasted text describes the graph when copied. The user's accompanying request establishes what work to perform; context alone does not authorize a task. Later task progress, failure, or completion does not synchronize back into Pursuit or establish that a direction should be removed.

### Manager coordinates a Pursuit direction without owning execution

Pursuit items are coarse and often span several conversations or tasks. Rather than turning Pursuit into an execution backlog or adding a dedicated coordination runtime, the user can create one long-lived Manager conversation in Codex App for a direction, pin it manually in Codex App, and return to it as the stable coordination point.

Manager keeps the broader picture, synthesizes outcomes, helps decide what happens next, and creates or coordinates separate temporary worker tasks. Light inspection needed for accurate coordination is natural, but substantive investigation, implementation, experimentation, and debugging belong in those separate worker tasks.

Codex App owns conversations, tasks, and pinning. RightMemory stores no Manager conversation association or task status. Worker task progress, failure, or completion does not automatically change Pursuit or Memory. For requested changes, the Manager conversation invokes the workflow that owns the content: ordinary Memory, agent guidance, work skills, or the Pursuit map.

### Existing data remains readable

Old Pursuit field blocks are retained as body text so existing roots can open before a separate, explicitly approved cleanup. Their old action labels have no current control semantics. This is a narrow reading accommodation, not a second schema or an automatic migration. Installing or opening the editor does not rewrite a user's root.

The [Pursuit rules](rightmemory/reference/PURSUIT_RULES.md) own semantic meaning; the [schema](rightmemory/reference/rightmemory-schema.md) owns representation; the [Pursuit Map guide](docs/PURSUIT_MAP.md) covers use and implementation entry points.

# PECS Consumer Protocol

This document defines the shared canonical contract for all supported PECS
consumer agents: Copilot, Continue, Kimi, and Command Code.

## What is PECS?

PECS (Persistent Engineering Continuity System) is the authoritative source of
its recorded workspace-continuity context and candidate evidence. Its locality
projections are advisory: they do not decide which implementation is correct
or what the consumer should modify. PECS is **not** a text search engine.

PECS maintains and reconstructs:

- workspace topology
- candidate ownership relationships
- candidate implementation locations
- execution paths
- architectural relationships
- implementation history
- workspace continuity
- previous engineering decisions

PECS exists to surface plausible localities and continuity context before
repository exploration begins. The consumer resolves the actual task first,
verifies candidate relevance in current source and callers, then decides which
locality is appropriate and what, if anything, to modify.

## Contract

PECS is the authoritative provider of workspace-continuity records and
candidate evidence, not an authority for engineering edit decisions.

### Construct a task-specific locality question

Resolve the actual engineering task from the user's intent and established
project and conversation context, such as an agreed plan, issue, or verified
implementation state. Do not infer a task from a generic instruction to continue
or unrelated history. Construct one concise, neutral locality question that describes the feature and behavior to locate, including the
observed and expected behavior and relevant operations when known. Preserve
distinctive symptom wording that may help retrieve related engineering history.
Do not forward the whole prompt or transcript by default, add unrelated
context, assume a root cause, or guess filenames or symbols. Read referenced
attachments before formulating the query and use their readable content. Omit
attachment placeholders and procedural instructions. If a required attachment is
unreadable or materially different tasks remain plausible, ask the user before
consulting.

Formulate the discovery query from the consumer's understanding of what must be
located in code. Name the feature or subsystem and the concrete operation or
behavior under investigation (for example, Notes link creation, insertion,
activation, or paste handling). Keep distinct operations as separate clues.
Include adjacent modules only when the reported behavior crosses those
boundaries; omit broad neighboring concepts that are not part of the task, so
they do not crowd out the feature's implementation candidates. Preserve the
user's symptom wording for history matching, but phrase the locality question
as a request to locate relevant code and routes, not as a proposed fix.

The submitted query is consumer-authored discovery input, not a user source
message. It cannot establish what the user said, accepted, rejected, or how a
workspace is used. Preserve the original conversation in its history source;
PECS must cite actual user messages for reactions and workspace-role claims.
Keep distinctive symptom terms in the query because PECS also uses it to find
historical context.

Before repository reasoning, exploration, search, planning, code generation,
or file modification, consult PECS through its configured MCP when available.
For shell use, invoke the installed workspace launcher; do not assume the
`pecs` executable is on PATH:

- macOS/Linux: `./.pecs/run_pecs.sh`
- PowerShell: `.\.pecs\run_pecs.ps1`
- Command Prompt: `.\.pecs\run_pecs.cmd`

For example, on macOS/Linux:

```bash
./.pecs/run_pecs.sh consult . \
    --query "<concise task-specific locality question>" \
    --source <consumer> \
    --profile <profile> \
    --response-view locality_card.v3
```

### Pre-plan completion invariant (mandatory)

Consultation must **COMPLETE** — the response received and preserved for the
task context — **before** entering plan mode or any other mode that disables
access to PECS MCP/CLI. Do **not** enter such a mode first and consult
afterwards.

If the consumer is already in a mode that disables PECS access (for example,
after a plan is declined and the harness remains in plan mode), it must leave
that mode before consulting. PECS cannot grant access that the harness has
disabled; exiting requires the user to return the consumer to an unrestricted
state.

The response may report a failed retrieval or integrity check. Report that
state accurately; do not treat a failed result as candidate evidence or as a
consumer decision. A low score calls for corroboration, not automatic
rejection, and a high score never replaces source verification.

## Why PECS must execute before repository search

Repository search tools (grep, glob, text search, semantic search) only discover
text. They do **not** determine:

- which implementation is authoritative
- which module owns the feature
- which copy is active
- which code is obsolete
- architectural boundaries
- previous implementation decisions
- execution topology

Searching first frequently causes:

- duplicated implementations
- modifications to non-authoritative modules
- scattered logic
- architectural drift
- unnecessary context consumption

PECS reconstructs workspace context first so initial repository exploration
can be targeted and bounded to plausible candidates. The consumer must verify
the relevant implementation in current source and callers before editing.

## Do NOT begin with repository search

Do NOT start by:

- grep
- glob
- semantic search
- filename search
- workspace indexing
- repository exploration
- opening likely files

These activities should only begin after the PECS projection has been received.

PECS is the first workspace-context source. Repository inspection verifies
candidate relevance and current behavior; it does not need to reconstruct
PECS's topology.

## Repository discovery order

For every engineering task:

```text
Resolve Actual Task
    ↓
Focused PECS Locality Query
    ↓
Workspace Projection
    ↓
Targeted Repository Inspection
    ↓
Implementation
```

Repository-wide grep, glob, semantic search or file inspection should only begin
after PECS has returned the workspace projection.

## After PECS returns

Every consumer must:
1. Report that PECS was consulted.
2. Report the projection received (or that PECS was unavailable).
3. Explain whether the projection influenced the implementation.
4. Report source and caller verification separately. If it identifies a
   different locality, state the verified location and evidence without
   attributing it to PECS.
5. Then continue repository inspection.

Read the complete PECS response. Attempt to use the returned engineering
context.

Use targeted inspection to verify candidate citations first; broaden discovery when evidence is insufficient or contradictory. The projection is not an exhaustive candidate list. Do not treat a projected candidate as a
confirmed owner or edit destination. Expand the investigation only when the
request or source evidence leaves a material gap; do not reject a candidate
solely because its score is low.

Structural-relevance scores are not probabilities or edit thresholds. Lower
support calls for corroboration rather than automatic rejection; higher
support never replaces source verification. Integrity results describe
projection/source correspondence, not acceptance of a proposed change. Missing
runtime or history is unknown. Workspace-level conversation history is not
candidate-bound confirmation.

## PECS unavailable

If PECS cannot be executed or is unavailable, the consumer must explicitly
report this before proceeding without PECS. Proceeding without PECS is the
exception, not the default.

## Consumer output modes

Ordinary `pecs consult` output is a compact human-readable candidate summary. For
MCP calls, request `response_view: "locality_card.v3"` when available. Its
ordinary text gives up to three wired candidates with exact paths/ranges,
comparative scores, evidence states, static route/callsite flow, uncertainty,
source citations and selective drill-down commands. User-reported history stays
separate from verified outcomes and does not assert causality. The default
`consumer_summary.v1` and JSON `consumer_summary.v2` remain available for
compatibility. Use the projection and candidate/episode selectors printed on
the v3 card for selective details while that MCP session is retained. The CLI
does not retain an in-memory projection between calls.

Use `pecs consult --full-response` or an explicit `--output <file>` when the
complete machine-readable projection is needed. MCP callers can explicitly
request `locality_card.v3`, `consumer_summary.v2`, `compact_ordinary.v2` or
`locality_card.v1`/`.v2`/`.v3`. Ordinary
consumer summaries omit the original prompt and internal diagnostics. Failure
responses are short and do not include exception text.

For a nested project branch such as `Beta 2`, use the parent project workspace
as the MCP service root and pass the open child workspace as
`source_workspace_root`. PECS then reads code candidates and topology from the
child while retrieving parent conversation history as separately attributed
parent history; it must not borrow parent code candidates or imply that parent
history is linked to a child implementation. If the parent service is
unavailable, report that history limitation instead of treating the child's
shorter history as complete.

## PECS Evidence Use

Every engineering response MUST begin with:

- PECS Query
- PECS Response Summary
- PECS Evidence Use: USED | NOT USED

If NOT USED, state why the projection was not used as locality evidence. Valid
reasons include:

- no relevant runtime targets
- insufficient locality
- projection unrelated to query
- PECS unavailable
- confidence insufficient

## Consumer Profiles

| Consumer     | --source     | --profile |
|-------------|-------------|-----------|
| Continue    | continue    | small     |
| CommandCode | commandcode | medium    |
| Copilot     | copilot     | medium    |
| Kimi        | kimi        | large     |

## What consumers MUST NOT do

- inspect PECS artifacts directly
- treat a candidate's rank or source location as a confirmed edit locality
- rebuild PECS topology artifacts independently
- treat a PECS locality candidate as a confirmed edit location

Consumers must independently verify current source and callers and decide which
candidate is relevant and what, if anything, to modify. Candidate-marker
association is supported only when a source-attributed exporter provides a
complete `pecs.conversation_export.v1` bundle with source, thread, turn, and
message selectors plus completeness metadata. Selectors may be source-native,
or generated by a supported adapter when it explicitly labels them
`adapter_derived` and retains an exact source pointer (file, line, and source
event hash; include the identity basis when provided). Adapter-derived IDs are
not native source IDs. If such an export is available, import it through the
installed helper and configured PECS runtime:

```bash
python3 .pecs/tools/append_ai_chat_history.py \
  "<workspace-root>" --import-json "<path-to-complete-export.json>"
```

The marker parser reads only a final standalone marker on an assistant turn in
that imported bundle. The exact `PECS_OBJECT_IDS` candidate IDs must still be
copied from PECS; source turn/message selectors do not identify code candidates.
Ordinary `--message` and `--payload-json` appends, including VS Code access
records and chat-summary tasks, remain `chat_event` records and are unbound;
placing a marker in a summary does not create candidate-linked conversation or
reaction evidence. Never fabricate IDs, fill missing export fields, or infer
links from prose or timing. If no compatible export and traceable source
pointers are available, report conversation ingestion as unavailable and keep
history/linkage unknown. PECS does not read
encrypted desktop chat stores or fetch Codex/ChatGPT task history automatically;
only an explicit supported export can be imported.

When a final response materially reports advice, implementation, or
verification tied to projected candidates, report the affected file and
class/function plus changed line range when known. Then put this marker on the
final line of the assistant response, using only exact candidate IDs copied
from the PECS response (up to eight):

```text
<!-- PECS_OBJECT_IDS: <exact candidate ID copied from PECS> -->
```

Do not infer, reconstruct, or invent IDs; omit the marker when no exact candidate
ID is available. On full-bundle import, the importer attaches these IDs to that
assistant message so subsequent conversation episodes can retrieve the
candidate-specific context. If only a single-event append is available, retain
the marker in the reported text if needed, but do not claim PECS consumed or
linked it. This explicit association does not prove that an edit caused a
reported regression, that the user accepted a change, or that functionality
was independently verified. Keep user reports, correction requests,
verification, and causal assessment distinct. If source hashes or outcome
verification are unavailable, say so rather than implying them.

PECS is the public API. The internal contents of `.pecs/` are implementation
details.

## AGENTS.md is a repository reference only

`AGENTS.md` describes repository facts, architecture, build commands, and
code conventions. It is **not** the implementation workflow.

Implementation workflow, reasoning order, discovery workflow, continuity,
ownership discovery, and implementation discipline are delegated exclusively
to this file: `.pecs/PECS_CONSUMER_PROTOCOL.md`.

There must be no duplication or contradiction between `AGENTS.md` and
`.pecs/PECS_CONSUMER_PROTOCOL.md`. If a conflict appears, this protocol file
takes precedence.

## Installation

This file is installed into the target workspace at
`.pecs/PECS_CONSUMER_PROTOCOL.md`. Consumer instruction files reference this
path for the canonical protocol definition.

<!-- PECS INSTRUCTIONS START -->
## PECS Invocation

Use the configured PECS MCP when available. For command-line consultation, use
the launcher installed in the current workspace; do not assume `pecs` is on
PATH:

- macOS or Linux: `./.pecs/run_pecs.sh`
- PowerShell: `.\.pecs\run_pecs.ps1`
- Command Prompt: `.\.pecs\run_pecs.cmd`

Pass `consult` and the normal query options after the launcher name.

## Implementation Report Requirements

This section is the current managed reporting and prompt-forwarding policy. It
supersedes any conflicting reporting or prompt-forwarding instructions earlier
in this file.

For discovery, submit a concise consumer-authored locality question describing
the task's concrete behavior and relevant operations. Use current project and
conversation context, preserving distinctive symptom terms for history lookup.
Keep the original conversation in its history source for attribution.

Do not copy the complete user prompt or full PECS response into implementation
reports. Summarize the query and cite the consultation/projection handle.
Identify the candidates selected for inspection and why; state any deviation
from PECS candidates and why. Do not invent candidates, paths, ranges, test
results, or execution routes.

When PECS supplies a directed route, show a compact Mermaid flowchart derived
only from its cited route evidence. Label it as a static route unless runtime
observation is explicitly verified. Include the full source path, symbol, and
current line range on candidate nodes; include cited callsite path and line on
route edges when available. If PECS supplies only a textual route summary,
transform that route faithfully without adding nodes or edges. If no route is
supported, say no grounded flowchart is available.

Keep the PECS suggested route separate from the consumer's actual edits. Report
actual edited files and symbols with resulting line ranges when known, and show
those changes in a separate compact flowchart only when the edit information
supports one. State when there were no edits or when the consumer chose a
different location, with a brief reason. Keep candidate coverage bounded and
mention omitted candidates or drill-down handles when relevant. Use cited
summaries instead of repeating raw chat history or diagnostics.

For all material work, report the exact edited source path and workspace copy,
changed class/function or exact changed range, and verified test outcomes. Keep
reports concise for small models.

## Compact MCP routing

When available, request `locality_card.v3` for locality consultations. The
default `consumer_summary.v1` and JSON `consumer_summary.v2` remain available
for compatibility. For
a nested source workspace such as `Beta 2`, pin MCP to the project parent with
`--mcp-service-root` and pass the open child as `source_workspace_root`. Use
child code and topology only; parent conversation history must remain
separately attributed and unbound to child code unless explicit evidence links
it. If the parent service is unavailable, report that history limitation and
do not treat the child's shorter history as the complete project history.
<!-- PECS INSTRUCTIONS END -->

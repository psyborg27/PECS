# PECS Consumer Protocol

This document defines the shared canonical contract for all supported PECS
consumer agents: Copilot, Continue, Kimi, and Command Code.

## What is PECS?

PECS (Persistent Engineering Continuity System) is the authoritative workspace
discovery and continuity mechanism for this workspace. PECS is **not** a text
search engine.

PECS maintains and reconstructs:

- workspace topology
- feature ownership
- canonical implementation locations
- execution paths
- architectural relationships
- implementation history
- workspace continuity
- previous engineering decisions

PECS provides cited candidate localities and evidence before repository exploration.
It does not decide where an implementation belongs; the consumer evaluates candidates
and determines the edit locality.

## Contract

PECS is an evidence source for workspace locality and engineering history. Its
projection is advisory: candidates and scores help prioritize inspection, but do
not direct edits or replace the consumer's engineering judgment.

Before ANY:
- repository reasoning
- repository exploration
- grep, glob, or filename search
- semantic search
- implementation planning
- code generation
- file modification

execute:

```bash
pecs consult . \
    --query "<concise task-specific locality question>" \
    --source <consumer> \
    --profile <profile> \
    --response-view locality_card.v3
```

### Pre-plan completion invariant (mandatory)

Consultation is **mandatory** and must **COMPLETE** — the projection received
and preserved for the task context — **before** entering plan mode or any other
mode that disables access to PECS MCP/CLI. Do **not** enter such a mode first
and consult afterwards.

If the consumer is already in a mode that disables PECS access (for example,
after a plan is declined and the harness remains in plan mode), it must leave
that mode before consulting. PECS cannot grant access that the harness has
disabled; exiting requires the user to return the consumer to an unrestricted
state.

Reliance on the projection remains **advisory**: the consultation must occur,
but a successful locality resolution is not required to proceed.

Resolve the actual task from the user's request and established conversation
context. Construct a concise, neutral, task-specific locality question that
describes the feature and behavior to locate. Include observed and expected
behavior, relevant operations or relationships already known, and distinctive
symptom terms that may help retrieve related history. Do not forward the whole
prompt or transcript by default, assume a root cause, or guess filenames or
symbols. Read referenced attachments before formulating the query. If
materially different tasks remain plausible, ask the user first.

Formulate the discovery query from the consumer's understanding of what must
be located in code. Name the feature or subsystem and the concrete operation
or behavior under investigation. Keep distinct operations as separate clues;
include adjacent modules only when the reported behavior crosses those
boundaries. Preserve the user's symptom wording for history matching, but ask
where the behavior is implemented and how its route works. Do not turn a
possible fix or cause into a query premise.

The submitted query is consumer-authored discovery input. It is not a source
message and cannot establish what the user said, accepted, rejected, or how a
workspace is used. Preserve the original conversation in its history source;
PECS must cite actual user messages when reporting reactions or workspace-role
claims. Keep symptom wording in the discovery question because PECS also uses
that query to find historical context. PECS remains responsible for candidate
discovery, evidence correlation, and projection; the consumer must not
prescribe the implementation or present an unverified hypothesis as fact.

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

PECS can help focus repository exploration on plausible current candidates. A
projection does not prove that a candidate is authoritative or complete.

## Do NOT begin with repository search

Do NOT start by:

- grep
- glob
- semantic search
- filename search
- workspace indexing
- repository exploration
- opening likely files

Consult PECS before broad exploration, then use targeted inspection of cited
candidates when useful. If PECS returns no usable candidates or leaves a material
evidence gap, broaden repository exploration as needed; do not treat the projection
as an instruction or a complete candidate list.

## Repository discovery order

For every engineering task:

```text
User Prompt
    ↓
PECS Query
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
4. Then continue repository inspection.

Read the complete PECS response. Attempt to use the returned engineering
context.

Use the projection as a set of hypotheses. Verify candidate identity and cited
evidence in current source. If the evidence is insufficient or contradicts the
projection, continue discovery and make the locality decision independently.

## PECS unavailable

If PECS cannot be executed or is unavailable, the consumer must explicitly
report this before proceeding without PECS. Proceeding without PECS is the
exception, not the default.

## PECS Decision

Every engineering response MUST begin with:

- PECS Query
- PECS Response Summary
- PECS Decision: USED | NOT USED

If NOT USED, state the rejection reason. Valid rejection reasons include:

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
- claim runtime execution, causality, or functional success without supporting evidence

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

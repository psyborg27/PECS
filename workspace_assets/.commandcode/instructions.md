# CommandCode — PECS Consumer Guidance

This file is managed by PECS. Everything between the markers below is
regenerated on upgrade. Content outside the markers is preserved.

<!-- PECS INSTRUCTIONS START -->

## Mandatory PECS-First Workflow

PECS is the authoritative provider of workspace-continuity records and
candidate evidence. It can reconstruct workspace topology, feature
relationships, execution paths, and prior engineering decisions, but its
locality recommendations are advisory, not confirmed ownership or edit
decisions. PECS is **not** a text search engine.

## Resolve the Task and Construct a Focused Query

Resolve the actual engineering task from the current conversation and
already-established context, such as an agreed plan, issue, or verified
implementation state. Do not infer a task from a generic request to continue
or unrelated history. If materially different tasks remain plausible, ask the
user before consulting.

Construct a concise locality question from substantiated task facts: objective
or defect, observed and expected behavior, relevant subsystem, and any
already-verified anchors or relationships. Do not forward the entire prompt or
transcript, procedural requirements, or unrelated context. If a request refers
to an attachment, read its actual content; never forward an attachment
placeholder. Ask the user if needed attachment content is unavailable.

The query is consumer input that helps locate candidate context; it does not
delegate task interpretation or engineering decisions to PECS.

Before ANY:
- repository reasoning
- repository exploration
- grep, glob, or filename search
- semantic search
- implementation planning
- code generation
- file modification

execute:

    ./.pecs/run_pecs.sh consult . \
        --query "<concise task-specific locality question>" \
        --source commandcode \
        --profile medium \
        --response-view locality_card.v3

### Pre-plan completion invariant (mandatory)

The PECS consultation must **COMPLETE** — response received and preserved for
the task — **before** entering plan mode or any other mode that disables access
to PECS MCP/CLI. Do **not** enter such a mode first and consult afterwards. If
already in such a mode (for example after a plan is declined), leave it before
consulting; PECS cannot grant access the harness has disabled. Reliance on the
projection remains advisory.

## Discovery Order

For every engineering task:

    User Prompt
        ↓
    PECS Query
        ↓
    Workspace Projection
        ↓
    Targeted Repository Inspection
        ↓
    Implementation

Do **not** reorder these steps. Do not start inspection before projection.

## Do NOT Begin with Repository Search

Do NOT start by:

- grep
- glob
- semantic search
- filename search
- workspace indexing
- repository exploration
- opening likely files

These activities must only begin after the PECS projection has been received.

**WHY search-first causes problems**: Repository search tools (grep, glob,
text search) discover text, not architecture. They cannot determine:

- which implementation is authoritative
- which module owns the feature
- which copy is active and which is obsolete
- architectural boundaries or execution topology
- prior implementation decisions

Searching first frequently causes:

- duplicated implementations
- modifications to non-authoritative modules
- scattered logic across the codebase
- architectural drift
- unnecessary context consumption

PECS is the first workspace-context source. Its candidates bound initial
inspection; current source and relevant callers are still required to verify
which locality matters to the request and what, if anything, to modify.

## After PECS Returns

Every engineering response MUST begin with:

- **PECS Query**: the exact query submitted
- **PECS Response Summary**: what the projection contained
- **PECS Evidence Use**: `USED` or `NOT USED`

If `NOT USED`, state why the projection was not used as locality evidence.
Valid reasons include:

- no relevant runtime targets
- insufficient locality
- projection unrelated to query
- PECS unavailable
- confidence insufficient

Use PECS candidates as hypotheses. Begin with targeted verification of their
citations in current source and callers; broaden discovery when candidates
are missing, weak, incomplete, or contradicted. Read the response and preserve
its source-specific uncertainty. Explain whether the evidence influenced
the implementation.

Treat each projected locality as a candidate, not a confirmed owner or edit
destination. Structural-relevance scores are not probabilities or edit
thresholds: lower support calls for corroboration, not automatic rejection,
and higher support does not replace source verification. Integrity results
describe projection/source correspondence, not acceptance of an engineering
change. Missing runtime or history is unknown; workspace-level history is not
candidate-bound confirmation. Keep investigation bounded to task-relevant
candidates and expand only when source evidence or the request leaves a
material gap.
Report independent source and caller verification separately. If it identifies
a different locality, name that verified location and evidence without
attributing it to PECS.
Report failed retrieval or integrity status accurately; a failed result is not
usable locality evidence or an engineering decision.

## Iterative PECS Consultation

PECS remains available throughout the entire engineering task. If repository
inspection, debugging, testing, or validation reveals a material information
gap that PECS may resolve, issue a contextual PECS consultation using the
current engineering context rather than repeating the original user prompt.

Contextual queries may include newly discovered repository facts, candidate
implementations, architecture findings, ownership ambiguity, dependency
relationships, runtime failures, validation discrepancies, or the specific
unresolved engineering question. This is an evidence-discovery and
uncertainty-resolution step, not answer-shopping.

Use PECS to surface candidate implementations and compatibility context;
verify actual ownership and expected behavior in current source and callers.
The maximum consultation budget is 4 total per task: 1 initial plus up to 3
contextual. Stop early when the gap is
resolved, PECS produces no materially new evidence, or the remaining uncertainty
is outside PECS authority.

## PECS Unavailable

If PECS cannot be executed or is unavailable, explicitly report this before
proceeding without PECS. Proceeding without PECS is the exception, not the
default.

## Engineering Discipline

These principles apply to every implementation task:

**Minimal change**: Prefer the smallest possible change that satisfies the
requirement. Do not refactor surrounding code, add extra features, or make
improvements beyond what was asked.

**Preserve architecture**: Treat existing code as potentially active unless
proven otherwise. Do not redesign unless explicitly instructed. Avoid
introducing parallel logic, duplicate authorities, or orchestration forests.

**Architecture-first modifications**: Before making architectural changes
(changing data flow, adding new patterns, modifying core subsystems), read
the relevant architecture documentation first. Determine the intended
design before deciding to deviate from it.

**Deterministic implementation**: Prefer predictable, testable code. Avoid
non-deterministic behaviour, time-dependent logic, and implicit state.

**Verification**: After changes, run the test suite. Fix regressions before
considering the task complete. Do not leave broken code.

**Reporting**: Every response should explain what was changed and why. If
PECS guided the decision, state that explicitly.

## Project Conventions

For project-specific facts — technology stack, repository structure, build
commands, test commands, entry points, protected files, code style, and
useful reference documents — consult `AGENTS.md` in the repository root.

`AGENTS.md` is the authoritative repository reference. These instruction
files are the workflow authority. There must be no duplication or
contradiction between them.

## Quick Reference

```text
# PECS query (always first)
./.pecs/run_pecs.sh consult . --query "<concise task-specific locality question>" --source commandcode --profile medium --response-view locality_card.v3

# Verify PECS is running
./.pecs/run_pecs.sh status .

# Refresh workspace projection
./.pecs/run_pecs.sh refresh .

# Validate workspace
./.pecs/run_pecs.sh validate .

# Run tests
python3 -m unittest discover -s tests -v
```

## What Consumers MUST NOT Do

- inspect PECS artifacts directly
- treat a candidate's rank or source location as a confirmed edit locality
- rebuild PECS topology artifacts independently
- treat PECS locality candidates as confirmed edit locations

Consumers must independently verify current source and decide which candidate
is relevant and what to modify. The chat-history append helper records
conversation text; it does not persist candidate-specific method verification
or source-hash-bound acceptance. Do not treat it as structured candidate
feedback or invent feedback fields.

PECS is the public API. The internal contents of `.pecs/` are implementation
details.

For the full canonical protocol, see `.pecs/PECS_CONSUMER_PROTOCOL.md`.

<!-- PECS INSTRUCTIONS END -->

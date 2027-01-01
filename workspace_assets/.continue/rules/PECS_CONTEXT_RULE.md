# Continue — PECS Consumer Guidance

This file is managed by PECS. Everything between the markers below is
regenerated on upgrade. Content outside the markers is preserved.

<!-- PECS INSTRUCTIONS START -->

PECS is the authoritative provider of workspace-continuity records and
candidate evidence; locality recommendations are advisory, not edit decisions.

Before consulting, resolve the actual task from the current conversation and
already-established context, such as an agreed plan, issue, or verified
implementation state. Do not infer a task from a generic request to continue or
unrelated history. If materially different tasks remain plausible, ask the
user before consulting.

Construct a concise locality question from substantiated task facts: objective
or defect, observed and expected behavior, relevant subsystem, and any
already-verified anchors or relationships. Do not forward the entire prompt or
transcript, procedural requirements, or unrelated context. If a request refers
to an attachment, read its actual content; never forward an attachment
placeholder. Ask the user if needed attachment content is unavailable.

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
./.pecs/run_pecs.sh consult . \
    --query "<concise task-specific locality question>" \
    --source continue \
    --profile small \
    --response-view locality_card.v3
```

**Pre-plan completion invariant (mandatory):** the PECS consultation must
COMPLETE — response received and preserved for the task — before entering plan
mode or any other mode that disables access to PECS MCP/CLI. Do not enter such a
mode first and consult afterwards; if already in one (for example after a
declined plan), leave it before consulting. Reliance on the projection remains
advisory.

Read the complete PECS response. Attempt to use the returned engineering
context.

PECS remains available throughout the task. If repository inspection,
debugging, testing, or validation reveals a material information gap that PECS
may resolve, issue a contextual PECS consultation using the current task context
rather than repeating the original prompt.

Contextual queries may include newly discovered repository facts, implementation
failures, architecture findings, ownership ambiguity, candidate implementations,
validation discrepancies, or the specific unresolved engineering question.

Use PECS to surface candidate implementations and compatibility context;
independently verify actual ownership and expected behavior in current source
and callers. Do not query PECS merely to confirm a preferred implementation or
to answer-shop. Maximum PECS consultations per task: 4 total (1 initial + up to
3 contextual). Stop early when the gap is
resolved, PECS adds no materially new evidence, or the remaining uncertainty is
outside PECS authority.

Every engineering response MUST begin with:
- PECS Query
- PECS Response Summary
- PECS Evidence Use: USED | NOT USED

If NOT USED, state why the projection was not used as locality evidence.
Valid rejection reasons include:
- no relevant runtime targets
- insufficient locality
- projection unrelated to query
- PECS unavailable
- confidence insufficient

After PECS returns, verify cited candidates with targeted source inspection. Broaden exploration whenever the projection is missing, weak, incomplete, or contradicted; rejecting PECS is not a prerequisite.

Consumers MUST NOT:
- inspect PECS artifacts
- treat a candidate's rank or source location as a confirmed edit locality
- rebuild PECS topology artifacts independently
- treat a PECS locality candidate as a confirmed edit location

Consumers must independently verify current source and callers and decide which
candidate is relevant and what, if anything, to modify. Structural-relevance
scores are not probabilities or edit thresholds: lower support calls for
corroboration, not automatic rejection, and higher support still requires
source verification. Missing runtime or history is unknown; workspace-level
conversation history is not candidate-bound confirmation.
Report source and caller verification separately. If it identifies a different
locality, state that verified location and evidence without attributing it to
PECS.

PECS is the public API. The internal contents of .pecs are implementation
details.
Report failed retrieval or integrity status accurately; do not treat it as
usable locality evidence or as an engineering decision.

For the full canonical protocol, see `.pecs/PECS_CONSUMER_PROTOCOL.md`.

<!-- PECS INSTRUCTIONS END -->

## Context Guidance

PECS artifacts are continuity infrastructure only.
They do not contain editable sourcecode.

Before proposing edits, use the PECS response as candidate context. Do not read
generated `.pecs/` artifacts directly; the PECS projection is the public
interface.

Verify candidate relevance against the live workspace source and callers.
Consult workspace-level history only as explicitly labeled, non-candidate-bound
context.

Never edit or patch .pecs files.
Use PECS only for locality retrieval and execution neighborhood projection.

Always run workspace commands with environment activation when available:
```bash
cd "${workspaceFolder}"
source .venv/bin/activate
```

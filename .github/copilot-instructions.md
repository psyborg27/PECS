# Copilot Workspace Instructions — PECS v2 Architecture

This file is managed by PECS. Everything between the markers below is
regenerated on upgrade. Content outside the markers is preserved.

<!-- PECS INSTRUCTIONS START -->

PECS is the authoritative provider of workspace-continuity records and candidate evidence; its locality recommendations are advisory, not edit decisions.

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
pecs consult . \
    --query "<concise task-specific locality question>" \
    --source copilot \
    --profile medium \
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

Treat projected localities as candidates, not confirmed owners or edit
destinations. Use the human-readable summary alongside each candidate's
structured evidence, integrity result, and optional runtime/history state. Check
the current source, relevant callers, and requested behavior before deciding
which candidate is relevant or what to modify. A lower structural-relevance
score calls for corroboration, not automatic rejection; a higher score never
replaces source verification. Missing runtime or history is unknown, and
workspace-level conversation history is not candidate-bound confirmation.
Report independent source and caller verification separately; if it identifies
a different locality, name that verified location and evidence without
attributing it to PECS.

PECS remains available throughout the entire engineering task. If repository
investigation, debugging, testing, or validation reveals a material information
gap that PECS may resolve, issue a contextual consultation using the current
engineering context instead of repeating the original prompt.

Contextual queries may include newly discovered repository facts, ownership
ambiguities, implementation findings, candidate modules, runtime failures,
validation discrepancies, or the specific unresolved engineering question.

The maximum PECS consultation budget is 4 total per task: 1 initial consultation
plus up to 3 contextual ones. Stop early when the gap is resolved, PECS adds no
materially new evidence, or the remaining uncertainty is outside PECS authority.
Do not use PECS merely to confirm a preferred implementation or to answer-shop.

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

PECS is the public API. The internal contents of .pecs are implementation
details.
Report failed retrieval or integrity status accurately; do not treat it as
usable locality evidence or as an engineering decision.
Consumers still independently verify current source and decide whether, and
where, a change is appropriate.

The chat-history append helper records conversation text; it does not persist
candidate-specific method verification or source-hash-bound acceptance. Do not
treat it as structured candidate feedback or invent feedback fields.

For the full canonical protocol, see `.pecs/PECS_CONSUMER_PROTOCOL.md`.

<!-- PECS INSTRUCTIONS END -->

## Environment

When running workspace commands, prefer:

```bash
cd "${workspaceFolder}"
if [[ -f .venv/bin/activate ]]; then source .venv/bin/activate; fi
```

## Chat Continuity

After significant Copilot interactions, append an event:

```bash
python3 .pecs/tools/append_ai_chat_history.py "${workspaceFolder}" \
  --source copilot --message "Summary of changes"
```

## Useful PECS Commands

```bash
# Check status
pecs status

# Refresh artifacts
pecs refresh $(pwd)

# Validate continuity
pecs verify-workspace $(pwd)

# Diagnose issues
pecs doctor
```

## Notes

- This file is installed by the PECS workspace installer.
- Do NOT delete or edit `.pecs` files directly.
- PECS is a locality projection layer, not editable sourcecode.
- For the canonical PECS consumer workflow, see `.pecs/PECS_CONSUMER_PROTOCOL.md`.

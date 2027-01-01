# Projection validation evidence contract

Status: current validation contract in the precedence order stated by
`docs/PECS_FIRST_PROJECTION_ARCHITECTURE.md` §13. This document has no declared version
or date; the implementation note below is a verification snapshot dated 2026-10-08.

PECS integrity-checks **supported structural locality** separately from **observed
application execution**. An integrity pass is not consumer acceptance, a probability,
an executed-path claim, or permission to mutate code. `possible_mutation_owner` remains
unknown unless separately established. Legacy `runtime_targets` field names remain for
compatibility.

Conversation-history audit is a separate evidence class. Imported turns retain source, thread/turn/message IDs, role, text hash, and complete/partial coverage; they are paginated through `pecs_history_audit` or `pecs history-audit`. A code projection's rejection or surrender cannot suppress these turns or become evidence that a user-reported issue was rejected. Conversation content alone does not prove current implementation ownership, live execution, or resolution status. Missing history means not ingested or index missing, not that a conversation does not exist.

## Checks

- **code_file_correspondence:** a target resolves inside the workspace, exists, and corresponds to a resolved query identity or current source symbol. Missing files fail; unresolved alignment or unreadable source is inconclusive.
- **symbol_correspondence:** definitions come from the current target source. Explicitly requested code identifiers must resolve; complete symbol coverage is checked across the projection. An arbitrary AST class/function pair is not a symbol identity.
- **topology_correspondence:** indexed file identities participate in structural edges or entrypoints. A conflicting source hash, workspace identity, or source change after projection is inconclusive. Missing graph evidence is not proof that a file is wrong. Legacy artifacts without source hashes provide structural membership only; their freshness is not asserted.
- **runtime_authority_correspondence:** a positive confirmation requires `runtime_evidence` with an exact candidate `node_id`, matching file, workspace root, current source hash, `domain: application_runtime`, `confirmed: true`, and a timezone-aware `observed_at <= now <= valid_until`. Missing, unattributable, expired, mismatched or infrastructure-only observations are inconclusive for that candidate. Same-file evidence for a different object is not borrowed. Zone names never disprove ownership. Existing untyped activation exports do not meet this positive-evidence contract; no observations are fabricated or retrospectively upgraded.
- **historical_continuity_validity:** only an explicit user/agent outcome for the same original query and current source hash, without `superseded_by`, can invalidate a target. Required fields are `outcome_source`, `query`, and `source_hashes`. Legacy unscoped outcomes are nonbinding. No applicable rejection is not positive ownership evidence. Execution-local quarantine remains binding within that execution.
- **locality_sufficient:** resolved requirements and explicit symbols must be covered. Competing owners remain unresolved. A topology request additionally requires connected selected files; this is structural connectivity, not proof of execution order. Changed artifact hashes between retrieval and validation block acceptance.

Each distinct target receives its own integrity classification; candidates in one
file remain distinct by candidate identity and source range. No target borrows
another's passing evidence. Runtime evidence is advisory for structural navigation.
The unresolved runtime-required behavior for explicitly observed/live requests is
recorded below; an integrity-valid response must not be presented as observed
execution. The terms `accepted` and `rejected` in historical records describe
source-reported outcomes, not consumer locality decisions.

Exact current source identities may also be returned as `source_candidates`, independently
of `runtime_targets`. `source_candidate_correspondence` verifies the workspace-contained
file, explicitly requested symbol, current line range, source hash, and source pointer.
These candidates are non-advisory source localities, but carry
`runtime_status: not_established`; they are not execution targets. A `source_only` status
means only that current source identity passed validation. It does not assert runtime
reachability, behavioral ownership, acceptance, or outcome. The static relevance score
does not gate or rank away an exact source match. Missing source inventory is reported as
missing and is never replaced with an index from another workspace.

For an explicitly selected nested child with no child PECS index, the approved fallback
is a bounded, read-only scan of Python files inside that child using the shared source
scan exclusions. Term-overlap results are `nested_source_discovery` advisories with
current AST ranges and source hashes; no structural score is computed. The parent graph
is never used as a child candidate source. Parent conversation history may be shown as a
separate query-matched, cited evidence scope, but remains unbound to child candidates
unless the same exact object ID was explicitly supplied. Child topology and runtime
remain unknown, and the scan writes no child artifacts.

Explicitly imported conversation correlation may be attached to a candidate only
when its `object_ids` contains that candidate's exact node ID. The projection
preserves source, role, thread/turn/message IDs, text hash, optional source-code
hashes, and source-reported outcome as citations. Text similarity alone, inferred
continuity chains, and file-only matches do not bind history to a candidate;
conversation outcomes remain advisory and do not accept, reject, or invalidate it.
Legacy conversation-history indexes are not rewritten by consultation and will not
gain correlation metadata until regenerated through the supported import/export path.

The projection also builds a bounded set of conversation episode candidates from the
ingested history index. It pairs user feedback with one nearby assistant turn using
explicit reply IDs, same-turn identity, transcript proximity, and local semantic
similarity. The offline TF-IDF/synonym matcher is deterministic; an optional
sentence-transformer backend is used only when explicitly configured and already
cached. Pairing and subject similarity are retrieval signals, never proof of a
request/action relationship. Episode cards retain message pointers, text hashes,
thread coverage, classified user-text cues, and any explicitly imported object IDs;
they omit transcript text and are capped at eight episodes per projection and four
exactly linked summaries per candidate.

Reaction labels such as `regression_report`, `rejection`, `acceptance_report`, and
`architectural_constraint` mean only that the user message contains a matching
wording cue. The projection identifies these as user-reported claims, keeps
implementation causality and independent verification `not_established`, and does
not use episodes to rank, accept, reject, or validate a locality. Candidate binding
requires an exact object ID in the cited episode; semantic similarity and file or
thread title matches cannot bind a candidate. Partial source threads remain
`partial_or_unknown`. This is episode discovery, not proof of an attempt → reaction
→ correction → independently verified outcome chain. The daemon edit journal can
add a `candidate_revision_transition_association` between episodes only when both
carry the same explicit candidate node ID, a journal edit falls between their
timestamps, and that event matches the candidate's exact path, AST qualified name,
and before/after source hashes. The edge cites both conversation messages and the
journal event and may include historical/current ranges. This records a same-symbol
revision transition only; it does not establish that either conversation caused the
edit, that the user accepted or rejected that edit, or that functionality was
independently verified. Missing exact IDs, timestamps, source pointers, or matching
symbol/hash transitions remain unresolved. This link requires an edit journal and
does not backfill prior edits.

### Evidence flow for candidate history and revisions

```mermaid
flowchart TD
    A[Consumer response names exact PECS candidate] --> B[Final standalone PECS_OBJECT_IDS marker]
    B --> C[Explicit transcript export]
    C --> D[Importer stores exact IDs and source message pointer]
    D --> E[History index and bounded conversation episodes]
    E --> F[Candidate-bound user wording and reaction labels]
    G[Daemon observes file change] --> H[Edit journal: hashes, patch, AST ranges, event pointer]
    E --> I{Same candidate ID and exact symbol/path/time match?}
    H --> I
    I -->|yes| J[Revision-transition association with both message citations]
    I -->|no| K[Keep links unresolved]
    F --> L[Compact candidate projection and selective drill-down]
    J --> L
    L --> M[Consumer inspects current source]
    J -.-> N[Causality and functional outcome remain unestablished]
    F -.-> N
```

The marker is an explicit attribution supplied by the consumer; PECS does not
extract candidate IDs from free-form text. Journal timestamps establish a bounded
association window, while the exact node ID, path, AST qualified name, and source
hashes establish the recorded symbol revision transition. Neither the marker nor
the association establishes that a user reaction was caused by a specific edit.

Imported turns also preserve an optional `reply_to_message_id` through history
normalization and indexing. Exact-object-linked records can point to up to two nearby
messages: explicit reply relationships and chronological adjacency are distinguished,
and neither establishes candidate relevance or causal connection. The pointers are
retrieved through history audit; no transcript text is copied into the candidate card.
These records are still source-reported only. PECS does not link an implementation
attempt to a corrective change or independently verified functional outcome.

Quality qualifiers are a third, separate user-text class alongside reaction labels and
progress cues. A qualifier records that user wording contained a bounded quality
adjective (for example `rough`, `incomplete`, `fragile`, `broken` versus `clean`,
`complete`, `stable`, `solid`). It is a description of wording, not a functional
verdict: it establishes no implementation causality, no acceptance, no runtime fact and
no code locality, and it never affects ranking, integrity, or candidate binding. Each
qualifier retains its observed surface form, canonical quality, polarity, negation
marker, subject scope when a copula attaches it to a noun phrase, assertion context,
and source pointer; the original user text and pointers are unchanged.

Classification is deliberately conservative. Negation within a short left window flips
polarity. Quoted, hypothetical, interrogative, and forward-looking wording is preserved
but marked `unclassified` rather than resolved. Mixed positive and negative wording is
reported as `mixed_feedback` with no precedence inferred. When no copula attaches the
adjective to a subject, subject scope is absent rather than guessed. Qualifier output is
bounded per event and episode and compacted on the candidate card, retaining source
pointers and explicit truncation so a consumer can drill down. This is bounded wording
extraction, not affirmed sentiment analysis or outcome verification.

Subject scope is emitted only when the bounded preceding phrase is confidently a noun
phrase. A phrase that is a pronoun or object fragment (for example `them darker` from
"making them darker is broken"), a bare comparative modifier with no noun anchor, or a
fragment interrupted by a phrase boundary is not a subject: the field is omitted and the
reason is recorded as `subject_scope_omitted` (`pronoun_or_object_fragment`,
`modifier_only_no_noun_anchor`, `subject_phrase_boundary_intervened`,
`no_copula_attachment`, or `no_preceding_content_token`). A known-bad fragment is never
retained as a hint, and omission does not affect polarity, context, the adjective's
source span, or the source pointer. The consumer must read the cited message to learn
which subject the user described.

An exact-object-linked history record may also carry up to two adjacent transcript
message pointers to help a consumer inspect the request/action/reaction context.
An imported `reply_to_message_id` is labeled as an explicit message reference;
chronological adjacency is labeled as contextual proximity only. Neither
relationship asserts that the message concerns the candidate or caused an outcome.
These pointers contain no transcript text, do not affect candidate rank or
validation, and direct consumers to selectively retrieve the referenced thread.

The bounded `runtime_activation.jsonl` log may also provide candidate activation
context when an event's `source` or `target` exactly matches a candidate node ID.
This retains the event type, anchors, zone, timestamp, line and artifact hash for
inspection. These PECS activation signals are not typed application-runtime
observations, do not establish code-revision currentness, and never upgrade
`runtime_authority_correspondence`; no exact match or missing log remains
unknown/unavailable rather than a negative execution claim.

## Scores and recovery

No correlation weights, confidence thresholds, or test expectations were tuned. Existing explicit numeric thresholds still apply when requested; validity cannot be replaced by a high score. Uncorrelated neighbors no longer inherit the graph's default confidence of 1.0. Structural confidence and query relevance are separately exposed.

The original query is preserved through both internal recovery and external consultation retries. Internal recovery widens retrieval and applies definitive exclusions **before** correlation, cluster selection and node budgets. Each execution has at most three internal runs. A genuine no-match or pipeline failure does not invoke an unrelated historical fallback.

### Verified production behavior (2026-10-08)

`ContextValidityChecker` classifies files independently, but its aggregate mandatory
checks fail if any target fails that check. Consequently, one candidate's explicit
symbol, file, workspace, or proven-currentness failure can invalidate the whole run.
The controller may then perform up to two recovery searches and quarantine the failed
file/object identity. In particular, an explicitly requested symbol absent from one
candidate fails that candidate even when another candidate contains the symbol. This
can suppress legitimate competing localities and is an implementation limitation, not
consumer approval or proof of an alternative owner.

`locality_sufficient` coverage/connectivity is diagnostic and does not gate the run;
changed retrieved-artifact hashes are separately treated as currentness failures.
Inconclusive per-target checks remain eligible for a valid diagnostic projection.
Normal consultation status is `success`, `partial`, or `failed`; recovery returns the
best diagnostic run and does not emit a consumer `accepted` / `surrendered` locality
decision. A consumer's `used` or reliance state must be reported by the consumer and
cannot be inferred from validation or response delivery.

Confirmed defect (recorded, not authorized to change): `symbol_correspondence` derives
its obligation from `explicit_symbols(query)`, which is a *shape* test (underscore,
camel-case, or dotted). `query_requirement_authority` — already computed by the same
checker — separately resolves whether a token names an indexed code identity. The two
disagree for every code-shaped token that is not an indexed identity, so a technology
or tool name becomes a required symbol and fails **every** candidate.

Measured on the live Auto-TOC workspace with the same functional query:

| query | `explicit_symbols` | status | candidates | `symbol_correspondence` |
|---|---|---|---|---|
| `the OpenCV table detector ... fallback dispatch` | `['OpenCV']` | failed | 5 | fail ×5 |
| `the opencv table detector ... fallback dispatch` | `[]` | success | 5 | pass ×5 |
| `the table detector ... fallback dispatch` | `[]` | success | 5 | pass ×5 |
| `where is the table detector fallback dispatch` | `[]` | success | 5 | pass ×5 |

Casing alone flips the run. The failure is not "zero targets": five candidates are
still produced, all marked `integrity=fail`, and recovery runs 1–3 fail identically
rather than narrowing. Changing this requires an owner decision on whether a
code-shaped token must resolve to an indexed identity to become an obligation; see the
tradeoff in the report for this pass. Non-code file references (`AGENTS.md`,
`PECS_CONSUMER_PROTOCOL.md`) are additionally treated as symbol obligations by the
same shape test, which is the same root cause.


The `pecs_consult_validated` API currently accepts and forwards an
`acceptance_threshold`, but `ProjectionRecoveryController` stores the threshold and
`require_acceptance_threshold` flag without using either to select a run or determine
status. The advertised additional confidence requirement is therefore not enforced.
Do not treat that option as an acceptance or locality decision pending approval of its
intended semantics.

The contract's statement that runtime evidence is mandatory for explicit live/observed
requests is unresolved against current behavior: `_requires_runtime()` is defined but
not called, and the focused test for a query containing `live runtime` allows missing
runtime evidence without recovery. Until clarified, do not interpret an integrity-valid
response as confirmation that requested live execution was observed.

This verified behavior does not alter the contract's requirement to preserve genuine
integrity/currentness checks or its advisory consumer boundary. Candidate-level recovery
and query-wide symbol requirements remain a known reconciliation gap.

## Human-readable locality projection

The consumer-facing prose is a **compact locality card**, not the evidence
record. Machine schemas, diagnostics, evidence JSON, and full provenance remain
in the structured projection and are unchanged by rendering.

Ordinary card shape — two lines per candidate plus a trailing citation line:

```
1 <function> <path>:<start>-<end> rel=<relevance score>
id=<state> topo=<state> hist=<state> run=<state> <currentness>; why: <matched terms or contributing sources>
score=cited relevance [<artifacts>]; query-term match, not probability; drill=structured candidate_bound_evidence
```

Source-only candidates use a separate compact shape and do not receive a relevance score:

```
source candidate <symbol> -> <path>:<start>-<end>
  evidence=current source (<citation>); static score not applied; runtime=not established; history=unknown; drill=source_candidates/<candidate_id>
```

- Line 1: candidate function/class, physical path, current source line range, and
  the reported relevance score (`rel=`). The score is structural query relevance,
  not a probability and not an outcome/success value; the trailing line states
  this once so the card never re-ranks or inflates it.
- Line 2: the four evidence-source states (`id` physical identity, `topo` static
  topology, `hist` history, `run` runtime observation) plus source currentness,
  followed by `why:` — a short relevance reason drawn only from reported evidence
  (matched query terms, or the evidence sources that contributed). States include
  absence and unknown; `avail`/`absent`/`unk`/`none` are distinct and never
  collapsed.
- Optional `history=<outcome>(reported); unverified; causality unproven` appears
  only when exact-object-bound history exists. User acceptance is never rendered
  as functional success; independent verification and causality are never
  asserted from chat text or proximity.
- Optional `contradicts=<kind> (no precedence)` appears only when bound evidence
  actually conflicts.
- Trailing line cites the score's provenance artifacts, states the score's meaning
  once, and names the drill-down handle. Full evidence is reached by following
  that handle, never inlined.

Measured ordinary size: a single-candidate card is ~250 characters / 3 lines
(~65 tokens). Size grows with candidate count, not with evidence payload weight;
a 40-contribution cluster does not enlarge the card.

### Bounding guarantees

The card is normally well under the 4,000-character prose bound, so ordinary
consultations are not truncated at all. When a projection is large enough to
bound:

- Every projected candidate is rendered by default. Candidate identity is never
  silently dropped to hit a size target; an explicit `max_candidates` head slice
  is opt-in and announces the remainder.
- Each candidate's identity line and four-status line rank above optional detail.
- The trailing citation/drill-down line is preserved.
- Omitted detail is announced once with a pointer to the structured projection.

Full detail remains available through `render_detailed_projection`, which keeps
the long-form narrative (per-candidate evidence summary, relationships,
attributed history with message/thread pointers, provenance digests). It is a
drill-down, not the ordinary output.

## Projection and producer changes

Domain-bearing words such as Notes and Manager survive parsing. Unique query identities are prioritized before cluster budgets, seeds are ranked before node caps, and callbacks from the same file cannot consume the seed budget repeatedly. File/PECS identity normalization preserves namespace boundaries. Exact symbol ranges are resolved from current definitions.

The producer emits scoped class/function/method records and source hashes. Nested functions do not inherit an unrelated class owner. Runtime anchors without a resolved definition carry no fabricated class/method pair. Existing workspace artifacts are not rewritten by consultation; normal producer regeneration is required to obtain the new metadata.

## Limits of this trial

Feature ownership resolution is still lexical and structural. Multiple matching implementations, incomplete cross-file paths, and untyped runtime evidence must remain diagnostic. This contract deliberately does not turn a plausible ranking into proof of the full requested feature. Broad Notes/OCR queries need further ownership/path work and genuine runtime observations before they can be treated as complete authority.

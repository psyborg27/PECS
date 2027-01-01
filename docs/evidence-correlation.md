# Evidence Correlation

The Evidence Correlation Engine correlates a list of query terms against deterministic workspace evidence and returns ranked Evidence Clusters without semantic search or AI.

## Implementation

- File: `evidence_correlation/engines/evidence_correlator.py`
- Helper: `evidence_correlation/engines/evidence_extractor.py`
- Models: `evidence_correlation/models.py`

## Evidence Sources (14)

Each source is scored independently and weighted:

| Source | Weight |
|--------|--------|
| `package_name` | 1.0 |
| `folder_hierarchy` | 0.9 |
| `module_file_name` | 0.9 |
| `import_locality` | 0.7 |
| `export_locality` | 0.6 |
| `class_name` | 0.8 |
| `function_method_name` | 0.7 |
| `decorator` | 0.5 |
| `controller_ownership` | 0.6 |
| `runtime_ownership` | 0.6 |
| `ui_registration` | 0.8 |
| `execution_graph_locality` | 0.5 |
| `graph_topology` | 0.4 |
| `continuity_artifact` | 0.5 |

## Correlation Algorithm

1. `EvidenceExtractor.extract()` builds per-node evidence sets from the graph, registry, and locality payload.
2. `EvidenceCorrelator.correlate(query_terms)`:
   - Normalizes each query term (lowercase, strip, remove `_` and `-`).
   - For each node, scores each evidence source by substring match of any normalized query term in any normalized evidence term.
   - Computes a weighted sum normalized by the total weight sum, producing a score in `[0, 1]`.
   - Drops nodes below `_MIN_CLUSTER_SCORE = 0.01`.
   - Groups surviving nodes into clusters by root package (first segment of the `PECS_ID`).
   - Sorts clusters by cumulative score descending, then by namespace lexicographically.
   - Returns up to `max_clusters` clusters.

## Evidence Fusion

Runtime target candidates are ranked using explicit tier-based evidence fusion in `integrations/pecs_pro_query_adapter.py`:

| Tier | Weight | Evidence |
|------|--------|----------|
| `tier_0_static` | 0.20 | import topology, dependency topology, filesystem structure |
| `tier_1_runtime` | 0.35 | runtime activation evidence, touched files, chain neighborhood |
| `tier_2_continuity` | 0.25 | ownership continuity, hotspots, engineering continuity chains |
| `tier_3_validation` | 0.20 | user-confirmed validation, error-to-object correlation, accepted/rejected fix validation |

Formula: `fused_score = sum(weight[tier] * tier_score[tier])`

Each ranked file includes `tier_scores`, `tier_sources`, `provenance`, and `fused_score`.

## Candidate-bound conversation context

The shared projection adapter may attach sourced conversation records to a
candidate only when the imported event explicitly names that candidate's exact
node ID. Each compact record retains its source pointers, source-reported
outcome, code-hash currentness, and `independent_verification` state. A prior
edit, approval, or reported outcome does not establish functional success.

For a candidate-linked event, the history projection can include at most two
adjacent transcript-message pointers as selective-drill-down context. Explicit
`reply_to_message_id` links are labeled separately from chronological adjacency;
both retain uncertainty and explicitly leave causal attribution unestablished.
Context messages are not copied as candidate evidence, do not alter ranking,
and carry no inferred outcome. Consumers can retrieve the cited thread through
the history-audit API. Missing or partial history remains visible as coverage
state, not evidence that no decision or reaction exists.

User-reported current failures are distinct from regressions. A `failure_report`
records that the user says an operation currently fails (for example, “OpenCV
fails to detect the TOC”); it does not imply that the behavior previously
worked. `regression_report` remains reserved for wording that indicates breakage
of previously working behavior. Both remain source-reported, candidate linkage
may be unbound or inferred, and causality/independent verification remain
unestablished unless separate evidence supplies them. When a user message has a
short authored request followed by timestamped diagnostic logs, only the
authored preface is eligible for reaction/adjective extraction; the complete
original message remains available through its source pointer.

Timestamped `chat_event` records are separately indexed as consumer progress
summaries. Query-related summaries may be surfaced as optional progress notes
with their `.pecs/ai_chat_history.json` event ID and text hash. They are not
conversation episodes, native chat-message links, user feedback, candidate
identity, or proof of a code change or outcome. These records remain unbound;
candidate identity requires transcript records with the exact exporter ID and
explicit consumer marker. Ordinary compact projections may show at most one
such note, and it can be omitted to preserve the response cap.

Structural candidate evidence is also bounded locally: each evidence source
retains one matched-value sample, each match up to one compact relation
reference, each candidate up to two incident-edge summaries, and each candidate
source provenance map up to four candidate/producer object records. Full counts
and truncation flags accompany these samples; matched query concepts remain
separately visible. Artifact hashes, producer identities, and edge IDs preserve
provenance for follow-up queries without repeating full graph metadata in every
candidate card.

## Deterministic Guarantees

- Fixed weights.
- Sorted iteration over nodes, edges, and evidence terms.
- Identical query terms and graph produce identical cluster ranking and cluster IDs.

## Relationship to Other Components

- Evidence sets are extracted from the [Workspace Graph](workspace-graph.md) and [Workspace Registry](workspace-registry.md).
- Selected clusters feed the [Navigation Builder](navigation-builder.md).
- The [Query Pipeline](query-pipeline.md) orchestrates the full correlation flow.

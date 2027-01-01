# Navigation Builder

The Navigation Builder transforms selected Evidence Clusters into a bounded projected subgraph. It resolves current line ranges immediately before projection and never persists line ranges.

## Implementation

- File: `navigation_builder/builders/navigation_graph_builder.py`
- Models: `navigation_builder/models.py`
- Line range resolver: `navigation_builder/line_range_resolver.py`

## Construction

`NavigationGraphBuilder.build(clusters, query_terms)`:

1. Collects seed node IDs from `graph_nodes`, `imports`, and `exports` of the input clusters.
2. Caps the seed set to `max_nodes`.
3. Expands the boundary via outgoing/incoming edges up to `max_depth` while respecting `max_nodes`.
4. Creates a `NavigationNode` for each selected graph node, resolving `start`/`end` line numbers through `LineRangeResolver`.
5. Creates a `NavigationEdge` for each graph edge whose source and target are both selected.
6. Resolves a bounded directed path only to producer node IDs already attributed
   to each selected candidate's evidence contributions. It tries candidate-to-producer
   first, then producer-to-candidate when incoming directed evidence is the actual
   route. Both searches use the same in-memory WorkspaceGraph built by
   WorkspaceGraphBuilder; intermediate nodes may be outside the displayed selection.
   Edges are always traversed in their recorded direction; the path is never reversed
   or inferred.
7. Wires parent/child relationships based on module_path prefix nesting.

Candidate wiring is additive under candidate_bound_evidence.candidate_wiring;
ordered edge records, route direction, source/target node IDs, and endpoint source
ranges/hashes remain available through candidate detail. The compact card shows at
most one short route and labels its direction, static possible wiring, and runtime
unknown. Each candidate-bound producer anchor gets one shared search budget across
candidate-to-producer and producer-to-candidate attempts: at most six intermediate
nodes, 128 explored nodes and 512 examined edges. Paths are capped at three producer
anchors. Edge metadata samples are bounded and report omitted counts. Missing directed
routes, source ranges, graph source hashes, or matching current source hashes are
explicitly unavailable. These paths do not change candidate selection/ranking and do
not claim that any edge or route executed.

For nodes selected by a query-supported cluster, the existing
`candidate_bound_evidence` envelope also carries exact-node registry context
and structural provenance. Structural contributions retain the candidate
source identity/range and current source hash, resolvable producer identities,
and references to the locality/topology input artifacts with their artifact
hashes. Artifact hashes are explicitly distinct from source-code hashes.
Missing registry or source metadata remains unavailable; expansion nodes
without candidate provenance do not receive fabricated evidence.

Registry context is descriptive and does not participate in correlation
scoring or ordering. Entry-level summaries are not promoted to method-level
ownership or independent runtime confirmation.

## Line Range Resolution

- `LineRangeResolver` parses the source file with `ast`.
- Caches results only for the duration of one build, keyed by `(absolute_path, mtime)`.
- If a file is modified, the next build re-parses it.
- Falls back to `(1, line_count)` or `(1, 1)` when the entity cannot be found.

## Budget Defaults

- `max_nodes = 40`
- `max_depth = 2`

## Relationship to Other Components

- Input clusters are produced by the [Evidence Correlation Engine](evidence-correlation.md).
- Selected nodes and edges come from the [Workspace Graph](workspace-graph.md).
- The [Query Pipeline](query-pipeline.md) emits the Navigation Graph as JSON.


### Physical source identity and incoming-edge fallback

When a candidate-bound producer route is absent, candidate detail may include up to
three actual directed incoming edges from that candidate's same-workspace graph. These
are static possible wiring, not execution observations. Each candidate and route node
retains the workspace root and contained relative source path so backup and nested
copies remain distinct. Stale source hashes or unavailable current ranges keep a route
unverified. Python source snapshots label only confident sequential same-scope
duplicates as shadowed/effective; conditional, decorated, or registration-sensitive
bindings are uncertain. No Python binding rule is applied to other languages.

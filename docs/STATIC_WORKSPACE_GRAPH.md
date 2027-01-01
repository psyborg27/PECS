# Scoped static workspace graph enrichment

`runtime.workspace.static_workspace_graph.build_static_workspace_graph_data` is a pure producer API:

```python
build_static_workspace_graph_data(
    workspace_root: str,
    source_bytes_by_relative_path: Mapping[str, bytes],
    expected_source_sha256_by_relative_path: Mapping[str, str] | None = None,
) -> StaticWorkspaceGraphData
```

The caller supplies only current Python source bytes for files already found reachable under the explicit workspace root. The daemon resolves every source path and checks it remains beneath the resolved root before reading it. Relative keys must be canonical, workspace relative `.py` paths; absolute paths and `..` escapes are rejected. If an expected source hash is supplied, bytes that do not match it are excluded. Each source node retains both root and relative path, so same-named files in nested copies remain separate identities.

The result contains additive locality nodes, directed topology edges, and the SHA-256 digest used for each included file. Static edges are derived from AST only: local imports and aliases, unambiguous imported function calls, unambiguous direct same-module calls to one unconditional module-level function definition, class construction, and method calls through one unconditional `self.member = ImportedClass()` assignment in `__init__` or one uniquely assigned local instance. Same-module resolution is limited to module-level callers and rejects duplicate/conditional definitions, competing import or module assignment bindings, and function-local shadowing. The producer never imports or executes workspace modules. Ambiguous or shadowed aliases, conditional instance assignments, dynamic receivers, unresolved methods, and uncertain source bindings produce no callable edge. Unknown edge types are not converted into method calls by the graph builder.

Function-local imports are also supported in a deliberately narrow form: a direct `from module import Class [as Alias]` followed by `Class()` or `Alias()` in the same function statement list, or the same direct `try.body` list, can emit a static constructor edge when the imported class resolves to one current definition in the same workspace. Import and call order is checked by source position, including columns for same-line statements. The edge cites the constructor line as its callsite and retains the supporting import line separately. Duplicate import aliases, writes/deletes, parameters, unresolved or duplicate class definitions, and cross-block import/call pairs remain unresolved. This is static possible wiring only; it does not establish that the constructor ran or that a dialog handler later executed.

Every emitted edge retains its type, derivation, callsite line, caller and target relative paths, workspace roots, source hashes, and definition ranges. Its `static_evidence` is `ast_possible_wiring`; `runtime_observation` is `unknown`. These fields describe a possible static source relationship, not observed execution. The helper has no filesystem, history, telemetry, persistence, daemon-construction, or artifact-writing behavior.

The daemon invokes this producer from its existing scoped runtime-index population after legacy locality anchors are registered. The extra edges enrich the same workspace graph and do not feed legacy runtime anchor registration. Parent history is not an input. A child query must invoke the producer with the child root and child reachable files only.

# PECS MCP integration

Status: experimental, local stdio transport. Seven tools expose code consultation, sourced conversation evidence, and explicit locality-access recording. Client compatibility does not imply that every engineering query has sufficient evidence.

## Architecture

```text
Codex / Claude Code / VS Code / Cursor / Continue / CommandCode
  → newline-delimited JSON-RPC MCP over stdio
  → integrations.pecs_mcp_server (protocol and argument validation)
  → integrations.pecs_service_facade (workspace and response handles)
  → PECSLiteRuntimeAdapter → shared query pipeline and validation gate
```

The daemon remains the filesystem continuity producer. The MCP transport does not scan or regenerate topology artifacts, waive validation, or run a second retrieval engine. One server process is pinned to one service workspace. A consultation may explicitly select that workspace or an existing nested child as its code source; unrelated roots are rejected. If the selected child index is missing or invalid, the service may perform the approved in-memory source-only fallback described below. Parent conversation history and child-code evidence remain separately scoped. `pecs_record_locality_access` is the sole explicit event-writing tool: it appends caller-reported access metadata through the existing chat-history writer, without modifying source code or creating another history store. A VS Code extension source is present but is not packaged or installed by the current workspace installer; no target workspace may claim native open-event capture until installation is verified. No network listener, model API key or extra runtime dependency is required.

The server supports protocol versions `2024-11-05`, `2025-03-26`, `2025-06-18`, and `2025-11-25`, negotiating a supported version. Initialize, send `notifications/initialized`, then list/call tools. It supports ping; unsupported capabilities are not advertised. Stdout contains only protocol messages, stderr diagnostics. EOF closes the process.

Because each server is pinned to one workspace, clients must select the MCP
instance configured for the project being consulted. For example, the PECS
development server cannot consult the sibling Auto-Toc workspace by passing its
path; use Auto-Toc's own PECS server. Beta 2 is nested under Auto-Toc, so it is
selected as a child scope through the Auto-Toc server. The boundary is intentional:
it prevents one workspace's daemon/index from being treated as authority for an
unrelated workspace.

## Tools and result semantics

| Tool | Arguments | Result |
|---|---|---|
| `pecs_consult` | Nonblank `query`; optional `profile` small/medium/large; optional `source_workspace_root` equal to the service workspace or an existing nested child; optional `response_view` | Defaults to bounded JSON `consumer_summary.v1` for compatibility. Request `locality_card.v3` for the ordinary human-readable text projection: up to three wired candidates with full paths/ranges, comparative scores, evidence states, route flowchart, attributed history/source pointers, uncertainty and explicit drill-down handles. Candidate IDs are exact `pecs_projection` selectors; the card includes its projection ID and exact candidate/episode selector commands. JSON `consumer_summary.v2` remains available for legacy consumers. |
| `pecs_consult_validated` | Same, optional finite `acceptance_threshold` from 0 through 1, default 0.70 | Same selected compact MCP view with the unchanged mandatory validation gate |
| `pecs_projection` | Optional `projection_id`; optional one of `candidate_id`, `candidate_offset` / `candidate_limit`, `episode_id`, or the complete `source_thread_id` / `source_turn_id` / `source_message_id` / `source_sha256` set | Full cached response only on explicit selector-free retrieval; otherwise selected candidate/page, episode with incident bounded edges, or hash-verified cited source event |
| `pecs_explain` | Nonblank `query` | Shared CLI explanation; its match-derived confidence is diagnostic, not proof of validity |
| `pecs_health` | None | Artifact readiness, PID presence/liveness, workspace and version |
| `pecs_history_audit` | Optional `query`, `thread_ids`, `limit` (1–100), `offset`, `full_text` | Sourced conversation turns, explicit complete/partial/not-ingested coverage, pagination; no code-owner or bug-status inference |
| `pecs_record_locality_access` | `source`, `signal`, workspace-relative `file`; optional line range, viewed source hash, source timestamp, and IDE event ID | Appends a deduplicated `pecs.locality_access.v1` event to `.pecs/ai_chat_history.json`; it is labeled caller-reported and is not execution or success evidence |

Legacy views use MCP `content: [{"type":"text","text":"<JSON response>"}]`. The explicit `locality_card.v3` view uses the bounded human-readable projection as `content[0].text`; candidate, episode and history detail remain available through the printed selective handles. Tool execution errors use `isError: true`; malformed requests/arguments use JSON-RPC errors. Validation surrender is a **successful diagnostic response**, not an MCP failure and not user/agent rejection evidence. Consumers must inspect evidence states and provenance, and independently verify current source before edits. Structural acceptance does not imply observed application execution.

`locality_card.v1` is an opt-in compact view. It keeps candidate identity,
current source file/range/hash, score semantics, evidence-state gaps,
parent-history feedback episode IDs and cited user messages, uncertainty, and
candidate/diagnostic handles. Parent feedback remains user-reported and is not
linked to a child candidate without an explicit object binding. It does not turn
a missing child index into a score or locality acceptance. Clients that
depend on the existing response shape can omit `response_view` or request
`compact_ordinary.v2`; the v2 serializer remains available.

`consumer_summary.v2` is an opt-in ordinary-consumer view. It preserves v1
unchanged and keeps at most three wired current-source recommendations in a
single small response. Each row gives its full source path and range, a short
SHA-256 citation prefix, comparative score, query/action matches, and any
candidate-specific evidence states. `shared_evidence` applies to every row;
candidate `evidence` entries override those shared states. The Mermaid
flowchart uses cited current routes and callsite lines. Recommended chat reads
remain separately attributed with source pointers and uncertainty; an unbound
report does not become a candidate outcome. Request `candidate_offset` equal
to candidate rank minus one and `candidate_limit = 1` for one candidate's
drill-down; the returned detail contains the full source hash. Candidate scores
order evidence and are not probabilities or acceptance decisions.

When installing MCP into a nested source workspace whose parent already hosts
the project history, use `install_workspace_integration.py --mcp-service-root
<parent-workspace> <child-workspace>`. The server stays pinned to the parent;
consultations pass the child as `source_workspace_root`. This setting is
restricted to the same workspace or an ancestor and preserves the other MCP
servers in client configuration files.

`locality_card.v2` is a separate opt-in wire view; it does not change v1 or the
default response. It keeps up to three navigable file/class/function
candidates, each with a comparative evidence score, matched terms, physical,
topology, runtime, history, outcome, contradiction and causality states, a
current source citation, artifact references, and a selective detail handle.
History reports remain attributed and carry source pointers; an unlinked report
does not become a candidate's outcome. Candidate paging and full diagnostics
remain available through `pecs_projection`. The score orders evidence-backed
candidates and is not probability or locality acceptance.

`locality_card.v3` is the recommended compact MCP text projection. It returns a
readable card rather than serialized diagnostics: candidate rows retain exact
paths/ranges, comparative scores and evidence states; a Mermaid route names
the source-observed callsite; history remains attributed and uncertain; and
projection/candidate/episode selectors permit detail retrieval. Ordinary cards
target approximately 300–700 estimated tokens; complex queries may exceed that
range to preserve material candidates and evidence. The full cached consultation
remains available only through explicit `pecs_projection` retrieval. v1/v2
response shapes remain unchanged.

The approved projection flow and nested-child evidence boundary are documented
in [PECS architecture overview](../../README.md#how-it-works).

The MCP ordinary view preserves response/locality status, a short functional identification, up to three candidate summaries (file/symbol/range/relevance, evidence state, concise history findings, citations and candidate-detail handles), and explicit omitted-candidate counts with a page handle. Candidates without direct candidate-specific evidence are advisory even when their static score is high; low-scoring candidates with cited support remain visible and are marked as evidence-backed advisories when overall locality is insufficient. `locality_assessment.confidence_semantics` identifies relevance as structural query ranking, not probability; `acceptance_status` remains `not_established`. Full validation diagnostics, query internals, candidate-bound evidence and raw history remain behind `pecs_projection(projection_id)` or its exact selectors. Structural relevance scores are not probabilities or edit thresholds; lower support is uncertain and higher support does not replace source verification. The facade/CLI's full structured response and its field semantics are unchanged.

The compact view sets `acceptance_status` to `not_established`; a high static score is not an acceptance claim. Candidate order gives precedence to cited exact candidate-object history and then hash-backed indexed source, while retaining the unchanged `relevance_score` for inspection. An episode counts as exact candidate-object history only when its explicit binding names that candidate; text-mentioned and semantic-relatedness labels remain separate and never establish object identity. `evidence_axis_order` and `evidence_axis_defaults` define each candidate's sparse `evidence_axes` overrides: code source, exact-object history, text-mentioned history, temporal edit association, semantic episode association, user-reported feedback, independent verification, contradictions, and currentness. `evidence_citations` separates current file/range, physical source-object provenance, and topology cluster/artifact pointers; unavailable source-specific citations remain explicit rather than borrowing chat citations. An `unlinked` default means no candidate-specific link was established; it does not assert that the full history contains no such material. User-reported outcomes remain separate from verification (`not_established`). Full source hashes, candidate-bound records, and details remain retrievable with the candidate-page selector.

Exact current source matches may appear in the separate `source_candidates` collection even when static relevance is below threshold or runtime reachability is unknown. These entries are not `runtime_targets`, carry `runtime_status: not_established`, and show a source citation with file/class/function and current range instead of a static score. Their compact detail handle uses the same candidate-page and `candidate_id` selectors. `source_index.state` explicitly reports missing or invalid per-workspace inventories; an explicitly requested child root never falls back to the parent index.

For a nested-child consultation, `workspace_evidence_scope` reports the pinned service root, the requested code root, child-index presence/validity/currentness, and parent-history counts with a small set of exact source-message citations. Parent history is query-matched conversation evidence only; it is not attached to child candidates or transferred as child acceptance/outcome. Child role is `unspecified` unless a user message explicitly names that child and calls it a branch, test, or temporary workspace; the supporting source pointer is returned. When the child index is missing or invalid, PECS may read current Python source inside that child to recover bounded AST localities and source-verified static routes. It preserves the reported child index state, never borrows parent code candidates, and leaves child topology and runtime reachability unknown. A strict no-write consultation performs this recovery without persisting artifacts.

Queries are passed unchanged from the MCP client to the query handler; this is a transport guarantee, not an instruction to forward the raw user prompt. The consumer should first resolve the actual task and construct a concise, task-specific locality question from substantiated facts. Blank consultation queries and unknown arguments are rejected. A client may supply `workspace_root` only when it resolves to the server's pinned workspace. `source_workspace_root` is separate and may name only that root or an existing nested child; paths outside the service root are rejected. Projection handles last only in that process: at most 16 responses and 16 MiB total retained JSON. Restarted, unknown or evicted IDs produce an explicit error, never an unrelated consultation. Responses larger than the cache limit are returned with `projection_cache_status` explaining non-retention. Cached responses preserve their original evidence timestamp/provenance and may be stale.
On every projection retrieval, candidate ranges are compared with the source file
inside the projection's recorded workspace scope. Candidate details preserve the
consultation-time line_range and source pointer for historical inspection, and add
line_range_currentness_at_retrieval, cached_line_range,
cached_source_sha256, current_source_sha256_at_retrieval, and
current_line_range. Consumers should use current_line_range only when the
currentness is verified_unchanged_since_consultation; stale, missing, conflicting,
or out-of-scope source evidence yields no current range. Full cached projections also
qualify each candidate and mark the cached readable text as consultation-time content.
A stale range requires a fresh selective consultation to obtain a new source range;
retrieval never rewrites the cached citation or range.

Use the selective `pecs_projection` selectors for drill-down instead of retrieving the entire cached consultation. A selective request requires an explicit `projection_id` and exactly one selector. In the default summary, use only an advertised candidate detail selector; aliases are listed only when they resolve to the same exact workspace/path/class/function/hash/range. A candidate without an exact retained match is explicitly unavailable and must not be substituted by symbol or filename. Candidate IDs are exact node_id values; candidate pages use `candidate_offset` (default 0) and `candidate_limit` (default 3, maximum 10) to fetch omitted candidate details; episode IDs are exact `episode_id` values. Source requests must provide the exact thread, turn, message, and text hash from a projection citation; PECS pages only that thread until the matching record is found and verifies its hash. Selector-free calls explicitly retrieve the complete cached response for compatibility.

For conversation audits, use an explicit export from an available conversation reader and import it with `python append_ai_chat_history.py <workspace> --import-json <bundle>`. The bundle schema is `pecs.conversation_export.v1`: each thread has `source`, `thread_id`, `title`, `complete`, `turn_count`, and `events` with `turn_id`, `message_id`, `role`, `text`, and numeric `ts`; an optional event `correlation` may carry explicit `object_ids`, `source_hashes`, query, and source-reported outcome. For assistant messages only, PECS also reads a final standalone `<!-- PECS_OBJECT_IDS: <node-id>[,<node-id>...] -->` marker and merges those exact IDs into `correlation.object_ids`. The marker must come from the consumer's returned PECS candidate identity; PECS does not resolve it from filenames, symbols, or prose. This attributes the message to the named candidate without asserting an edit, causality, acceptance, or functional result. The original message and its source pointers remain intact. PECS does not automatically read encrypted desktop-chat files or fetch ChatGPT/Codex tasks. The import validates IDs/counts, deduplicates events, and backs up existing history before updating it. Run `pecs hydrate-workspace <workspace>` after import. `pecs history-audit <workspace> --thread-id <id> --limit 25 --offset 0` reads the same evidence through the CLI. Complete/partial coverage applies to available user/assistant text only; attachments and tool outputs are excluded. Partial/truncated text exports stay marked partial. History evidence does not override code-locality validation and cannot alone establish a fix or current runtime ownership.

`daemon_running` checks the recorded PID, not just the PID file. It may be null when liveness cannot be established; `daemon_identity_verified` remains false because PID reuse is possible. A live process alone does not prove the index is current.

## Install and configure

Install PECS with its documented Python 3.9+ environment. After updating an existing checkout, refresh package entry points with that environment's `python -m pip install -e .`. The module commands below also work with an already editable installation and do not require a PATH-visible `pecs-mcp` launcher.

Preview configurations for all six clients:

```bash
/path/to/PECS/.venv/bin/python -m integrations.pecs_mcp_config "/path/to/workspace"
```

Apply after reviewing the preview:

```bash
/path/to/PECS/.venv/bin/python -m integrations.pecs_mcp_config "/path/to/workspace" --apply
```

On Windows use the environment's `Scripts\python.exe`. Paths containing spaces remain separate JSON/TOML arguments. The helper keeps the virtualenv interpreter path, rather than resolving its symlink to an interpreter without PECS installed. It does not install Python dependencies or start a daemon. Use `--client codex` (repeatable) to configure selected hosts. Installed console aliases are `pecs-mcp` and `pecs-mcp-config`.

| Client | Project file | Server-map key |
|---|---|---|
| Codex CLI, desktop, IDE | `.codex/config.toml` | `[mcp_servers.pecs]` |
| Claude Code | `.mcp.json` | `mcpServers.pecs` |
| CommandCode CLI | Same `.mcp.json` | `mcpServers.pecs`; accepts `type: stdio` |
| VS Code agent/Copilot | `.vscode/mcp.json` | `servers.pecs` |
| Cursor | `.cursor/mcp.json` | `mcpServers.pecs` |
| Continue in VS Code | `.continue/mcpServers/pecs.json` | `mcpServers.pecs` |

Generated configurations contain absolute local interpreter/workspace paths; regenerate on another machine. They are project settings, not changes to global personal configuration. Existing unrelated JSON settings are retained. Existing `pecs` conflicts, invalid JSON/JSONC, unsafe symlink paths or pre-existing TOML MCP configuration that cannot be safely merged are refused; use the preview for a manual merge. TOML comments and unrelated contents are preserved. Full original files and hashes are saved under `backups/pecs-mcp-<timestamp>-<id>/` before mutation, with rollback on a failed write. Existing trust or approval choices are never bypassed.

Open/trust the intended workspace in the host, enable its PECS MCP server and reconnect. For Continue use agent mode with a tool-capable model. Claude Code and CommandCode share one project definition; do not add a second duplicate entry for the same server. Claude Desktop has a separate configuration mechanism and is not Claude Code.

## Verify

First check `python -m integrations.pecs_mcp_server --help`. Then use the client's MCP status/tools view and call `pecs_health`; confirm `workspace` is the intended workspace. Call `pecs_consult` with a concise, task-specific locality question (not the full user request or transcript), inspect validation, then retrieve its `projection_id` in the same session.

A wire session consists of these lines in order, sent to `python -m integrations.pecs_mcp_server /path/to/workspace`:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"manual-check","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"pecs_health","arguments":{}}}
```

Python tests cover protocol lifecycle, real stdio, tool envelopes, input errors, stdout isolation, cache isolation/eviction, client configuration merging/backups and regression boundaries. A real MCP SDK client and a wheel installed outside the source checkout were also exercised during implementation. Native GUI/CLI host sessions and Windows execution are separate integration checks; configuration generation alone does not certify those sessions.

If a host cannot launch, verify its configured interpreter has PECS installed. If tools exist but consultation is inconclusive, inspect evidence and producer freshness; do not weaken validation. Broad feature-owner ambiguity, missing cross-file paths and absent typed application-runtime observations remain engine limitations described in `docs/projection-validation-contract.md`.

## Official configuration and protocol references

Checked 21 September 2026: [MCP lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle), [MCP tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), [Codex](https://developers.openai.com/codex/mcp/), [Claude Code](https://code.claude.com/docs/en/mcp), [VS Code](https://code.visualstudio.com/docs/agents/reference/mcp-configuration), [Cursor](https://cursor.com/docs/mcp), [Continue](https://docs.continue.dev/customize/deep-dives/mcp), [CommandCode](https://commandcode.ai/docs/mcp).

"""Bounded MCP serializer for the opt-in locality_card.v3 view.

The facade retains the complete consultation for selective ``pecs_projection``
drill-down.  This module only shapes the ordinary MCP payload; it does not
change ranking, evidence, candidate selection, or the legacy v1/v2 serializers.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from typing import Any, Dict


MAX_LOCALITY_CARD_V3_BYTES = 2800  # ordinary readable card target, approximately 700 tokens

_PATH_ROLE_LABELS = {
    "test_evidence": "test evidence",
    "backup_path": "backup copy",
    "example_path": "example copy",
    "history_snapshot_path": "history snapshot",
    "migration_copy_path": "migration copy",
    "next_variant_path": "next variant",
}
_PRODUCTION_REACHABILITY_LABELS = {
    "registered_entrypoint_static_route": "registered entrypoint via static route",
    "not_established": "not established",
    "ambiguous_same_symbol_copies": "ambiguous same-symbol copies",
    "another_copy_has_registered_entrypoint_anchor": "another copy has the registered entrypoint",
}

def _safe_inline(value: Any, limit: int = 512) -> str:
    """Bound untrusted display text to one line and visibly encode controls."""
    text = str(value if value is not None else "")
    pieces = []
    for character in text:
        category = unicodedata.category(character)
        if character in "\r\n\t" or category in {"Zl", "Zp"}:
            pieces.append(" ")
        elif category in {"Cc", "Cf", "Cs"}:
            pieces.append(f"\\u{ord(character):04x}")
        else:
            pieces.append(character)
    return " ".join("".join(pieces).split())[:limit]

def _candidate_qualifiers(candidate: Dict[str, Any], *, include_default: bool = False) -> str:
    roles = candidate.get("path_role")
    roles = roles if isinstance(roles, list) else []
    labels = [_PATH_ROLE_LABELS[role] for role in roles
              if isinstance(role, str) and role in _PATH_ROLE_LABELS]
    qualifiers = []
    if labels:
        qualifiers.append("path role=" + ", ".join(labels))
    production = candidate.get("production_reachability")
    if (isinstance(production, str) and production in _PRODUCTION_REACHABILITY_LABELS
            and (include_default or production != "not_established")):
        qualifiers.append("production reachability=" + _PRODUCTION_REACHABILITY_LABELS[production])
    return "; ".join(qualifiers)

def _shared_production_reachability(candidates: list[Dict[str, Any]]) -> str:
    values = [candidate.get("production_reachability") for candidate in candidates
              if isinstance(candidate.get("production_reachability"), str)
              and candidate.get("production_reachability") in _PRODUCTION_REACHABILITY_LABELS]
    if not values or len(set(values)) != 1:
        return ""
    label = _PRODUCTION_REACHABILITY_LABELS[values[0]]
    return f"Production reachability shared by shown candidates: {label}."

_MERMAID_ESCAPE_TABLE = str.maketrans({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
    "|": "&#124;",
    "[": "&#91;",
    "]": "&#93;",
    "{": "&#123;",
    "}": "&#125;",
    "(": "&#40;",
    ")": "&#41;",
    "`": "&#96;",
    "#": "&#35;",
    ";": "&#59;",
})


def _mermaid_escape(value: Any) -> str:
    text = str(value if value is not None else "")
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    return text.translate(_MERMAID_ESCAPE_TABLE)


def _short_flow_label(prefix: str, symbol: Any, limit: int = 24) -> str:
    text = " ".join(str(symbol or "unknown").split())
    text = text.rsplit(".", 1)[-1] or text
    if len(text) > limit:
        text = text[:limit]
    return _mermaid_escape(f"{prefix} {text}".strip())


def compact_locality_card_v3_for_mcp(
    ordinary: Any, *, projection_id: str = "", workspace_root: str = "",
    runtime_log_quality: str = "",
) -> Dict[str, Any]:
    """Return v3 card data for the MCP text renderer.

    Full evidence stays in the session projection.  The inline response keeps
    only the fields needed to compare wired candidates and inspect their cited
    routes; raw text and verbose diagnostics are available from handles.
    """
    if not isinstance(ordinary, dict):
        return _failure()
    try:
        from integrations.pecs_service_facade import PECSServiceFacade

        card = PECSServiceFacade.compact_locality_card_v3(
            ordinary, projection_id, workspace_root or None,
            include_verified_routes=True, include_history_cues=True,
        )
    except Exception:
        return _failure(str(ordinary.get("status") or "unknown"))
    if not isinstance(card, dict):
        return _failure(str(ordinary.get("status") or "unknown"))
    runtime_log_quality = (
        runtime_log_quality if isinstance(runtime_log_quality, str) else ""
    )
    if runtime_log_quality in {"readable", "unavailable", "unknown"} or re.fullmatch(
        r"partial_invalid_records:[1-9][0-9]*", runtime_log_quality
    ):
        card["runtime_log_quality"] = runtime_log_quality

    pid = str(card.get("projection_id") or projection_id)
    reference = {"source": "pecs_projection", "projection_id": pid}
    raw_candidates = card.get("candidates")
    raw_candidates = raw_candidates if isinstance(raw_candidates, list) else []
    routes = card.get("candidate_routes")
    routes = routes if isinstance(routes, dict) else {}
    candidates = []
    for row in raw_candidates[:3]:
        if not isinstance(row, dict):
            continue
        candidate_id = str(row.get("candidate_id") or "")
        if not candidate_id:
            continue
        source = row.get("source") if isinstance(row.get("source"), dict) else {}
        span = source.get("range") if isinstance(source.get("range"), dict) else {}
        evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        score = row.get("score")
        if not (isinstance(score, (int, float)) and not isinstance(score, bool)
                and math.isfinite(score)):
            score = None
        raw_roles = row.get("path_role")
        raw_roles = raw_roles if isinstance(raw_roles, list) else []
        path_roles = [role for role in raw_roles
                      if isinstance(role, str) and role in _PATH_ROLE_LABELS]
        production = row.get("production_reachability")
        if not isinstance(production, str) or production not in _PRODUCTION_REACHABILITY_LABELS:
            production = "not_established"
        detail_id = str(row.get("detail_id") or "")
        detail_ref = row.get("detail_ref") if isinstance(row.get("detail_ref"), dict) else {}
        if not detail_id:
            detail_id = str(detail_ref.get("candidate_id") or "")
        compact = {
            "candidate_id": candidate_id,
            "symbol": _safe_inline(row.get("symbol") or "unknown", 256),
            "score": score,
            "source": {
                "absolute_path": _safe_inline(source.get("absolute_path") or "unknown", 1024),
                "range": {"start": span.get("start"), "end": span.get("end")},
            },
            "source_currentness": str(row.get("source_currentness") or "unknown"),
            "production_reachability": production,
            **({"path_role": path_roles} if path_roles else {}),
            **({"detail_id": _safe_inline(detail_id, 160)} if detail_id else {}),
            "evidence": {
                key: evidence[key]
                for key in ("physical", "topology", "topology_correlation",
                            "static_wiring", "runtime", "history",
                            "verification", "conflicts", "causality")
                if key in evidence
            },
        }
        history_hint = source.get("historical_range_hint")
        history_hint = history_hint if isinstance(history_hint, dict) else {}
        old_span = history_hint.get("range")
        old_span = old_span if isinstance(old_span, dict) else {}
        old_start, old_end = old_span.get("start"), old_span.get("end")
        if (
            history_hint.get("artifact") in {
                ".pecs/source_symbol_index.json",
                ".pecs/continuity/edit_journal.jsonl",
            }
            and history_hint.get("identity_basis") in {
                "unique_same_path_kind_and_qualified_symbol",
                "exact_path_kind_qualified_symbol_and_current_revision",
            }
            and history_hint.get("current_source_reverified") is True
            and isinstance(old_start, int) and not isinstance(old_start, bool)
            and isinstance(old_end, int) and not isinstance(old_end, bool)
            and old_start >= 1 and old_end >= old_start
        ):
            compact["source"]["historical_range_hint"] = {
                "range": {"start": old_start, "end": old_end},
                "label": "prior range hint; current range above is live-verified",
                "citation": history_hint["artifact"],
                **({"event_id": str(history_hint["event_id"])}
                   if isinstance(history_hint.get("event_id"), str)
                   and re.fullmatch(r"edit-[0-9a-f]{64}", history_hint["event_id"])
                   else {}),
            }
        digest = row.get("source_sha256")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            compact["source_sha256"] = digest
        binding = row.get("source_binding")
        binding = binding if isinstance(binding, dict) else {}
        if binding.get("state") not in (None, "single_definition"):
            compact["binding"] = str(binding["state"])
        candidates.append(compact)

    scope = card.get("workspace_evidence_scope")
    scope = scope if isinstance(scope, dict) else {}
    child_index = scope.get("child_code_index")
    child_index = child_index if isinstance(child_index, dict) else {}
    parent_history = scope.get("parent_history")
    parent_history = parent_history if isinstance(parent_history, dict) else {}
    compact_scope = {}
    for key in ("relationship", "source_role", "source_role_basis",
                "cross_workspace_code_link"):
        if scope.get(key) is not None:
            compact_scope[key] = scope[key]
    role_pointer = scope.get("source_role_pointer")
    role_pointer = role_pointer if isinstance(role_pointer, dict) else {}
    role_citation = {
        key: _safe_inline(role_pointer.get(key), 128)
        for key in ("thread_id", "turn_id", "message_id")
        if isinstance(role_pointer.get(key), str) and role_pointer.get(key)
        and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", role_pointer[key])
    }
    digest = role_pointer.get("text_sha256")
    if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        role_citation["text_sha256"] = digest
    if role_citation:
        compact_scope["source_role_pointer"] = role_citation
    if child_index:
        compact_scope["child_code_index"] = {
            key: child_index[key] for key in
            ("state", "topology_ready", "locality_entry_count", "currentness")
            if key in child_index
        }
    if parent_history:
        compact_scope["parent_history"] = {
            key: parent_history[key] for key in
            ("source_state", "indexed_thread_count", "indexed_message_count",
            "matched_message_count", "returned_citation_count", "omitted_message_count",
                "thread_coverage_summary", "low_relevance_unbound_omitted")
            if key in parent_history
        }
        decision_history = parent_history.get("decision_history")
        if isinstance(decision_history, dict):
            compact_scope["parent_history"]["low_relevance_unbound_omitted"] = max(
                int(compact_scope["parent_history"].get(
                    "low_relevance_unbound_omitted"
                ) or 0),
                int(decision_history.get("low_relevance_unbound_omitted") or 0),
            )

    raw_history = card.get("history_evidence")
    raw_history = raw_history if isinstance(raw_history, dict) else {}
    episodes = []
    cue_rows = raw_history.get("cues")
    cue_rows = cue_rows if isinstance(cue_rows, list) else []
    raw_episodes = raw_history.get("episodes")
    raw_episodes = raw_episodes if isinstance(raw_episodes, list) else []
    # Prefer a cited user cue; otherwise keep an episode ID as an explicit
    # drill-down handle without manufacturing a source attribution.
    for cue in cue_rows:
        if not isinstance(cue, dict) or cue.get("source_role") != "user":
            continue
        pointer = cue.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        if cue.get("source_role") == "user" and not pointer.get("role"):
            pointer = {**pointer, "role": "user"}
        if not pointer.get("message_id"):
            continue
        episode_id = str(cue.get("episode_id") or "")
        episodes.append({
            "episode_id": episode_id,
            "reported_outcome": str(cue.get("reported_outcome") or "unclassified"),
            "candidate_binding": str(cue.get("candidate_linkage") or "not_established"),
            "source_pointer": {
                key: pointer[key] for key in
                ("thread_id", "turn_id", "message_id", "text_sha256",
                 "thread_coverage", "role", "text_truncated",
                 "text_hash_scope", "source_text_sha256")
                if pointer.get(key) is not None
            },
        })
        if len(episodes) == 1:
            break
    if not episodes:
        for episode in raw_episodes[:1]:
            if isinstance(episode, dict) and episode.get("episode_id"):
                episode_id = str(episode["episode_id"])
                episodes.append({
                    "episode_id": episode_id,
                    "reported_outcome": str(episode.get("reported_outcome") or "unclassified"),
                    "candidate_binding": str(episode.get("candidate_binding") or "unbound"),
                })

    progress_count = int(raw_history.get("progress_event_count") or 0)
    history = {
        "source_state": str(raw_history.get("source_state") or "unknown"),
        "candidate_linkage": str(raw_history.get("candidate_linkage") or "not_established"),
        "episodes": episodes,
        **({"episodes_omitted": len(raw_episodes) - len(episodes)}
           if len(raw_episodes) > len(episodes) else {}),
        **({"detail_ref": {"selector": "episode_id"}} if pid else {}),
        "progress_event_count": progress_count,
        "progress_notes_omitted": max(
            int(raw_history.get("progress_notes_omitted") or 0),
            len(raw_history.get("progress_notes") or []),
        ),
    }
    history["low_relevance_unbound_omitted"] = max(
        int(((compact_scope.get("parent_history") or {}).get(
            "low_relevance_unbound_omitted"
        ) or 0)),
        int(raw_history.get("low_relevance_unbound_omitted") or 0),
    )
    coverage = raw_history.get("coverage")
    if isinstance(coverage, dict):
        history["coverage"] = {
            key: coverage[key] for key in
            ("source_state", "indexed_thread_count", "indexed_message_count",
             "thread_coverage_summary") if key in coverage
        }
    if progress_count:
        history["progress_notes_handle"] = {
            "tool": "pecs_history_audit",
            "query": _query_from_projection(card.get("human_readable_projection")),
            "full_text": True,
        }

    advisory = card.get("advisory_matches")
    advisory = advisory if isinstance(advisory, dict) else {}
    advisory_summary = {"count": int(advisory.get("count") or 0)}

    # Flowchart labels keep every route step and the exact absolute callsite;
    # the candidate object carries the target's full absolute path and range.
    flow = _flowchart(candidates, routes, label_caller=True)
    human = _human_projection(card, candidates, compact_scope, history, flow, pid)
    if flow and len(human.encode("utf-8")) > MAX_LOCALITY_CARD_V3_BYTES:
        # Preserve the established flowchart and citations at the size boundary.
        flow = _flowchart(candidates, routes)
        human = _human_projection(card, candidates, compact_scope, history, flow, pid)
    source_behavior = card.get("behavioral_evidence")
    behavior_state = "available" if source_behavior else "unknown"
    try:
        result = dict(card)
        result.update({
            "query": str(
                (ordinary.get("canonical_query") or {}).get("issue")
                or (ordinary.get("canonical_query") or {}).get("query")
                or _query_from_projection(card.get("human_readable_projection"))
            ),
            "workspace_evidence_scope": compact_scope,
            "human_readable_projection": human,
            "candidates": candidates,
            "candidate_page_handle": (
                {"source": "pecs_projection", "projection_id": pid,
                 "selector": "candidate_id"}
                if pid else None
            ),
            "candidate_coverage": {
                key: (card.get("candidate_coverage") or {})[key]
                for key in ("total", "returned", "advisory", "omitted", "deferred_unvalidated")
                if key in (card.get("candidate_coverage") or {})
            },
            "advisory_matches": advisory_summary,
            "behavioral_evidence": {
                "state": behavior_state,
                **({"detail_ref": {"projection_id": pid}} if pid else {}),
            },
            "locality_assessment": {
                key: (card.get("locality_assessment") or {})[key]
                for key in ("state", "acceptance_state", "authority", "threshold")
                if key in (card.get("locality_assessment") or {})
            },
            "grounding": {
                key: (card.get("grounding") or {})[key]
                for key in ("state", "weak_match_count")
                if key in (card.get("grounding") or {})
            },
            "history_evidence": history,
        })
        result.pop("candidate_routes", None)
        # Keep the existing top-level v3 keys, while full source/evidence
        # detail remains reachable through the projection handle.
        required_keys = set(card) - {"candidate_routes"}
        for missing in required_keys - set(result):
            result[missing] = None
        if len(human.encode("utf-8")) > MAX_LOCALITY_CARD_V3_BYTES:
            overflow_result = dict(result)
            if pid and not overflow_result.get("projection_id"):
                overflow_result["projection_id"] = pid
            result["human_readable_projection"] = _overflow_card(overflow_result, routes)
        return result
    except (TypeError, ValueError):
        return _failure(str(card.get("status") or "unknown"))


def _query_from_projection(value: Any) -> str:
    first = str(value or "").splitlines()[:2]
    for line in first:
        if line.startswith("Query: "):
            return line[7:512]
    return ""


def _flowchart(
    candidates: list[Dict[str, Any]], routes: Dict[str, Any], *, label_caller: bool = False,
) -> str:
    lines = ["```mermaid", "flowchart LR"]
    added = 0
    for index, candidate in enumerate(candidates, 1):
        choices = routes.get(candidate["candidate_id"])
        if not isinstance(choices, list) or not choices:
            continue
        for route_index, route_value in enumerate(choices, 1):
            route = route_value if isinstance(route_value, dict) else {}
            nodes = route.get("nodes") if isinstance(route.get("nodes"), list) else []
            edges = route.get("edges") if isinstance(route.get("edges"), list) else []
            if len(nodes) < 2 or len(edges) != len(nodes) - 1:
                continue
            labels = []
            for node_index, node in enumerate(nodes):
                if not isinstance(node, dict):
                    labels = []
                    break
                symbol = str(node.get("symbol") or "function")[:60]
                if node_index == len(nodes) - 1:
                    label = f"Candidate {index}: {candidate['symbol']}"
                elif node_index == 0 and label_caller:
                    label = f"Caller: {symbol}"
                else:
                    label = symbol
                labels.append(label)
            if not labels:
                continue
            for edge_index, edge in enumerate(edges):
                if not isinstance(edge, dict):
                    continue
                callsite = str(edge.get("callsite") or "unknown callsite")
                label = f"callsite {callsite}"
                lines.append(
                    f'  r{index}q{route_index}n{edge_index}["{_mermaid_escape(labels[edge_index])}"] '
                    f'-->|{_mermaid_escape(label)}| '
                    f'r{index}q{route_index}n{edge_index + 1}["{_mermaid_escape(labels[edge_index + 1])}"]'
                )
                added += 1
    if not added:
        return ""
    lines.append("```")
    return "\n".join(lines)


def _compact_route_blocks(
    candidates: list[Dict[str, Any]], routes: Dict[str, Any],
) -> list[tuple[str, list[str]]]:
    blocks: list[tuple[str, list[str]]] = []
    for index, candidate in enumerate(candidates, 1):
        choices = routes.get(candidate["candidate_id"])
        if not isinstance(choices, list) or not choices:
            continue
        for route_index, route_value in enumerate(choices, 1):
            route = route_value if isinstance(route_value, dict) else {}
            nodes = route.get("nodes") if isinstance(route.get("nodes"), list) else []
            edges = route.get("edges") if isinstance(route.get("edges"), list) else []
            if len(nodes) < 2 or len(edges) != len(nodes) - 1:
                continue
            labels: list[str] = []
            valid = True
            for node_index, node in enumerate(nodes):
                if not isinstance(node, dict):
                    valid = False
                    break
                if node_index == len(nodes) - 1:
                    symbol = candidate.get("symbol") or "unknown"
                    prefix = f"C{index}R{route_index}"
                elif node_index == 0:
                    symbol = node.get("symbol") or "function"
                    prefix = f"S{index}R{route_index}"
                else:
                    symbol = node.get("symbol") or "function"
                    prefix = f"N{index}R{route_index}.{node_index}"
                labels.append(_short_flow_label(prefix, symbol))
            if not valid or not labels:
                continue
            block_lines: list[str] = []
            for edge_index, edge in enumerate(edges):
                if not isinstance(edge, dict):
                    continue
                callsite = str(edge.get("callsite") or "unknown callsite")
                edge_label = _mermaid_escape(f"static callsite {callsite}")
                block_lines.append(
                    f'  r{index}q{route_index}n{edge_index}["{labels[edge_index]}"] '
                    f'-->|{edge_label}| '
                    f'r{index}q{route_index}n{edge_index + 1}["{labels[edge_index + 1]}"]'
                )
            if block_lines:
                blocks.append((candidate["candidate_id"], block_lines))
    return blocks


def _route_omission_messages(
    count: int, candidate_ids: list[str], projection_id: str,
) -> list[str]:
    if not count:
        return []
    if not projection_id:
        return [f"Static callsite routes omitted={count}; no retained handle for paging."]
    messages = [
        f"Static callsite routes omitted={count}; retrieve by projection_id={projection_id}."
    ]
    ids = [candidate_id for candidate_id in candidate_ids if candidate_id]
    if ids:
        messages.append(
            f"Static callsite routes omitted={count}; candidate_id={','.join(ids)}; "
            f"retrieve by projection_id={projection_id}."
        )
    return messages


def _human_projection(card: Dict[str, Any], candidates: list[Dict[str, Any]],
                      scope: Dict[str, Any], history: Dict[str, Any], flow: str,
                      projection_id: str | None = None) -> str:
    query = _query_from_projection(card.get("human_readable_projection"))
    if projection_id is None:
        projection_id = str(card.get("projection_id") or "")
    locality = card.get("locality_assessment")
    locality = locality if isinstance(locality, dict) else {}
    currentness = card.get("producer_currentness")
    currentness = currentness if isinstance(currentness, dict) else {}
    lines = ["PECS LOCALITY v3", f"Query: {query}"]
    role = str(scope.get("source_role") or "unspecified")
    role_basis = str(scope.get("source_role_basis") or "not_reported")
    lines.append(f"Scope: {scope.get('relationship', 'service_workspace')}; {role}/{role_basis}.")
    role_pointer = scope.get("source_role_pointer") or {}
    if isinstance(role_pointer, dict) and role_pointer.get("message_id"):
        lines.append(
            "Role source: "
            + "/".join(str(role_pointer.get(key) or "unknown")
                        for key in ("thread_id", "turn_id", "message_id"))
            + (f" sha256={role_pointer['text_sha256']}"
               if role_pointer.get("text_sha256") else "")
        )
    child_index = scope.get("child_code_index") or {}
    if child_index:
        lines.append(
            f"Child index: {child_index.get('state', 'unknown')}; "
            f"topology={child_index.get('topology_ready', 'unknown')}; "
            f"entries={child_index.get('locality_entry_count', 'unknown')}; "
            f"artifact_freshness={child_index.get('currentness', 'unknown')}."
        )
    parent_history = scope.get("parent_history") or {}
    if parent_history:
        thread_summary = parent_history.get("thread_coverage_summary") or {}
        lines.append(
            f"Parent history: {parent_history.get('source_state', 'unknown')}; "
            f"{parent_history.get('indexed_thread_count', '?')} threads/"
            f"{parent_history.get('indexed_message_count', '?')} messages; "
            f"{thread_summary.get('complete_threads', '?')} complete/"
            f"{thread_summary.get('partial_threads', '?')} partial; "
            f"{parent_history.get('omitted_message_count', '?')} omitted."
        )
    else:
        history_coverage = history.get("coverage") or {}
        thread_summary = history_coverage.get("thread_coverage_summary") or {}
        if history_coverage:
            lines.append(
                f"History coverage: {history_coverage.get('source_state', 'unknown')}; "
                f"{history_coverage.get('indexed_thread_count', '?')} indexed threads/"
                f"{history_coverage.get('indexed_message_count', '?')} messages; "
                f"{thread_summary.get('complete_threads', '?')} complete/"
                f"{thread_summary.get('partial_threads', '?')} partial."
            )
    lines.append(
        f"Locality={locality.get('state', 'unknown')}; "
        f"accepted={locality.get('acceptance_state', 'not_established')}; "
        f"producer_revision={currentness.get('state', 'unknown')}."
    )
    runtime_log_quality = card.get("runtime_log_quality")
    if runtime_log_quality and runtime_log_quality != "unknown":
        lines.append(
            f"Runtime log quality={_safe_inline(runtime_log_quality, 96)} "
            "(log health only; not candidate execution evidence)."
        )
    history_label = (
        "Child history" if scope.get("relationship") == "nested_child" else "History"
    )
    lines.append(
        f"{history_label}: {history.get('source_state')}; "
        f"candidate linkage={history.get('candidate_linkage')}; cause unverified."
    )
    coverage = card.get("candidate_coverage") or {}
    advisory = card.get("advisory_matches") or {}
    advisory_count = advisory.get("count")
    advisory_text = advisory_count if isinstance(advisory_count, int) else "unknown"
    omitted_count = coverage.get("omitted")
    omitted_text = omitted_count if isinstance(omitted_count, int) else "unknown"
    deferred_count = coverage.get("deferred_unvalidated")
    deferred_text = deferred_count if isinstance(deferred_count, int) else "unknown"
    lines.append(
        f"Coverage: wired shown={len(candidates)}; advisory={advisory_text}; "
        f"space-omitted={omitted_text}; deferred/unvalidated={deferred_text}."
    )
    lines.append("Scores are comparative; candidates need inspection.")
    production_summary = _shared_production_reachability(candidates)
    if production_summary:
        lines.append(production_summary)
    evidence_keys = (
        "physical", "topology", "topology_correlation", "static_wiring",
        "runtime", "history", "verification", "conflicts", "causality",
    )
    evidence_rows = []
    for candidate in candidates:
        evidence = candidate.get("evidence") or {}
        evidence_rows.append({key: evidence.get(key, "unknown") for key in evidence_keys})
    shared_evidence = {}
    if evidence_rows:
        for key in evidence_keys:
            values = [row[key] for row in evidence_rows]
            if all(value == values[0] for value in values):
                shared_evidence[key] = values[0]
    production_values = {
        candidate.get("production_reachability") for candidate in candidates
        if isinstance(candidate, dict) and candidate.get("production_reachability")
        in _PRODUCTION_REACHABILITY_LABELS
    }
    include_default_production = len(production_values) > 1
    if shared_evidence:
        lines.append(
            "Evidence shared by all shown candidates: "
            + "; ".join(f"{key}={value}" for key, value in shared_evidence.items()) + "."
        )
    episodes = history.get("episodes") or []
    for episode in episodes:
        pointer = episode.get("source_pointer") or {}
        if pointer:
            lines.append(
                f"User report episode_id={episode.get('episode_id')}: "
                f"outcome={episode.get('reported_outcome')}; "
                f"binding={episode.get('candidate_binding')}; "
                f"role={pointer.get('role', 'unknown')}; "
                f"source={pointer.get('thread_id')}/{pointer.get('turn_id', 'unknown')}/"
                f"{pointer.get('message_id')}; "
                f"coverage={pointer.get('thread_coverage', 'unknown')}; "
                "verification=not_established; causality=not_established."
            )
            if pointer.get("text_truncated") is True:
                hash_scope = str(pointer.get("text_hash_scope") or "unknown")
                lines.append(f"   Text is truncated; SHA-256 scope={hash_scope}.")
            if pointer.get("text_sha256"):
                lines.append(f"   SHA-256: {pointer['text_sha256']}")
            if pointer.get("source_text_sha256"):
                lines.append(f"   Source-text SHA-256: {pointer['source_text_sha256']}")
            if projection_id:
                lines.append(f"   History detail ID: {episode.get('episode_id')}")
    for index, candidate in enumerate(candidates, 1):
        source = candidate.get("source") or {}
        span = source.get("range") or {}
        source_state = {
            "observed_current_at_consultation": "current@query",
            "verified_current_at_consultation": "current@query",
            "matches_indexed_source": "current@index",
            "stale_source_changed_during_consultation": "stale@query",
        }.get(str(candidate.get("source_currentness") or "unknown"), "unknown")
        digest = candidate.get("source_sha256")
        digest_ref = (
            f" sha={digest[:12]}" if isinstance(digest, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", digest) else ""
        )
        evidence = candidate.get("evidence") or {}
        candidate_evidence = evidence_rows[index - 1] if index <= len(evidence_rows) else {}
        specific_evidence = {
            key: value for key, value in candidate_evidence.items()
            if key not in shared_evidence
        }
        qualifiers = _candidate_qualifiers(
            candidate, include_default=include_default_production
        )
        lines.append(
            f"{index}. Candidate definition: {_safe_inline(candidate.get('symbol'))} — score {candidate.get('score')}; "
            f"{_safe_inline(source.get('absolute_path'), 1024)}:{span.get('start')}-{span.get('end')}; "
            f"src={source_state}{digest_ref}"
            + (f"; {qualifiers}" if qualifiers else "")
            + (
                f"; detail_id={candidate.get('detail_id')}."
                if projection_id and candidate.get("detail_id") else
                "; detail unavailable." if projection_id else "."
            )
        )
        previous = source.get("historical_range_hint")
        previous = previous if isinstance(previous, dict) else {}
        previous_span = previous.get("range")
        previous_span = previous_span if isinstance(previous_span, dict) else {}
        previous_citation = str(previous.get("citation") or "")
        previous_event_id = str(previous.get("event_id") or "")
        if not re.fullmatch(r"edit-[0-9a-f]{64}", previous_event_id):
            previous_event_id = ""
        if (
            previous_citation in {
                ".pecs/source_symbol_index.json",
                ".pecs/continuity/edit_journal.jsonl",
            }
            and isinstance(previous_span.get("start"), int)
            and isinstance(previous_span.get("end"), int)
            and previous.get("label")
            == "prior range hint; current range above is live-verified"
        ):
            lines.append(
                f"   Prior range hint: {previous_span['start']}-{previous_span['end']} "
                f"({previous_citation}"
                + (f" event={previous_event_id}" if previous_event_id else "")
                + "); current range above is live-verified."
            )
        if specific_evidence:
            lines.append("   Evidence: " + "; ".join(
                f"{key}={value}" for key, value in specific_evidence.items()
            ) + ".")
    if history.get("progress_notes_omitted"):
        handle = history.get("progress_notes_handle") or {}
        lines.append(
            f"Notes omitted={history.get('progress_notes_omitted')}; "
            "see pecs_history_audit."
        )
    if history.get("low_relevance_unbound_omitted"):
        lines.append(
            f"Low-relevance unbound history reads omitted="
            f"{history['low_relevance_unbound_omitted']}; available through "
            f"pecs_history_audit query={_query_from_projection(card.get('human_readable_projection'))!r}."
        )
    if flow:
        lines.extend(["Static callsite:", flow])
    omitted_routes = card.get("mermaid_routes_omitted", 0)
    if isinstance(omitted_routes, int) and omitted_routes > 0:
        lines.extend(_route_omission_messages(omitted_routes, [], projection_id)[:1])
    if projection_id:
        lines.append(f"Projection ID: {projection_id}")
        lines.append(
            "Selective details use pecs_projection with this projection_id."
        )
    else:
        lines.append("No retained session projection; selective detail paging is unavailable.")
    return "\n".join(lines)


def locality_card_v3_text(result: Dict[str, Any]) -> str:
    """Render a byte-bounded ordinary v3 card with projection drill-down."""
    if not isinstance(result, dict):
        return _failure().get("human_readable_projection", "PECS projection unavailable.")
    text = str(result.get("human_readable_projection") or "PECS projection unavailable.")
    if len(text.encode("utf-8")) <= MAX_LOCALITY_CARD_V3_BYTES:
        return text
    routes = result.get("candidate_routes")
    return _overflow_card(result, routes if isinstance(routes, dict) else None)


def _overflow_card(result: Dict[str, Any], routes: Dict[str, Any] | None = None) -> str:
    """Rebuild an overlong card from structured evidence without slicing citations."""
    limit = MAX_LOCALITY_CARD_V3_BYTES
    pid = str(result.get("projection_id") or "")
    if len(pid.encode("utf-8")) > 240:
        return "PECS LOCALITY v3 unavailable: projection handle exceeds safe response size."[:limit]
    query = str(result.get("query") or "")
    if not query:
        canonical_query = result.get("canonical_query")
        canonical_query = canonical_query if isinstance(canonical_query, dict) else {}
        query = str(canonical_query.get("issue") or canonical_query.get("query") or "")
    query = " ".join(query.split())
    lines = ["PECS LOCALITY v3 (compact overflow view)"]
    query_limit = 32 if not pid else 80
    if query and len(query.encode("utf-8")) <= query_limit:
        lines.append("Query: " + query)
    elif query:
        excerpt_limit = query_limit - 3
        excerpt = query.encode("utf-8")[:excerpt_limit].decode("utf-8", errors="ignore").rstrip()
        lines.append("Query excerpt: " + excerpt + "…")
    else:
        lines.append("Query omitted for response size.")
    scope = result.get("workspace_evidence_scope")
    scope = scope if isinstance(scope, dict) else {}
    relationship = str(scope.get("relationship") or "service_workspace")
    source_role = str(scope.get("source_role") or "unspecified")
    role_basis = str(scope.get("source_role_basis") or "not_reported")
    scope_line = f"Scope: {relationship}; {source_role}/{role_basis}."
    if len(" ".join(scope_line.split()).encode("utf-8")) <= 260:
        lines.append(" ".join(scope_line.split()))
    child_index = scope.get("child_code_index")
    parent_history = scope.get("parent_history") or {}
    if relationship == "nested_child" and isinstance(parent_history, dict) and parent_history:
        lines.append(
            f"Parent history: {parent_history.get('source_state', 'unknown')}; "
            f"{parent_history.get('indexed_thread_count', '?')} threads/"
            f"{parent_history.get('indexed_message_count', '?')} messages; "
            "separate from child code; candidate links not established."
        )
    if isinstance(child_index, dict):
        child_line = (
            f"Child index: {child_index.get('state', 'unknown')}; "
            f"topology={child_index.get('topology_ready', 'unknown')}; "
            f"entries={child_index.get('locality_entry_count', 'unknown')}; "
            f"artifact_freshness={child_index.get('currentness', 'unknown')}."
        )
        if len(child_line.encode("utf-8")) <= 260:
            lines.append(child_line)
    locality = result.get("locality_assessment") or {}
    lines.append(
        f"Locality={locality.get('state', 'unknown')}; "
        f"accepted={locality.get('acceptance_state', 'not_established')}."
    )
    runtime_log_quality = result.get("runtime_log_quality")
    if runtime_log_quality and runtime_log_quality != "unknown":
        lines.append(
            f"Runtime log quality={_safe_inline(runtime_log_quality, 96)} "
            "(log health only; not candidate execution evidence)."
        )
    coverage = result.get("candidate_coverage") or {}
    advisory = result.get("advisory_matches") or {}
    advisory_count = advisory.get("count")
    advisory_text = advisory_count if isinstance(advisory_count, int) else "unknown"
    omitted_count = coverage.get("omitted")
    omitted_text = omitted_count if isinstance(omitted_count, int) else "unknown"
    deferred_count = coverage.get("deferred_unvalidated")
    deferred_text = deferred_count if isinstance(deferred_count, int) else "unknown"
    base_omitted = coverage.get("omitted")
    base_omitted = (
        base_omitted if isinstance(base_omitted, int)
        and not isinstance(base_omitted, bool) else None
    )
    byte_omitted = 0
    displayed = 0
    displayed_ids: set[str] = set()

    def coverage_line() -> str:
        omitted = base_omitted + byte_omitted if base_omitted is not None else "unknown"
        return (
            f"Coverage: wired shown={displayed}; advisory={advisory_text}; "
            f"space-omitted={omitted}; deferred/unvalidated={deferred_text}."
        )

    lines.append("Scores are comparative; candidates need inspection.")
    candidates = result.get("candidates") or []
    production_summary = _shared_production_reachability(candidates)
    if production_summary:
        lines.append(production_summary)
    evidence_keys = (
        "physical", "topology", "topology_correlation", "static_wiring",
        "runtime", "history",
        "verification", "conflicts", "causality",
    )
    evidence_rows = [
        candidate.get("evidence") if isinstance(candidate, dict)
        and isinstance(candidate.get("evidence"), dict) else {}
        for candidate in candidates
    ]
    shared_evidence = {}
    if evidence_rows:
        for key in evidence_keys:
            values = [row.get(key, "unknown") for row in evidence_rows]
            if all(value == values[0] for value in values):
                shared_evidence[key] = values[0]
    if shared_evidence:
        lines.append("Evidence shared by shown candidates: " + "; ".join(
            f"{key}={value}" for key, value in shared_evidence.items()
        ) + ".")
    if pid:
        footer = [
            f"Projection ID: {pid}",
            "Details: pecs_projection.",
        ]
    else:
        footer = [
            "No retained projection handle; additional detail is unavailable in this CLI response."
        ]

    def fits(rows: list[str], reserve: int = 0) -> bool:
        return len(
            "\n".join([*rows, coverage_line(), *footer]).encode("utf-8")
        ) <= limit - reserve

    omitted = 0
    production_values = {
        candidate.get("production_reachability") for candidate in candidates
        if isinstance(candidate, dict) and candidate.get("production_reachability")
        in _PRODUCTION_REACHABILITY_LABELS
    }
    include_default_production = len(production_values) > 1
    for index, candidate in enumerate(candidates, 1):
        source = candidate.get("source") or {}
        span = source.get("range") or {}
        path = str(source.get("absolute_path") or "")
        identity = str(candidate.get("detail_id") or "")
        qualifiers = _candidate_qualifiers(
            candidate, include_default=include_default_production
        )
        row = (
            f"{index}. Candidate definition: {_safe_inline(candidate.get('symbol'))}; "
            f"score={candidate.get('score')}; "
            f"{_safe_inline(path, 1024)}:{span.get('start')}-{span.get('end')}"
            + (f"; {qualifiers}" if qualifiers else "")
            + (f"; detail_id={identity}" if pid and identity else "")
            + ("; detail unavailable" if pid and not identity else "")
            + (
                f"; score {candidate.get('score')} is comparative"
                if index == 1 else ""
            )
        )
        if not fits([*lines, row], 160):
            omitted += 1
            byte_omitted += 1
            continue
        lines.append(row)
        displayed += 1
        displayed_ids.add(candidate.get("candidate_id", ""))
        evidence = candidate.get("evidence") or {}
        specific = {
            key: evidence.get(key, "unknown") for key in evidence_keys
            if evidence.get(key, "unknown") != shared_evidence.get(key, object())
        }
        if specific:
            evidence_line = "   Evidence: " + "; ".join(
                f"{key}={value}" for key, value in specific.items()
            )
            if fits([*lines, evidence_line], 160):
                lines.append(evidence_line)

    blocks = _compact_route_blocks(candidates, routes if isinstance(routes, dict) else {})
    upstream_omitted = result.get("mermaid_routes_omitted", 0)
    if not isinstance(upstream_omitted, int) or upstream_omitted < 0:
        upstream_omitted = 0
    if blocks or upstream_omitted:
        fence_open = ["Static callsite:", "```mermaid", "flowchart LR"]
        fence_close = ["```"]
        eligible = [
            index for index, (cid, _) in enumerate(blocks) if cid in displayed_ids
        ]

        def fit_route_section(selected: set[int]) -> list[str] | None:
            kept = [
                edge for index, (_, edges) in enumerate(blocks) if index in selected
                for edge in edges
            ]
            section = [*fence_open, *kept, *fence_close] if kept else []
            omitted_ids = [
                cid for index, (cid, _) in enumerate(blocks) if index not in selected
            ]
            omitted_count = upstream_omitted + len(omitted_ids)
            if not omitted_count:
                return section if fits([*lines, *section]) else None
            messages = _route_omission_messages(
                omitted_count, [] if upstream_omitted else list(dict.fromkeys(omitted_ids)), pid,
            )
            if pid and not selected:
                # Keep the count if only the footer has room for the handle.
                messages.append(f"Static callsite routes omitted={omitted_count}.")
            for message in messages:
                if fits([*lines, *section, message]):
                    return [*section, message]
            return None

        route_section = fit_route_section(set(eligible))
        if route_section is None:
            selected: set[int] = set()
            covered: set[str] = set()
            route_section = fit_route_section(selected) or []
            # Give each displayed candidate a route before fitting extras.
            for first_pass in (True, False):
                for index in eligible:
                    cid, _ = blocks[index]
                    if index in selected or (first_pass and cid in covered):
                        continue
                    trial = fit_route_section(selected | {index})
                    if trial is not None:
                        selected.add(index)
                        covered.add(cid)
                        route_section = trial
        lines.extend(route_section)

    history = result.get("history_evidence") or {}
    episodes = history.get("episodes") or []
    for episode in episodes:
        pointer = episode.get("source_pointer") or {}
        citation = (
            f"User report episode_id={episode.get('episode_id')}: "
            f"outcome={episode.get('reported_outcome')}; "
            f"binding={episode.get('candidate_binding')}; "
            f"role={pointer.get('role', 'unknown')}; "
            f"source={pointer.get('thread_id')}/{pointer.get('turn_id')}/"
            f"{pointer.get('message_id')}; coverage={pointer.get('thread_coverage')}; "
            "verification=not_established; causality=not_established."
        )
        reserve = 140 if omitted else 0
        if fits([*lines, citation], reserve):
            lines.append(citation)
            history_detail = f"History detail ID: {episode.get('episode_id')}"
            if pid and fits([*lines, history_detail], reserve):
                lines.append(history_detail)
            if pointer.get("text_truncated") is True:
                hash_scope = str(pointer.get("text_hash_scope") or "unknown")
                truncated = f"Text is truncated; SHA-256 scope={hash_scope}."
                if fits([*lines, truncated], reserve):
                    lines.append(truncated)
            text_hash = pointer.get("text_sha256") or pointer.get("source_text_sha256")
            if isinstance(text_hash, str) and re.fullmatch(r"[0-9a-fA-F]{64}", text_hash):
                hash_line = f"History SHA-256: {text_hash}"
                if fits([*lines, hash_line], reserve):
                    lines.append(hash_line)
    if omitted:
        if pid:
            omitted_messages = [
                f"Candidates omitted={omitted}; retrieve by projection_id={pid}.",
                f"Candidates omitted={omitted}; project={pid}.",
            ]
        else:
            omitted_messages = [
                f"Candidates omitted={omitted}; no retained projection handle for paging."
            ]
        for message in omitted_messages:
            if fits([*lines, message]):
                lines.append(message)
                break
    lines.append(coverage_line())
    text = "\n".join([*lines, *footer])
    if len(text.encode("utf-8")) <= limit:
        return text
    # Keep the handle and explicit omission state if unusually long identity fields
    # leave no room for every requested detail.
    if pid:
        fallback = (
            "PECS LOCALITY v3 overflow; candidate details omitted for response size. "
            f"Retrieve full candidates, paths, citations and routes with projection_id={pid}."
        )
    else:
        fallback = (
            "PECS LOCALITY v3 overflow; candidate details omitted for response size; "
            "no retained projection handle is available."
        )
    if len(fallback.encode("utf-8")) <= limit:
        return fallback
    return "PECS LOCALITY v3 overflow; details omitted."[:limit]


def _failure(status: str = "failed", message: str = "PECS could not safely create the compact locality card.") -> Dict[str, Any]:
    return {
        "response_view": "locality_card.v3", "projection_id": None, "status": status,
        "locality_assessment": {"state": "insufficient_locality", "acceptance_state": "not_established"},
        "implementation_candidate_state": "none_supported",
        "grounding": {"state": "insufficient"},
        "score_semantics": "comparative_not_probability",
        "producer_currentness": {"state": "unknown"},
        "workspace_evidence_scope": {}, "human_readable_projection": message,
        "candidates": [], "advisory_matches": {"count": 0, "reasons": []},
        "behavioral_evidence": {"state": "unknown"},
        "candidate_coverage": {"total": 0, "returned": 0, "advisory": 0, "omitted": 0},
        "candidate_page_handle": None,
        "history_evidence": {"source_state": "unknown", "candidate_linkage": "not_established"},
        "mermaid_routes_omitted": 0,
    }

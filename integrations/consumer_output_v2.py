"""Compact evidence-backed consumer projection v2; v1 remains unchanged."""
from __future__ import annotations

import html
import json
import math
from pathlib import Path
from typing import Any, Dict

from integrations.consumer_output import MAX_CANDIDATES, MAX_CONSUMER_RESPONSE_BYTES


def _progress_note_is_relevant(note: Dict[str, Any], query: str,
                               candidate_ids: set[str]) -> bool:
    """Keep explicit candidate notes or unbound notes tied to query behavior.

    Semantic similarity is still useful for finding notes in the history
    audit, but by itself is too weak for inclusion in the ordinary projection.
    Unbound notes need both a specific shared subject and the same recognized
    action in query and note. Full text remains available through history audit.
    """
    binding = note.get("candidate_binding")
    if isinstance(binding, dict):
        binding_state = str(binding.get("state") or "")
        bound_ids = binding.get("object_ids") or binding.get("candidate_ids") or []
    else:
        binding_state = str(binding or "")
        bound_ids = []
    bound_ids = bound_ids if isinstance(bound_ids, (list, tuple, set)) else []
    bound_ids = set(str(value) for value in bound_ids if value)
    note_ids = note.get("candidate_ids")
    if isinstance(note_ids, (list, tuple, set)):
        bound_ids.update(str(value) for value in note_ids if value)
    exact_binding = binding_state in {
        "bound", "candidate_bound", "exact_candidate_ids_present",
        "exact_object_ids_present",
    }
    if exact_binding and bound_ids.intersection(candidate_ids):
        return True

    summary = str(note.get("summary") or "")
    if not query.strip() or not summary:
        return False
    try:
        from pecs_query.query_parser import QueryParser, query_term_roles

        query_parse = QueryParser.parse(query)
        note_parse = QueryParser.parse(summary)
        query_roles = query_term_roles(query_parse.terms, raw_query=query)
        note_roles = query_term_roles(note_parse.terms, raw_query=summary)
    except Exception:
        return False
    shared_subjects = (
        set(query_roles.get("positive_functional_subjects") or [])
        & set(note_roles.get("positive_functional_subjects") or [])
    )
    # Two shared concepts, a long qualified identifier, or a recognized
    # acronym make a lexical subject match specific enough for a small card.
    query_acronyms = set(getattr(query_parse, "acronym_compounds", {}) or {})
    clear_subject = (
        len(shared_subjects) >= 2
        or any(len(term) >= 12 for term in shared_subjects)
        or bool(shared_subjects & query_acronyms)
    )
    shared_actions = (
        set(query_roles.get("actions") or [])
        & set(note_roles.get("actions") or [])
    )
    return clear_subject and bool(shared_actions)


def compact_consult_result_v2(ordinary: Any, *, projection_id: str = "", workspace_root: str = "") -> Dict[str, Any]:
    """Return at most three current, wired candidates with concise citations."""
    if not isinstance(ordinary, dict):
        return _failure()
    status = str(ordinary.get("status") or "unknown")
    try:
        from integrations.pecs_service_facade import PECSServiceFacade
        card = PECSServiceFacade.compact_locality_card_v3(
            ordinary, projection_id, workspace_root or None,
            include_verified_routes=True, include_history_cues=True,
        )
    except Exception:
        return _failure(status)
    if not isinstance(card, dict):
        return _failure(status)

    raw = card.get("candidates") if isinstance(card.get("candidates"), list) else []
    routes = card.get("candidate_routes") if isinstance(card.get("candidate_routes"), dict) else {}
    scope = card.get("workspace_evidence_scope") if isinstance(card.get("workspace_evidence_scope"), dict) else {}
    candidates, nodes, edges = [], {}, []
    candidate_route_ids = []
    omitted_unwired = 0
    for row in raw:
        if not isinstance(row, dict):
            continue
        candidate_id = str(row.get("candidate_id") or "")
        candidate_routes = routes.get(candidate_id)
        candidate_routes = candidate_routes if isinstance(candidate_routes, list) else []
        # A locality recommendation requires a current, directed static route.
        if not candidate_routes:
            omitted_unwired += 1
            continue
        source = row.get("source") if isinstance(row.get("source"), dict) else {}
        span = source.get("range") if isinstance(source.get("range"), dict) else {}
        path, symbol = source.get("absolute_path"), row.get("symbol")
        start, end = span.get("start"), span.get("end")
        if (not isinstance(path, str) or not path or not isinstance(symbol, str) or not symbol
                or not isinstance(start, int) or start < 1 or not isinstance(end, int) or end < start):
            omitted_unwired += 1
            continue
        rank = len(candidates) + 1
        evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        terms = row.get("term_coverage") if isinstance(row.get("term_coverage"), dict) else {}
        score = row.get("score")
        item: Dict[str, Any] = {
            "rank": rank,
            "support": str(row.get("tier") or "unverified"),
            "symbol": symbol,
            "source": f"{path}:{start}-{end}",
            "score": score if isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(score) else None,
            "evidence": {
                key: evidence[key]
                for key in ("physical", "topology", "runtime", "history", "verification", "conflicts", "causality")
                if evidence.get(key) is not None
            },
            "query_terms": [str(v)[:48] for v in (terms.get("matched") or [])[:3] if isinstance(v, str)],
        }
        source_hash = source.get("sha256")
        if isinstance(source_hash, str) and source_hash:
            # The consultation verified the full current-source hash; keep a
            # short citation here and the exact digest in selective detail.
            item["sha256_prefix"] = source_hash[:16]
        operation_hits = terms.get("operation_hits")
        if isinstance(operation_hits, list) and operation_hits:
            item["supported_operation"] = str(operation_hits[0])[:64]
        action_hits = terms.get("source_action_hits")
        if isinstance(action_hits, list) and action_hits:
            item["static_calls"] = [str(v)[:48] for v in action_hits[:2] if isinstance(v, str)]
        missing_actions = terms.get("missing_required_actions")
        if isinstance(missing_actions, list) and missing_actions:
            item["missing_actions"] = [str(v)[:48] for v in missing_actions[:2] if isinstance(v, str)]
        binding = row.get("source_binding")
        if isinstance(binding, dict) and binding.get("state") not in {None, "single_definition"}:
            item["binding"] = str(binding["state"])[:40]
            if binding.get("shadowed_by"):
                item["shadowed_by"] = str(binding["shadowed_by"])[:120]
        candidates.append(item)
        candidate_route_ids.append(candidate_id)

        # Candidate rows contain the target's full path/range/hash. The graph
        # adds exact caller ranges and absolute callsite citations.
        # Keep the ordinary graph readable and bounded: one verified route
        # per candidate is enough to establish wiring here. Selective candidate
        # detail retains every additional route for targeted inspection.
        for route_index, route in enumerate(candidate_routes[:1]):
            route_nodes = route.get("nodes") if isinstance(route, dict) else None
            route_edges = route.get("edges") if isinstance(route, dict) else None
            if not isinstance(route_nodes, list) or len(route_nodes) < 2 or not isinstance(route_edges, list) or not route_edges:
                continue
            caller = route_nodes[0] if isinstance(route_nodes[0], dict) else {}
            edge = route_edges[0] if isinstance(route_edges[0], dict) else {}
            caller_id = str(caller.get("node_id") or f"caller-{rank}-{route_index}")
            caller_key = next((key for key, value in nodes.items() if value[0] == caller_id), None)
            if caller_key is None:
                caller_key = f"s{len(nodes)}"
                caller_range = caller.get("range") if isinstance(caller.get("range"), dict) else {}
                span_text = f":{caller_range.get('start')}-{caller_range.get('end')}" if caller_range.get("start") and caller_range.get("end") else ""
                nodes[caller_key] = (caller_id, f"{caller.get('symbol') or 'caller'}{span_text}".strip())
            target_key = f"c{rank}"
            nodes[target_key] = (
                target_key,
                f"#{rank} {symbol} [{start}-{end}]",
            )
            callsite = str(edge.get("callsite") or "")
            if callsite:
                try:
                    root = str(scope.get("source_workspace") or workspace_root or "")
                    call_file, separator, call_line = callsite.rpartition(":")
                    if root and separator and call_line.isdigit():
                        resolved_call = Path(call_file).resolve()
                        relative_call = resolved_call.relative_to(Path(root).resolve()).as_posix()
                        if resolved_call == Path(path).resolve():
                            relative_call = Path(relative_call).name
                        callsite = f"{relative_call}:{call_line}"
                except (OSError, RuntimeError, ValueError):
                    pass
                edges.append((caller_key, html.escape(callsite, quote=True), target_key))

    coverage = card.get("candidate_coverage") if isinstance(card.get("candidate_coverage"), dict) else {}
    try:
        total, advisory = max(0, int(coverage.get("total") or len(raw))), max(0, int(coverage.get("advisory") or 0))
    except (TypeError, ValueError, OverflowError):
        total, advisory = len(raw), 0
    wired_total = max(len(candidates), total - advisory)
    omitted = max(0, wired_total - len(candidates)) + omitted_unwired
    evidence_axes = ("physical", "topology", "runtime", "history", "verification", "conflicts", "causality")
    shared_evidence = {}
    if candidates:
        for axis in evidence_axes:
            if axis == "history":
                continue
            values = [row.get("evidence", {}).get(axis) for row in candidates]
            if values and values[0] is not None and all(value == values[0] for value in values):
                shared_evidence[axis] = values[0]
                for row in candidates:
                    row["evidence"].pop(axis, None)
        for row in candidates:
            if not row.get("evidence"):
                row.pop("evidence", None)
    child_index = scope.get("child_code_index") if isinstance(scope.get("child_code_index"), dict) else {}
    history = card.get("history_evidence") if isinstance(card.get("history_evidence"), dict) else {}
    canonical = ordinary.get("canonical_query") if isinstance(ordinary.get("canonical_query"), dict) else {}
    query_text = " ".join(str(canonical.get("issue") or canonical.get("query") or "not supplied").split())
    if len(query_text) > 160:
        query_text = query_text[:157].rstrip() + "..."
    summary: Dict[str, Any] = {
        "query": query_text,
        "locality": (card.get("locality_assessment") or {}).get("state", "unknown"),
        "score_semantics": "comparative_not_probability",
        "producer_currentness": (card.get("producer_currentness") or {}).get("state", "unknown"),
        "scope": {
            "relationship": scope.get("relationship", "service_workspace"),
            "role": scope.get("source_role", "unspecified"),
            "role_basis": scope.get("source_role_basis", "not_reported"),
            "child_index": child_index.get("state", "not_applicable"),
            "history": (
                ("parent_workspace:" if history.get("source_scope") == "parent_workspace" else "workspace:")
                + str(history.get("source_state", "unknown"))
            ),
        },
        "candidates": candidates[:MAX_CANDIDATES],
        **({"shared_evidence": shared_evidence,
            "evidence_scope": "Shared evidence applies to every candidate unless overridden."}
           if shared_evidence else {}),
        "candidate_coverage": {
            "omitted": omitted,
            **({"advisory": advisory} if advisory else {}),
        },
        "history": {
            "candidate_linkage": history.get("candidate_linkage", "not_established"),
            "verification": "user_reported_unverified",
            "causality": "not_established",
            **({
                "progress_note_state": str(history.get("progress_note_state"))[:40],
            } if history.get("progress_note_state") is not None else {}),
        },
    }
    additional_route_count = sum(
        max(0, len(value) - 1)
        for value in routes.values()
        if isinstance(value, list)
    )
    if additional_route_count:
        summary["additional_route_count"] = additional_route_count
    cues = history.get("cues") if isinstance(history.get("cues"), list) else []
    reads = []
    omitted_episode_ids = []
    for cue in cues:
        if not isinstance(cue, dict) or cue.get("source_role") != "user":
            continue
        pointer = cue.get("source_pointer") if isinstance(cue.get("source_pointer"), dict) else {}
        if not pointer.get("message_id"):
            continue
        if reads:
            omitted_episode_ids.append(str(cue.get("episode_id") or "")[:80])
            continue
        reads.append({
            "episode_id": str(cue.get("episode_id") or "")[:80],
            "outcome": str(cue.get("reported_outcome") or "unclassified")[:48],
            "candidate_linkage": str(cue.get("candidate_linkage") or "not_established")[:40],
            **({"reason": ", ".join(str(value) for value in cue["source_match"][:3])[:80]}
               if isinstance(cue.get("source_match"), list) and cue["source_match"] else {}),
            "source": {key: str(pointer[key])[:128] for key in ("thread_id", "turn_id", "message_id", "text_sha256") if pointer.get(key)},
        })
    if reads:
        summary["recommended_chat_reads"] = reads
    if len(cues) > len(reads):
        summary["additional_history_reads"] = len(cues) - len(reads)
        if projection_id and omitted_episode_ids:
            summary["history_detail"] = {"selector": "episode_id", "episode_ids": omitted_episode_ids[:2]}

    progress_notes = history.get("progress_notes") if isinstance(history.get("progress_notes"), list) else []
    projected_candidate_ids = set(candidate_route_ids[:MAX_CANDIDATES])
    eligible_progress_notes = [
        note for note in progress_notes
        if isinstance(note, dict) and _progress_note_is_relevant(
            note, str(canonical.get("issue") or canonical.get("query") or ""),
            projected_candidate_ids,
        )
    ]
    omitted_progress_note_count = len(progress_notes) - len(eligible_progress_notes)
    if omitted_progress_note_count:
        summary["progress_notes_omitted"] = omitted_progress_note_count
    if eligible_progress_notes:
        note = eligible_progress_notes[0]
        if isinstance(note, dict):
            pointer = note.get("source_pointer") if isinstance(note.get("source_pointer"), dict) else {}
            if pointer.get("event_id") and pointer.get("artifact"):
                summary["related_progress_notes"] = [{
                    "summary": _bounded_preview(note.get("summary"), 220),
                    "relevance": note.get("relevance"),
                    "source_scope": str(note.get("source_scope") or "workspace")[:32],
                    "candidate_binding": str(note.get("candidate_binding") or "unbound")[:32],
                    "source": {
                        key: pointer[key]
                        for key in ("artifact", "event_id", "workspace_root", "source", "text_sha256", "pointer_basis")
                        if pointer.get(key)
                    },
                    "outcome": "not_classified",
                    "causality": "not_established",
                }]

    def refresh_flowchart() -> None:
        if not edges:
            summary.pop("flowchart", None)
            return
        lines = ["flowchart LR"]
        for source, label, target in edges:
            source_label = html.escape(nodes[source][1], quote=True)
            target_label = html.escape(nodes[target][1], quote=True)
            lines.append(f'  {source}["{source_label}"] -->|{label}| {target}["{target_label}"]')
        summary["flowchart"] = "```mermaid\n" + "\n".join(lines) + "\n```"

    refresh_flowchart()
    result = {"response_view": "consumer_summary.v2", "status": status,
              "projection_id": projection_id or None, "projection": summary}
    if not candidates:
        result["message"] = "No wired, current candidate was established from available evidence."
    def size() -> int:
        return len(json.dumps(result, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))
    if size() > MAX_CONSUMER_RESPONSE_BYTES and result["projection"].get("related_progress_notes"):
        removed_progress_notes = len(result["projection"].get("related_progress_notes") or [])
        result["projection"].pop("related_progress_notes", None)
        result["projection"]["progress_notes_omitted"] = (
            int(result["projection"].get("progress_notes_omitted") or 0)
            + removed_progress_notes
        )
        history_summary = result["projection"].get("history")
        if isinstance(history_summary, dict):
            history_summary.pop("progress_note_state", None)
    if size() > MAX_CONSUMER_RESPONSE_BYTES and len(result["projection"]["candidates"]) > 1:
        while size() > MAX_CONSUMER_RESPONSE_BYTES and len(result["projection"]["candidates"]) > 1:
            removed = result["projection"]["candidates"].pop()
            rank = removed.get("rank")
            target_key = f"c{rank}" if isinstance(rank, int) else ""
            edges[:] = [edge for edge in edges if edge[2] != target_key]
            if candidate_route_ids:
                candidate_route_ids.pop()
            result["projection"]["candidate_coverage"]["omitted"] += 1
            refresh_flowchart()
        additional_route_count = sum(
            max(0, len(routes.get(candidate_id, [])) - 1)
            for candidate_id in candidate_route_ids
            if isinstance(routes.get(candidate_id), list)
        )
        if additional_route_count:
            result["projection"]["additional_route_count"] = additional_route_count
        else:
            result["projection"].pop("additional_route_count", None)
    if size() > MAX_CONSUMER_RESPONSE_BYTES and result["projection"].get("recommended_chat_reads"):
        result["projection"].pop("recommended_chat_reads", None)
        result["projection"]["recommended_chat_reads_omitted"] = len(reads)
    if size() > MAX_CONSUMER_RESPONSE_BYTES:
        return _failure(status)
    return result


def _failure(status: str = "failed") -> Dict[str, Any]:
    return {"response_view": "consumer_summary.v2", "status": status, "projection": {"candidates": [], "candidate_coverage": {"returned": 0}}, "message": "PECS could not safely create the compact evidence projection."}


def _bounded_preview(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    prefix = text[:max(1, limit - 1)].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (prefix or text[:max(1, limit - 1)].rstrip()) + "…"

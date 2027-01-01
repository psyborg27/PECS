"""Bounded transport summaries for ordinary PECS consultations."""
from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, Optional

MAX_CONSUMER_RESPONSE_BYTES = 3_000
MAX_CANDIDATES = 3
_EVIDENCE_AXES = ("physical", "topology", "runtime", "history", "verification", "conflicts", "causality")


def _term_coverage(value: Any) -> Dict[str, Any]:
    value = value if isinstance(value, dict) else {}
    matched = value.get("matched") if isinstance(value.get("matched"), list) else []
    unmatched = value.get("unmatched") if isinstance(value.get("unmatched"), list) else []
    samples = [term for term in matched[:3] if isinstance(term, str) and len(term.encode("utf-8")) <= 80]
    source_action_hits = value.get("source_action_hits") if isinstance(value.get("source_action_hits"), list) else []
    missing_actions = value.get("missing_required_actions") if isinstance(value.get("missing_required_actions"), list) else []
    return {
        "matched_count": len(matched),
        "matched_examples": samples,
        "matched_examples_omitted": max(0, len(matched) - len(samples)),
        "unmatched_count": len(unmatched),
        **({"static_source_call_matches": [
            term for term in source_action_hits[:2]
            if isinstance(term, str) and len(term.encode("utf-8")) <= 32
        ]} if source_action_hits else {}),
        **({"missing_required_actions": [
            term for term in missing_actions[:2]
            if isinstance(term, str) and len(term.encode("utf-8")) <= 32
        ]} if missing_actions else {}),
    }


def _brief_axis(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_brief_axis(item) for item in value[:3] if isinstance(item, (str, int, float, bool))]
    if isinstance(value, dict):
        selected = {}
        for key in ("state", "reason", "status", "source_state", "candidate_linkage", "causality"):
            item = value.get(key)
            if isinstance(item, (str, int, float, bool)):
                selected[key] = item
        return selected or "reported; details omitted"
    return "reported; details omitted"


def _candidate_summary(row: Dict[str, Any], routes: Dict[str, Any], detail: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    candidate_id = row.get("candidate_id")
    symbol = row.get("symbol")
    source = row.get("source") if isinstance(row.get("source"), dict) else {}
    path = source.get("absolute_path")
    if not all(isinstance(value, str) and value for value in (candidate_id, symbol, path)):
        return None
    result: Dict[str, Any] = {
        "candidate_id": candidate_id,
        "support": row.get("tier") or "unverified",
        "symbol": symbol,
        "source": {
            "path": path,
            "range": source.get("range"),
            "sha256": source.get("sha256"),
        },
        "score": row.get("score") if isinstance(row.get("score"), (int, float)) and math.isfinite(row.get("score")) else None,
        "score_semantics": "comparative, not probability",
        "role": row.get("role") or "unspecified",
        "wiring": row.get("wiring") or "unverified",
        **({"production_reachability": str(row["production_reachability"])[:72]}
           if isinstance(row.get("production_reachability"), str)
           and row.get("production_reachability") != "not_established" else {}),
        "term_coverage": _term_coverage(row.get("term_coverage")),
        "source_binding": row.get("source_binding") or {"state": "not_reported"},
        "evidence": {
            axis: _brief_axis((row.get("evidence") or {}).get(axis))
            for axis in _EVIDENCE_AXES
            if isinstance(row.get("evidence"), dict) and (row.get("evidence") or {}).get(axis) is not None
        },
    }
    result["detail"] = detail
    roles = row.get("path_role")
    if isinstance(roles, list) and roles:
        result["path_role"] = roles
    reads = row.get("history_reads")
    if isinstance(reads, list):
        compact_reads = []
        for read in reads[:1]:
            if not isinstance(read, dict):
                continue
            pointer = read.get("source_pointer")
            if not isinstance(pointer, dict) or not pointer.get("message_id"):
                continue
            compact_read = {
                "episode_id": str(read.get("episode_id") or "")[:80],
                "association": str(read.get("association_type") or "unknown")[:48],
                "reported_outcome": str(read.get("reported_outcome") or "association_only")[:56],
                "outcome_scope": str(read.get("outcome_scope") or "unknown")[:72],
                "source_pointer": {
                    key: str(pointer[key])[:96]
                    for key in ("thread_id", "turn_id", "message_id", "text_sha256", "sha256")
                    if isinstance(pointer.get(key), str) and pointer[key]
                },
                "identity": str(read.get("identity") or "not_established")[:40],
                "causality": str(read.get("implementation_causality") or "not_established")[:40],
                "verification": str(read.get("independent_verification") or "not_established")[:40],
                "uncertainty": str(read.get("uncertainty") or "Association is not proof of an edit or outcome.")[:180],
            }
            compact_typed_events = [
                {
                    "event_id": str(event.get("event_id") or "")[:80],
                    "event_type": str(event.get("event_type") or "")[:40],
                    "label": str(event.get("source_reported_label") or "unknown")[:48],
                    "pairing": (event.get("exact_pairing") or {}).get("basis")
                    if isinstance(event.get("exact_pairing"), dict) else "unknown",
                    "source_pointer": {
                        key: str((event.get("source_pointer") or {})[key])[:96]
                        for key in ("file", "line", "event_hash")
                        if isinstance(event.get("source_pointer"), dict)
                        and (event.get("source_pointer") or {}).get(key) is not None
                    },
                    "candidate_binding": "unbound",
                    "causality": "not_established",
                    "verification": "not_established",
                }
                for event in (
                    read.get("typed_evidence_events")
                    if isinstance(read.get("typed_evidence_events"), list) else []
                )[:1]
                if isinstance(event, dict)
            ]
            if compact_typed_events:
                compact_read["typed_evidence_events"] = compact_typed_events
            compact_reads.append(compact_read)
        if compact_reads:
            result["history_reads"] = compact_reads
    verified_routes = routes.get(candidate_id)
    if isinstance(verified_routes, list) and verified_routes:
        route = verified_routes[0]
        if isinstance(route, dict) and isinstance(route.get("edges"), list) and len(route["edges"]) <= 5:
            result["directed_route"] = route
        else:
            result["directed_route_state"] = "omitted_by_summary_limit"
    else:
        result["directed_route_state"] = (
            "unavailable_in_compact_evidence"
            if "static_route:" in str(row.get("wiring") or "")
            else "not_established"
        )
    return result


def _deduplicate_candidate_history_reads(
    candidates: list[Dict[str, Any]],
) -> list[Dict[str, Any]]:
    """Share identical source citations while preserving per-candidate episode links."""
    reads: list[Dict[str, Any]] = []
    by_key: Dict[tuple[str, ...], Dict[str, Any]] = {}
    for candidate in candidates:
        raw_reads = candidate.pop("history_reads", [])
        references = []
        for row in raw_reads[:1] if isinstance(raw_reads, list) else []:
            if not isinstance(row, dict):
                continue
            pointer = row.get("source_pointer")
            if not isinstance(pointer, dict) or not pointer.get("message_id"):
                continue
            pointer_values = {
                key: str(pointer[key])[:128]
                for key in ("thread_id", "turn_id", "message_id", "text_sha256", "sha256")
                if isinstance(pointer.get(key), str) and pointer.get(key)
            }
            typed_events = row.get("typed_evidence_events", [])
            typed_events = typed_events if isinstance(typed_events, list) else []
            key = (
                pointer_values.get("thread_id", ""),
                pointer_values.get("turn_id", ""),
                pointer_values.get("message_id", ""),
                pointer_values.get("text_sha256", pointer_values.get("sha256", "")),
                str(row.get("association") or "unknown"),
                str(row.get("reported_outcome") or "association_only"),
                str(row.get("outcome_scope") or "unknown"),
                str(row.get("identity") or "not_established"),
                str(row.get("causality") or "not_established"),
                str(row.get("verification") or "not_established"),
                str(row.get("uncertainty") or "")[:180],
                ",".join(
                    str(event.get("event_id") or "")
                    for event in typed_events[:1]
                    if isinstance(event, dict)
                ),
            )
            read = by_key.get(key)
            if read is None:
                read_id = f"history-{len(reads) + 1}"
                read = {
                    "read_id": read_id,
                    "association": key[4],
                    "reported_outcome": key[5],
                    "outcome_scope": key[6],
                    "source_pointer": pointer_values,
                    "identity": key[7],
                    "causality": key[8],
                    "verification": key[9],
                    "uncertainty": key[10],
                }
                if typed_events:
                    read["typed_evidence_events"] = typed_events[:1]
                by_key[key] = read
                reads.append(read)
            if read["read_id"] not in references:
                references.append(read["read_id"])
        if references:
            candidate["history_read_refs"] = references
            candidate["history_episode_ids"] = [
                str(row.get("episode_id") or "")[:80]
                for row in raw_reads[:1]
                if isinstance(row, dict) and row.get("episode_id")
            ]
    return reads


def _compact_history_cues(history: Dict[str, Any]) -> tuple[list[Dict[str, Any]], int]:
    """Keep cited user reaction cues and explicit linkage, without chat text."""
    raw = history.get("cues") if isinstance(history.get("cues"), list) else []
    cues = []
    for row in raw[:2]:
        if not isinstance(row, dict) or row.get("source_role") != "user":
            continue
        pointer = row.get("source_pointer")
        if not isinstance(pointer, dict) or not pointer.get("message_id"):
            continue
        pointer = {
            key: str(pointer[key])[:128]
            for key in ("thread_id", "turn_id", "message_id", "text_sha256")
            if isinstance(pointer.get(key), str) and pointer[key]
        }
        if not pointer.get("message_id"):
            continue
        cue: Dict[str, Any] = {
            "episode_id": str(row.get("episode_id") or "")[:80],
            "outcome": str(row.get("reported_outcome") or "unclassified")[:64],
            "source_role": "user",
            "source_pointer": pointer,
            "candidate_linkage": (
                row.get("candidate_linkage")
                if row.get("candidate_linkage") in {
                    "exact", "inferred", "exact_and_inferred", "unbound", "not_established"
                }
                else "not_established"
            ),
            "verification": str(row.get("independent_verification") or "not_established")[:48],
            "causality": str(row.get("implementation_causality") or "not_established")[:48],
        }
        relevance = row.get("query_similarity")
        if isinstance(relevance, (int, float)) and not isinstance(relevance, bool) and math.isfinite(relevance):
            cue["relevance"] = round(float(relevance), 4)
        source_scope = history.get("source_scope")
        if source_scope == "parent_workspace":
            cue["source_scope"] = "parent_workspace"
            cue["child_candidate_linkage"] = str(
                history.get("child_candidate_linkage") or "not_established"
            )[:48]
        binding = row.get("candidate_binding")
        if isinstance(binding, str) and binding:
            cue["candidate_binding"] = binding[:48]
        exact_ids = row.get("candidate_ids")
        if isinstance(exact_ids, list):
            cue["candidate_ids"] = [str(value)[:120] for value in exact_ids[:3] if isinstance(value, str) and value]
        inferred_ids = row.get("inferred_candidate_ids")
        if isinstance(inferred_ids, list):
            cue["inferred_candidate_ids"] = [str(value)[:120] for value in inferred_ids[:3] if isinstance(value, str) and value]
        associations = row.get("candidate_associations")
        if isinstance(associations, list):
            selected = []
            for association in associations[:2]:
                if not isinstance(association, dict):
                    continue
                item = {
                    key: str(association[key])[:64]
                    for key in ("candidate_node_id", "association_type", "association_state", "identity")
                    if isinstance(association.get(key), str) and association[key]
                }
                if item:
                    selected.append(item)
            if selected:
                cue["candidate_associations"] = selected
        attribution = row.get("reaction_attribution")
        if isinstance(attribution, dict):
            selected_attribution = {
                key: str(attribution[key])[:160]
                for key in ("state", "basis", "uncertainty")
                if isinstance(attribution.get(key), str) and attribution[key]
            }
            if selected_attribution:
                cue["attribution"] = selected_attribution
        if isinstance(row.get("mixed_feedback"), bool):
            cue["mixed_feedback"] = row["mixed_feedback"]
        signals = row.get("signals") if isinstance(row.get("signals"), list) else []
        compact_signals = []
        for signal in signals[:3]:
            if isinstance(signal, str):
                if signal in {
                    "regression_report", "failure_report", "rejection", "acceptance_report",
                    "architectural_constraint", "correction_or_direction",
                    "progress_cue",
                }:
                    compact_signals.append(signal)
            elif isinstance(signal, dict):
                item = {
                    key: signal[key]
                    for key in ("type", "basis", "source_reported", "independent_verification")
                    if isinstance(signal.get(key), (str, bool))
                }
                if item:
                    compact_signals.append(item)
        if compact_signals:
            cue["signals"] = compact_signals
        cues.append(cue)
    try:
        available = max(len(cues), int(history.get("cues_available") or len(raw)))
    except (TypeError, ValueError, OverflowError):
        available = len(cues)
    return cues, max(0, available - len(cues))


def _compact_minimum_candidate_for_budget(
    candidate: Dict[str, Any], *, preserve_route: bool = False
) -> None:
    """Keep candidate identity/source and provisional status, trimming optional route detail."""
    for key in ("role", "path_role", "score_semantics"):
        candidate.pop(key, None)
    # A candidate's current static route is core locality evidence, so retain
    # its concise flow for every recommendation instead of keeping it only on
    # the first row.
    route = candidate.get("route_summary")
    if isinstance(route, dict):
        flow = str(route.get("flow") or "")
        concise_flow = flow
        match = re.match(r"^(.*?) --(.*?)--> (.*?)$", flow)
        if match:
            from_symbol, callsite, to_symbol = match.groups()
            callsite_file, separator, callsite_line = callsite.rpartition(":")
            if separator and callsite_line.isdigit():
                concise_flow = (
                    f"{from_symbol} --{callsite_file.replace(chr(92), '/').rsplit('/', 1)[-1]}:{callsite_line}--> {to_symbol}"
                )
            elif separator:
                concise_flow = f"{from_symbol} --> {to_symbol}"
        candidate["route_summary"] = {
            "flow": concise_flow[:160],
            "edge_count": route.get("edge_count", 0),
        }
    if isinstance(candidate.get("wiring"), str):
        candidate["wiring"] = candidate["wiring"][:160]
    if isinstance(candidate.get("production_reachability"), str):
        candidate["production_reachability"] = candidate["production_reachability"][:160]
    source = candidate.get("source")
    if isinstance(source, dict):
        candidate["source"] = {
            key: source[key] for key in ("path", "range", "sha256") if source.get(key) is not None
        }
    detail = candidate.get("detail")
    if isinstance(detail, dict):
        candidate["detail"] = {
            key: detail[key] for key in ("state", "selector_id", "reason")
            if isinstance(detail.get(key), str) and detail.get(key)
        }
    binding = candidate.get("source_binding")
    if isinstance(binding, dict):
        candidate["source_binding"] = {
            key: binding[key] for key in ("state", "shadowed_by")
            if isinstance(binding.get(key), str) and binding.get(key)
        }
    evidence = candidate.get("evidence")
    if isinstance(evidence, dict):
        candidate["evidence"] = {
            key: evidence[key]
            for key in ("physical", "topology", "runtime", "history", "verification", "conflicts", "causality")
            if evidence.get(key) is not None
        }
    coverage = candidate.get("term_coverage")
    if isinstance(coverage, dict):
        candidate["term_coverage"] = {
            key: coverage[key]
            for key in (
                "matched_count", "unmatched_count", "matched_examples_omitted",
                "static_source_call_matches", "missing_required_actions",
            )
            if isinstance(coverage.get(key), int)
            or (key in {"static_source_call_matches", "missing_required_actions"}
                and isinstance(coverage.get(key), list))
        }
        examples = coverage.get("matched_examples")
        if isinstance(examples, list):
            candidate["term_coverage"]["matched_examples"] = [
                str(value)[:32] for value in examples[:2] if isinstance(value, str)
            ]
    reads = candidate.get("history_reads")
    if isinstance(reads, list) and reads:
        read = reads[0]
        if isinstance(read, dict):
            pointer = read.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            candidate["history_reads"] = [{
                "episode_id": str(read.get("episode_id") or "")[:64],
                "association": str(read.get("association") or "unknown")[:40],
                "reported_outcome": str(read.get("reported_outcome") or "association_only")[:48],
                "outcome_scope": str(read.get("outcome_scope") or "unknown")[:56],
                "source_pointer": {
                    key: str(pointer[key])[:80]
                    for key in ("thread_id", "turn_id", "message_id", "text_sha256", "sha256")
                    if pointer.get(key)
                },
                "identity": str(read.get("identity") or "not_established")[:32],
                "causality": str(read.get("causality") or "not_established")[:32],
                "verification": str(read.get("verification") or "not_established")[:32],
                "uncertainty": "Reported association; edit identity, causality and verification not established.",
            }]


def _trim_optional_consumer_metadata(result: Dict[str, Any]) -> None:
    """Remove repeated pointers/count detail before sacrificing a candidate or cited read."""
    omission_reasons = result.get("omission_reasons")
    if isinstance(omission_reasons, dict) and omission_reasons.get("response_byte_limit"):
        result["omission_reasons"] = {
            "response_byte_limit": omission_reasons["response_byte_limit"]
        }
    else:
        result.pop("omission_reasons", None)
    result.pop("detail_state", None)
    result.pop("drill_down", None)
    omissions = result.get("candidate_omissions")
    if isinstance(omissions, dict):
        result["candidate_omissions"] = {"count": omissions.get("count", 0)}
    history_detail = result.get("history_detail")
    if isinstance(history_detail, dict) and history_detail.get("source") == "pecs_projection":
        # The recommendation item already carries its episode ID; keep the
        # exact projection selector while dropping repeated episode IDs.
        history_detail.pop("episode_ids", None)


def _compact_history_cue_for_budget(cue: Dict[str, Any]) -> None:
    """Trim optional association detail while retaining the cited user message."""
    for key in ("candidate_binding", "candidate_associations", "attribution"):
        cue.pop(key, None)
    # Candidate linkage state remains explicit; individual linked IDs are
    # available in the retained projection and are optional in this minimum read.
    # Empty lists are meaningful: they assert that no candidate IDs were
    # attached. Keep those explicit absence markers while trimming populated
    # lists whose exact contents remain available through the retained detail.
    for key in ("candidate_ids", "inferred_candidate_ids"):
        if cue.get(key):
            cue.pop(key, None)


def _compact_candidate_for_budget(candidate: Dict[str, Any]) -> None:
    """Drop optional detail while retaining the best candidate's exact locator."""
    for key in ("role",):
        candidate.pop(key, None)
    candidate.pop("path_role", None)
    binding = candidate.get("source_binding")
    if isinstance(binding, dict):
        candidate["source_binding"] = {
            "state": binding.get("state") or "not_reported",
            **({"shadowed_by": str(binding["shadowed_by"])[:120]}
               if isinstance(binding.get("shadowed_by"), str) and binding.get("shadowed_by") else {}),
        }
    evidence = candidate.get("evidence")
    if isinstance(evidence, dict):
        candidate["evidence"] = {
            key: evidence[key]
            for key in ("physical", "topology", "runtime", "history", "verification", "conflicts", "causality")
            if evidence.get(key) is not None
        }
    reads = candidate.get("history_reads")
    if isinstance(reads, list) and reads:
        read = reads[0]
        if isinstance(read, dict):
            pointer = read.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            candidate["history_reads"] = [{
                "episode_id": str(read.get("episode_id") or "")[:64],
                "association": str(read.get("association") or "unknown")[:40],
                "reported_outcome": str(read.get("reported_outcome") or "association_only")[:48],
                "outcome_scope": str(read.get("outcome_scope") or "unknown")[:56],
                "source_pointer": {
                    key: str(pointer[key])[:80]
                    for key in ("thread_id", "turn_id", "message_id", "text_sha256", "sha256")
                    if pointer.get(key)
                },
                "identity": str(read.get("identity") or "not_established")[:32],
                "causality": str(read.get("causality") or "not_established")[:32],
                "verification": str(read.get("verification") or "not_established")[:32],
                "uncertainty": "Reported association; edit identity, causality and verification not established.",
            }]
    detail = candidate.get("detail") if isinstance(candidate.get("detail"), dict) else {}
    compact_detail = {
        key: detail[key]
        for key in ("state", "selector_id", "reason")
        if isinstance(detail.get(key), str) and detail[key]
    }
    # The exact selector is sufficient for drill-down. Alias selectors are
    # useful in explicit detail views but duplicate the candidate identity in
    # this byte-bounded multi-candidate response.
    if compact_detail:
        candidate["detail"] = compact_detail
    route = candidate.pop("directed_route", None)
    if isinstance(route, dict):
        nodes = route.get("nodes") if isinstance(route.get("nodes"), list) else []
        edges = route.get("edges") if isinstance(route.get("edges"), list) else []
        if edges and nodes and isinstance(edges[0], dict):
            edge = edges[0]
            first = nodes[0] if isinstance(nodes[0], dict) else {}
            last = nodes[-1] if isinstance(nodes[-1], dict) else {}
            from_symbol = str(first.get("symbol") or first.get("node_id") or "")[:96]
            to_symbol = str(last.get("symbol") or last.get("node_id") or "")[:96]
            callsite = str(edge.get("callsite") or "")[:180]
            if from_symbol and to_symbol and callsite:
                candidate["route_summary"] = {
                    "flow": f"{from_symbol} --{callsite}--> {to_symbol}"[:380],
                    "edge_count": len(edges),
                }
    coverage = candidate.get("term_coverage")
    if isinstance(coverage, dict):
        candidate["term_coverage"] = {
            key: coverage[key]
            for key in (
                "unmatched_count",
                "static_source_call_matches", "missing_required_actions",
            )
            if isinstance(coverage.get(key), int)
            or (key in {"static_source_call_matches", "missing_required_actions"}
                and isinstance(coverage.get(key), list))
        }
        examples = coverage.get("matched_examples")
        if isinstance(examples, list):
            candidate["term_coverage"]["matched_examples"] = [
                str(value)[:32] for value in examples[:2] if isinstance(value, str)
            ]


def _compact_validation_marker(value: Any) -> Optional[Dict[str, Any]]:
    """Keep only bounded acceptance/surrender facts from validated consults."""
    if not isinstance(value, dict):
        return None
    marker: Dict[str, Any] = {}
    if value.get("schema") == "pecs.context_validation.v1":
        marker["schema"] = "pecs.context_validation.v1"
    accepted = value.get("accepted")
    if isinstance(accepted, bool):
        marker["accepted"] = accepted
    final_state = value.get("final_state")
    if final_state in {"accepted", "surrendered"}:
        marker["final_state"] = final_state
    for key in ("recovery_count", "max_recovery_runs"):
        count = value.get(key)
        if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 100:
            marker[key] = count
    return marker or None


def _recommended_read_reason(cue: Dict[str, Any]) -> str:
    signals = cue.get("signals") if isinstance(cue.get("signals"), list) else []
    signal_types = {
        item if isinstance(item, str) else item.get("type")
        for item in signals
        if isinstance(item, (str, dict))
    }
    if cue.get("mixed_feedback") or ({"acceptance_report", "rejection"} <= signal_types):
        return "Conflicting reports; check which is current."
    if "regression_report" in signal_types or cue.get("outcome") == "regression_report":
        return "Reported regression; check whether later work superseded it."
    if "failure_report" in signal_types or cue.get("outcome") == "failure_report":
        return "Reported failure; source does not establish regression or cause."
    if "acceptance_report" in signal_types or cue.get("outcome") == "acceptance_report":
        return "User reported acceptance; verification is unknown."
    if signal_types & {"architectural_constraint", "correction_or_direction"}:
        return "Prior user direction or constraint."
    return "Query-matched user report; outcome unverified."


def compact_consult_result(ordinary: Any, *, projection_id: str = "", workspace_root: str = "", retained_manifest: Any = None) -> Dict[str, Any]:
    """Return an evidence-cited, byte-bounded consumer summary without query replay."""
    if not isinstance(ordinary, dict):
        return failure_consult_result()
    status = str(ordinary.get("status") or "unknown")
    if len(status) > 64 or status.casefold() in {"error", "unavailable"}:
        return failure_consult_result()
    cache_status = str(ordinary.get("projection_cache_status") or "")
    retained_projection_id = (
        projection_id
        if projection_id and not cache_status.startswith("not_cached")
        else ""
    )
    try:
        from integrations.pecs_service_facade import PECSServiceFacade
        card = PECSServiceFacade.compact_locality_card_v3(
            ordinary, retained_projection_id, workspace_root or None,
            include_verified_routes=True,
            include_history_cues=True,
        )
        if not isinstance(card, dict):
            return failure_consult_result(status=status)
    except Exception:
        return failure_consult_result(status=status, message="PECS found a result but could not safely summarize it.")

    raw_rows = card.get("candidates") if isinstance(card.get("candidates"), list) else []
    routes = card.get("candidate_routes") if isinstance(card.get("candidate_routes"), dict) else {}
    card_scope = card.get("workspace_evidence_scope")
    card_scope = card_scope if isinstance(card_scope, dict) else {}
    scoped_source_root = str(card_scope.get("source_workspace") or "")
    candidates = []
    reasons: Dict[str, int] = {}
    from integrations.consumer_candidate_identity import exact_candidate_selectors
    for row in raw_rows[:MAX_CANDIDATES]:
        if not isinstance(row, dict):
            reasons["invalid_candidate_record"] = reasons.get("invalid_candidate_record", 0) + 1
            continue
        detail = (
            exact_candidate_selectors(
                row, retained_manifest,
                ((row.get("source") or {}).get("workspace_root")
                 if isinstance(row.get("source"), dict) else None)
                or scoped_source_root
                or workspace_root,
            )
            if retained_projection_id and isinstance(retained_manifest, list)
            else {"state": "unavailable", "reason": "projection_not_retained" if projection_id else "no_session_projection"}
        )
        item = _candidate_summary(row, routes, detail)
        if item is None:
            reasons["missing_exact_candidate_identity"] = reasons.get("missing_exact_candidate_identity", 0) + 1
            continue
        candidates.append(item)
    coverage = card.get("candidate_coverage") if isinstance(card.get("candidate_coverage"), dict) else {}
    try:
        reported_total = max(0, int(coverage.get("total") or 0))
    except (TypeError, ValueError, OverflowError):
        reported_total = 0
    try:
        reported_omitted = max(0, int(coverage.get("omitted") or 0))
    except (TypeError, ValueError, OverflowError):
        reported_omitted = 0
    advisory_count = max(0, int(coverage.get("advisory") or 0))
    # v3 coverage.total includes both wired candidates and advisory matches;
    # only the former belong in the locality-candidate page/count.
    recommendation_total = max(len(raw_rows), reported_total - advisory_count)
    capped_count = max(0, len(raw_rows) - MAX_CANDIDATES)
    if capped_count:
        reasons["display_limit"] = capped_count
    # Advisory-only matches are deliberately excluded from candidate paging.
    # Only wired recommendation rows can contribute to candidate omissions.
    card_omitted = max(0, recommendation_total - len(raw_rows))
    if card_omitted:
        reasons["not_returned_by_locality_card"] = card_omitted
    # The consumer summary does not expose advisory matches as paged locality
    # candidates. Byte-omitted returned rows use exact candidate IDs instead.
    next_offset = None
    initial_candidate_omissions = (
        capped_count + card_omitted
        + reasons.get("invalid_candidate_record", 0)
        + reasons.get("missing_exact_candidate_identity", 0)
    )

    locality = card.get("locality_assessment") if isinstance(card.get("locality_assessment"), dict) else {}
    grounding = card.get("grounding") if isinstance(card.get("grounding"), dict) else {}
    history = card.get("history_evidence") if isinstance(card.get("history_evidence"), dict) else {}
    history_cues, history_cues_omitted = _compact_history_cues(history)
    candidate_history_reads = _deduplicate_candidate_history_reads(candidates)
    result: Dict[str, Any] = {
        "response_view": "consumer_summary.v1",
        "status": status,
        "locality": locality.get("state") or "unknown",
        "grounding": grounding.get("state") or "unknown",
        "candidates": candidates,
        "omission_reasons": reasons,
        "history": history.get("source_state") or "unknown",
        "history_linkage": history.get("candidate_linkage") or "not_established",
        "history_causality": "not established",
        "history_cues": history_cues,
        "history_cues_omitted_count": history_cues_omitted,
        **({"candidate_history_reads": candidate_history_reads}
           if candidate_history_reads else {}),
        **({"producer_currentness": card["producer_currentness"]}
           if isinstance(card.get("producer_currentness"), dict) else {}),
        **({
            "history_scope": "parent_workspace",
            "history_child_candidate_linkage": str(
                history.get("child_candidate_linkage") or "not_established"
            )[:48],
        } if history.get("source_scope") == "parent_workspace" else {}),
    }
    if card_scope.get("relationship") == "nested_child":
        child_index = card_scope.get("child_code_index")
        child_index = child_index if isinstance(child_index, dict) else {}
        compact_scope = {
            "source_workspace": str(card_scope.get("source_workspace") or "")[:320],
            "source_role": str(card_scope.get("source_role") or "unspecified")[:64],
            "role_basis": str(card_scope.get("source_role_basis") or "unknown")[:64],
            "child_index": str(child_index.get("state") or "unknown")[:32],
        }
        role_pointer = card_scope.get("source_role_pointer")
        if isinstance(role_pointer, dict):
            compact_scope["role_source_pointer"] = {
                key: str(role_pointer[key])[:128]
                for key in ("thread_id", "turn_id", "message_id", "text_sha256")
                if isinstance(role_pointer.get(key), str) and role_pointer[key]
            }
        result["workspace_scope"] = compact_scope
    validation_marker = _compact_validation_marker(ordinary.get("pecs_context_validation"))
    if validation_marker:
        result["validation"] = validation_marker
    if initial_candidate_omissions:
        omissions: Dict[str, Any] = {
            "count": initial_candidate_omissions,
            "reasons": {
                key: reasons[key]
                for key in (
                    "display_limit", "not_returned_by_locality_card",
                    "invalid_candidate_record", "missing_exact_candidate_identity",
                )
                if reasons.get(key)
            },
        }
        if retained_projection_id and isinstance(next_offset, int):
            omissions["detail_ref"] = {
                "source": "pecs_projection",
                "projection_id": retained_projection_id,
                "selector": "candidate_offset",
                "offset": next_offset,
            }
        result["candidate_omissions"] = omissions
    history_episode_rows = history.get("episodes") if isinstance(history.get("episodes"), list) else []
    history_episode_ids = [
        str(row.get("episode_id"))[:80]
        for row in history_episode_rows[:3]
        if isinstance(row, dict) and row.get("episode_id")
    ]
    if retained_projection_id and (history_cues or history_cues_omitted):
        result["history_detail"] = {
            "source": "pecs_projection",
            "projection_id": retained_projection_id,
            "selector": "episode_id",
            "episode_ids": history_episode_ids,
        }
    elif history_cues or history_cues_omitted:
        thread_ids = history.get("cue_thread_ids")
        thread_ids = [value for value in thread_ids[:2] if isinstance(value, str) and value]
        if thread_ids:
            result["history_detail"] = {
                "source": "pecs_history_audit",
                "selector": "thread_ids",
                "thread_ids": thread_ids,
                "limit": 100,
                "full_text": False,
            }
    available_details = [item["detail"]["selector_id"] for item in candidates
                         if item.get("detail", {}).get("state") == "available_exact"]
    if retained_projection_id:
        result["projection_id"] = retained_projection_id
        if available_details:
            result["drill_down"] = "Use pecs_projection with this projection_id and the candidate detail selector_id."
        else:
            result["detail_state"] = "no_exact_retained_candidate_identity"
    elif projection_id and cache_status.startswith("not_cached"):
        result["detail_state"] = "projection_not_retained"
    if status.casefold() == "failed":
        result["message"] = "Consultation validation failed; listed candidates remain unverified."
    elif not candidates:
        result["message"] = "PECS could not establish a supported implementation candidate from available evidence."

    def encoded_size() -> int:
        return len(json.dumps(result, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))

    byte_omitted_candidate_ids = []

    def prune_orphan_candidate_history_reads() -> None:
        reads = result.get("candidate_history_reads")
        if not isinstance(reads, list):
            return
        referenced = {
            reference
            for candidate in candidates
            for reference in (candidate.get("history_read_refs", [])
                              if isinstance(candidate.get("history_read_refs"), list) else [])
            if isinstance(reference, str) and reference
        }
        retained_reads = [
            read for read in reads
            if isinstance(read, dict) and read.get("read_id") in referenced
        ]
        if retained_reads:
            result["candidate_history_reads"] = retained_reads
        else:
            result.pop("candidate_history_reads", None)

    def omit_candidate() -> None:
        item = candidates.pop()
        prune_orphan_candidate_history_reads()
        candidate_id = item.get("candidate_id")
        if isinstance(candidate_id, str) and candidate_id:
            byte_omitted_candidate_ids.append(candidate_id[:180])
        reasons["response_byte_limit"] = reasons.get("response_byte_limit", 0) + 1
        result["omission_reasons"] = dict(reasons)
        omissions = result.setdefault("candidate_omissions", {"count": 0, "reasons": {}})
        omissions["count"] = initial_candidate_omissions + reasons["response_byte_limit"]
        omissions["reasons"] = {
                key: reasons[key]
                for key in (
                    "display_limit", "not_returned_by_locality_card",
                    "invalid_candidate_record", "missing_exact_candidate_identity",
                    "response_byte_limit",
                )
            if reasons.get(key)
        }
        if retained_projection_id and byte_omitted_candidate_ids:
            omissions["detail_ref"] = {
                "source": "pecs_projection",
                "projection_id": retained_projection_id,
                "selector": "candidate_id",
                "candidate_ids": byte_omitted_candidate_ids[:3],
            }

    def set_recommended_reads() -> None:
        if history_cues:
            result["recommended_chat_reads"] = {
                "items": [
                    {"cue_index": index, "episode_id": cue["episode_id"],
                     "reason": _recommended_read_reason(cue)}
                    for index, cue in enumerate(history_cues)
                ],
            }
        else:
            result.pop("recommended_chat_reads", None)

    def compact_unbound_candidate_history_reads() -> None:
        """Move inferred chat links to a shared episode handle under byte pressure."""
        reads = result.get("candidate_history_reads")
        if not isinstance(reads, list) or not retained_projection_id:
            return
        exact_identity = {"explicit_candidate_id_marker", "candidate_identity_attributed"}
        unbound = [
            row for row in reads
            if isinstance(row, dict) and row.get("identity") not in exact_identity
        ]
        if not unbound:
            return
        unbound_ids = {row.get("read_id") for row in unbound if row.get("read_id")}
        if not unbound_ids:
            return
        episode_ids = []
        for candidate in candidates:
            refs = candidate.get("history_read_refs")
            if isinstance(refs, list):
                candidate["history_read_refs"] = [ref for ref in refs if ref not in unbound_ids]
                if not candidate["history_read_refs"]:
                    candidate.pop("history_read_refs", None)
            for episode_id in candidate.get("history_episode_ids", []):
                if isinstance(episode_id, str) and episode_id and episode_id not in episode_ids:
                    episode_ids.append(episode_id)
            candidate.pop("history_episode_ids", None)
        kept = [row for row in reads if row not in unbound]
        if kept:
            result["candidate_history_reads"] = kept
        else:
            result.pop("candidate_history_reads", None)
        for row in unbound:
            episode_id = row.get("episode_id")
            if isinstance(episode_id, str) and episode_id and episode_id not in episode_ids:
                episode_ids.append(episode_id)
        if episode_ids:
            result["recommended_chat_reads"] = {
                "items": [{
                    "episode_id": episode_id,
                    "reason": "Possible related user report; exact candidate identity is unestablished.",
                } for episode_id in episode_ids[:3]],
            }
            detail = result.get("history_detail")
            if not isinstance(detail, dict) or detail.get("source") != "pecs_projection":
                result["history_detail"] = {
                    "source": "pecs_projection",
                    "projection_id": retained_projection_id,
                    "selector": "episode_id",
                    "episode_ids": episode_ids[:5],
                }
            else:
                existing = detail.get("episode_ids")
                existing = existing if isinstance(existing, list) else []
                detail["episode_ids"] = list(dict.fromkeys([*existing, *episode_ids]))[:5]

    def prune_unbound_history_cues_for_locality() -> None:
        """Prefer a navigable locality over unbound global history under byte pressure.

        Candidate-bound reads remain on their candidate rows. Global cues that
        have no exact link to a displayed candidate are still reachable through
        the retained episode selector, but must not crowd every locality out of
        the ordinary consumer response.
        """
        if not candidates or not history_cues:
            return
        visible_ids = {
            str(candidate.get("candidate_id") or "")
            for candidate in candidates
            if isinstance(candidate, dict) and candidate.get("candidate_id")
        }

        def exactly_bound_to_visible_candidate(cue: Dict[str, Any]) -> bool:
            linkage = str(cue.get("candidate_linkage") or "")
            exact_states = {"exact", "exact_and_inferred"}
            candidate_ids = cue.get("candidate_ids")
            candidate_ids = candidate_ids if isinstance(candidate_ids, list) else []
            if linkage in exact_states and visible_ids.intersection(
                str(value) for value in candidate_ids if value
            ):
                return True
            if cue.get("candidate_binding") in {
                "exact_candidate_object_marker", "candidate_identity_attributed"
            }:
                associations = cue.get("candidate_associations")
                associations = associations if isinstance(associations, list) else []
                return any(
                    isinstance(association, dict)
                    and str(association.get("candidate_node_id") or "") in visible_ids
                    and association.get("association_state") == "candidate_identity_attributed"
                    for association in associations
                )
            return False

        kept = [cue for cue in history_cues if exactly_bound_to_visible_candidate(cue)]
        removed = [cue for cue in history_cues if cue not in kept]
        if not removed:
            return
        history_cues[:] = kept
        result["history_cues_omitted_count"] = int(
            result.get("history_cues_omitted_count") or 0
        ) + len(removed)
        history_detail = result.get("history_detail")
        if isinstance(history_detail, dict) and history_detail.get("source") == "pecs_projection":
            existing = history_detail.get("episode_ids")
            existing = existing if isinstance(existing, list) else []
            removed_ids = [
                str(cue.get("episode_id"))[:80]
                for cue in removed
                if isinstance(cue, dict) and cue.get("episode_id")
            ]
            history_detail["episode_ids"] = list(dict.fromkeys([*existing, *removed_ids]))[:5]
        set_recommended_reads()

    set_recommended_reads()
    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES:
        for candidate in candidates:
            _compact_candidate_for_budget(candidate)
    omitted_history_episode_ids = []
    while len(history_cues) > 1 and encoded_size() > MAX_CONSUMER_RESPONSE_BYTES:
        omitted = history_cues.pop()
        if omitted.get("episode_id"):
            omitted_history_episode_ids.append(omitted["episode_id"])
        result["history_cues_omitted_count"] += 1
        if retained_projection_id:
            result["history_detail"]["episode_ids"] = list(dict.fromkeys(
                [*result["history_detail"].get("episode_ids", []), *omitted_history_episode_ids]
            ))[:5]
        set_recommended_reads()

    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES and history_cues:
        # Preserve one exact source pointer; strip optional linkage payload first.
        for cue in history_cues:
            _compact_history_cue_for_budget(cue)
        set_recommended_reads()

    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES and candidate_history_reads:
        # Prefer candidate-bound cited context over a duplicate global cue
        # when the ordinary response reaches its hard byte ceiling.
        result["history_cues_omitted_count"] += len(history_cues)
        history_cues.clear()
        set_recommended_reads()
        history_detail = result.get("history_detail")
        if isinstance(history_detail, dict):
            history_detail.pop("episode_ids", None)

    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES:
        # This also applies when no locality candidate survived. In that case
        # the cited history and nested-workspace scope still need to fit the
        # ordinary-response ceiling without being replaced by a failure card.
        if candidates:
            # Preserve the minimum useful pair before considering omission: a
            # candidate with its exact source, source-specific evidence states,
            # compact route, and cited user read when available.
            for index, candidate in enumerate(candidates):
                _compact_minimum_candidate_for_budget(
                    candidate, preserve_route=(index == 0)
                )
        _trim_optional_consumer_metadata(result)

    # Preserve candidate coverage by reducing unbound history detail to a
    # shared episode drill-down before omitting a lower-ranked candidate.
    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES and candidates:
        compact_unbound_candidate_history_reads()

    # Only after reversible compaction and optional unbound history drill-down
    # may the byte budget omit a lower-ranked candidate.
    while len(candidates) > 1 and encoded_size() > MAX_CONSUMER_RESPONSE_BYTES:
        omit_candidate()
    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES and candidates:
        # Keep the strongest navigable locality. Unbound parent/global history
        # cues are available by their episode IDs in the retained projection;
        # they must not force removal of the final source path and range.
        prune_unbound_history_cues_for_locality()
    while candidates and encoded_size() > MAX_CONSUMER_RESPONSE_BYTES:
        omit_candidate()
    if encoded_size() > MAX_CONSUMER_RESPONSE_BYTES:
        return failure_consult_result(message="PECS result exceeded the safe response limit; candidate details were omitted.")
    return result


def failure_consult_result(*, status: str = "failed", message: str = "PECS could not complete this consultation.") -> Dict[str, Any]:
    return {"response_view": "consumer_summary.v1", "status": status, "candidates": [], "message": message}

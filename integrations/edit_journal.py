from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


JOURNAL_SCHEMA = "pecs.edit_journal.v1"


def _sha256(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _changed_ranges(before: Optional[str], after: str) -> List[Dict[str, int]]:
    old_lines = before.splitlines() if before is not None else []
    new_lines = after.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    ranges: List[Dict[str, int]] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            ranges.append({
                "start_line": j1 + 1,
                "end_line": max(j1 + 1, j2),
            })
    return ranges


def _all_ast_symbols(source: str) -> List[Dict[str, Any]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    results = []

    def visit(node: ast.AST, parents: Tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
            start = int(getattr(node, "lineno", 0))
            end = int(getattr(node, "end_lineno", start))
            results.append({
                "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                "qualname": ".".join((*parents, name)),
                "start_line": start,
                "end_line": end,
                "source_segment": ast.get_source_segment(source, node) or "",
            })
            parents = (*parents, name)
        for child in ast.iter_child_nodes(node):
            visit(child, parents)

    visit(tree, ())
    return results


def _symbols_for_ranges(source: str, ranges: List[Dict[str, int]]) -> List[Dict[str, Any]]:
    changed_lines = {
        line
        for item in ranges
        for line in range(item["start_line"], item["end_line"] + 1)
    }
    return sorted(
        [
            {
                key: item[key]
                for key in ("kind", "qualname", "start_line", "end_line")
            }
            | {"resolution": "ast_exact_range"}
            for item in _all_ast_symbols(source)
            if changed_lines.intersection(
                range(item["start_line"], item["end_line"] + 1)
            )
        ],
        key=lambda item: (item["start_line"], item["qualname"]),
    )


def _exact_range_transitions(
    before: Optional[str],
    after: Optional[str],
) -> List[Dict[str, Any]]:
    if before is None or after is None:
        return []
    old_symbols = _all_ast_symbols(before)
    new_symbols = _all_ast_symbols(after)
    old_by_name: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    new_by_name: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for symbol in old_symbols:
        old_by_name.setdefault((symbol["kind"], symbol["qualname"]), []).append(symbol)
    for symbol in new_symbols:
        new_by_name.setdefault((symbol["kind"], symbol["qualname"]), []).append(symbol)

    transitions = []
    for identity, old_matches in old_by_name.items():
        new_matches = new_by_name.get(identity, [])
        if len(old_matches) != 1 or len(new_matches) != 1:
            continue
        old_symbol, new_symbol = old_matches[0], new_matches[0]
        if (
            not old_symbol["source_segment"]
            or old_symbol["source_segment"] != new_symbol["source_segment"]
            or (
                old_symbol["start_line"] == new_symbol["start_line"]
                and old_symbol["end_line"] == new_symbol["end_line"]
            )
        ):
            continue
        transitions.append({
            "kind": identity[0],
            "qualname": identity[1],
            "historical_range": {
                "start_line": old_symbol["start_line"],
                "end_line": old_symbol["end_line"],
            },
            "current_range": {
                "start_line": new_symbol["start_line"],
                "end_line": new_symbol["end_line"],
            },
            "historical_source_sha256": _sha256(before),
            "current_source_sha256": _sha256(after),
            "resolution": "exact_ast_source_segment_match",
        })
    return sorted(transitions, key=lambda item: (item["current_range"]["start_line"], item["qualname"]))


def _bounded_patch(path: str, before: Optional[str], after: Optional[str]) -> Tuple[Optional[str], bool]:
    if after is None and before is None:
        return None, False
    before_hash, after_hash = _sha256(before) or "absent", _sha256(after) or "deleted"
    lines = difflib.unified_diff(
        (before or "").splitlines(keepends=True),
        (after or "").splitlines(keepends=True),
        fromfile=f"{path}@{before_hash}",
        tofile=f"{path}@{after_hash}",
    )
    chunks: List[str] = []
    length = 0
    for line in lines:
        remaining = 65536 - length
        if remaining <= 0:
            return "".join(chunks), True
        if len(line) > remaining:
            chunks.append(line[:remaining])
            return "".join(chunks), True
        chunks.append(line)
        length += len(line)
    return "".join(chunks), False


def build_edit_event(
    path: str,
    before: Optional[str],
    after: Optional[str],
    *,
    observed_at: Optional[str] = None,
) -> Dict[str, Any]:
    timestamp = observed_at or datetime.now(timezone.utc).isoformat()
    ranges = _changed_ranges(before, after or "") if after is not None else []
    transitions = _exact_range_transitions(before, after)
    historical_ranges = (
        _changed_ranges(after or "", before) if before is not None else []
    )
    event_material = "\0".join((path, timestamp, _sha256(before) or "", _sha256(after) or ""))
    patch, patch_truncated = _bounded_patch(path, before, after)
    changed_symbols = _symbols_for_ranges(after, ranges) if after is not None else []
    historical_symbols = _symbols_for_ranges(before, historical_ranges) if before is not None else []
    for transition in transitions:
        current_range = transition["current_range"]
        historical_range = transition["historical_range"]
        changed_symbols.append({
            "kind": transition["kind"],
            "qualname": transition["qualname"],
            **current_range,
            "resolution": transition["resolution"],
        })
        historical_symbols.append({
            "kind": transition["kind"],
            "qualname": transition["qualname"],
            **historical_range,
            "resolution": transition["resolution"],
        })
    return {
        "schema": JOURNAL_SCHEMA,
        "event_id": "edit-" + hashlib.sha256(event_material.encode("utf-8")).hexdigest(),
        "timestamp": timestamp,
        "path": path.replace("\\", "/"),
        "before_sha256": _sha256(before),
        "after_sha256": _sha256(after),
        "change_kind": "delete" if after is None else ("create" if before is None else "modify"),
        "changed_ranges": ranges,
        "changed_symbols": sorted(
            changed_symbols, key=lambda item: (item["start_line"], item["qualname"])
        ),
        "historical_ranges": historical_ranges,
        "historical_symbols": sorted(
            historical_symbols, key=lambda item: (item["start_line"], item["qualname"])
        ),
        "range_transitions": transitions,
        "patch": patch,
        "patch_truncated": patch_truncated,
        "identity_resolution": "source_revision_and_exact_path",
        "source_pointer": {
            "journal": ".pecs/continuity/edit_journal.jsonl",
            "revision_sha256": _sha256(after),
        },
    }


def historical_locality_hints_by_candidate(
    workspace_root: Path,
    candidates: List[Dict[str, Any]],
    edit_events: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Return exact prior-range hints for live candidates covered by edit events.

    A match requires the same contained path, current source hash, symbol kind,
    qualified symbol and current AST range. The edit event supplies historical
    range context only; it does not establish runtime execution, user approval,
    implementation success, or causal linkage to a conversation episode.
    """
    from pecs_query.evidence_contract import contained_relative_path

    root = Path(workspace_root).expanduser().resolve()
    resolved_paths: Dict[str, str] = {}

    def relative_path(value: Any) -> str:
        raw = str(value or "").strip().replace("\\", "/")
        if raw not in resolved_paths:
            resolved_paths[raw] = contained_relative_path(
                root, raw, root_is_resolved=True,
            )
        return resolved_paths[raw]

    def valid_range(value: Any) -> Optional[Dict[str, int]]:
        if not isinstance(value, dict):
            return None
        start = value.get("start", value.get("start_line"))
        end = value.get("end", value.get("end_line"))
        if (
            not isinstance(start, int) or isinstance(start, bool) or start < 1
            or not isinstance(end, int) or isinstance(end, bool) or end < start
        ):
            return None
        return {"start": start, "end": end}

    hints: Dict[str, Dict[str, Any]] = {}
    events = [event for event in edit_events or [] if isinstance(event, dict)]
    candidate_hashes = {
        str(candidate.get("source_sha256") or "").lower()
        for candidate in candidates or []
        if isinstance(candidate, dict)
        and re.fullmatch(r"[0-9a-fA-F]{64}", str(candidate.get("source_sha256") or ""))
    }
    # Current-revision hash, schema and event-ID checks do not need a
    # filesystem path. Filter those first so old/unrelated journal entries do
    # not trigger expensive path resolution (notably for macOS File Provider
    # roots). Candidate and surviving event paths still use strict containment.
    relevant_events: List[Dict[str, Any]] = []
    for event in events:
        event_path = str(event.get("path") or "").replace("\\", "/")
        timestamp = str(event.get("timestamp") or "")
        before_hash = str(event.get("before_sha256") or "")
        after_hash = str(event.get("after_sha256") or "")
        expected_event_id = "edit-" + hashlib.sha256(
            "\0".join((event_path, timestamp, before_hash, after_hash)).encode("utf-8")
        ).hexdigest()
        if (
            event.get("schema") == JOURNAL_SCHEMA
            and after_hash.lower() in candidate_hashes
            and str(event.get("event_id") or "") == expected_event_id
            and re.fullmatch(r"[0-9a-f]{64}", before_hash.lower())
            and re.fullmatch(r"[0-9a-f]{64}", after_hash.lower())
        ):
            relevant_events.append(event)

    # Resolve each surviving journal path once, then compare only events for
    # the candidate's exact contained relative path.
    events_by_path: Dict[str, List[Dict[str, Any]]] = {}
    for event in relevant_events:
        event_path = str(event.get("path") or "").replace("\\", "/")
        relative = relative_path(event_path)
        if relative:
            events_by_path.setdefault(relative, []).append(event)

    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        candidate_id = str(candidate.get("node_id") or candidate.get("candidate_id") or "")
        relative = relative_path(candidate.get("file") or candidate.get("probable_file"))
        source_hash = str(candidate.get("source_sha256") or "").lower()
        current_range = valid_range(candidate.get("line_range"))
        kind = str(candidate.get("node_type") or "")
        if kind != "class":
            kind = "function"
        qualname = str(candidate.get("symbol_name") or "")
        if not qualname:
            qualname = ".".join(
                str(value).strip()
                for value in (
                    candidate.get("probable_class"),
                    candidate.get("probable_method"),
                )
                if str(value or "").strip()
            )
        if (
            not candidate_id or not relative
            or not re.fullmatch(r"[0-9a-f]{64}", source_hash)
            or current_range is None or not qualname
        ):
            continue

        best_hint: Optional[Dict[str, Any]] = None
        best_timestamp = ""
        for event in events_by_path.get(relative, []):
            event_path = str(event.get("path") or "").replace("\\", "/")
            timestamp = str(event.get("timestamp") or "")
            before_hash = str(event.get("before_sha256") or "")
            after_hash = str(event.get("after_sha256") or "")
            expected_event_id = "edit-" + hashlib.sha256(
                "\0".join((event_path, timestamp, before_hash, after_hash)).encode("utf-8")
            ).hexdigest()
            if (
                event.get("schema") != JOURNAL_SCHEMA
                or after_hash.lower() != source_hash
                or str(event.get("event_id") or "") != expected_event_id
                or not re.fullmatch(r"[0-9a-f]{64}", before_hash)
                or not re.fullmatch(r"[0-9a-f]{64}", after_hash)
            ):
                continue
            for transition in event.get("range_transitions", []) or []:
                if not isinstance(transition, dict):
                    continue
                transition_kind = str(transition.get("kind") or "")
                transition_kind = "function" if transition_kind == "method" else transition_kind
                transition_current_hash = str(
                    transition.get("current_source_sha256") or ""
                ).lower()
                if (
                    transition_kind != kind
                    or str(transition.get("qualname") or "") != qualname
                    or transition_current_hash != source_hash
                    or str(transition.get("historical_source_sha256") or "").lower()
                    != before_hash.lower()
                ):
                    continue
                transition_current = valid_range(transition.get("current_range"))
                historical_range = valid_range(transition.get("historical_range"))
                if transition_current != current_range or historical_range is None:
                    continue
                observed_at = timestamp
                hint = {
                    "artifact": ".pecs/continuity/edit_journal.jsonl",
                    "event_id": str(event.get("event_id") or "") or None,
                    "observed_at": observed_at or None,
                    "file": relative,
                    "qualified_symbol": qualname,
                    "kind": kind,
                    "historical_range": historical_range,
                    "current_range": current_range,
                    "historical_source_sha256": str(
                        transition.get("historical_source_sha256")
                        or event.get("before_sha256") or ""
                    ) or None,
                    "current_source_sha256": source_hash,
                    "identity_basis": "exact_path_kind_qualified_symbol_and_current_revision",
                    "use": "search_hint_only",
                    "current_source_reverified": True,
                    "conversation_causality": "not_established",
                    "user_outcome": "not_established",
                }
                if best_hint is None or observed_at >= best_timestamp:
                    best_hint = hint
                    best_timestamp = observed_at
        if best_hint is not None:
            hints[candidate_id] = best_hint
    return hints


def append_edit_event(journal_path: Path, event: Dict[str, Any]) -> None:
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    with journal_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, sort_keys=True, ensure_ascii=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

SEMANTIC_ASSOCIATION_THRESHOLD = 0.9
MAX_SEMANTIC_NEIGHBORS_PER_EPISODE = 3


def _time_value(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _source_pointer(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    pointer = event.get("source_pointer")
    if not isinstance(pointer, dict):
        return None
    if not any(pointer.get(key) for key in ("message_id", "event_id")):
        return None
    return dict(pointer)


def _episode_source_pointer(episode: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    events = episode.get("events", [])
    if not isinstance(events, list):
        return None
    user_events = [
        event for event in events
        if isinstance(event, dict) and event.get("role") == "user"
    ]
    for event in reversed(user_events):
        pointer = _source_pointer(event)
        if pointer:
            return pointer
    for event in events:
        if isinstance(event, dict):
            pointer = _source_pointer(event)
            if pointer:
                return pointer
    return None


def _revision_source_events(
    episode: Dict[str, Any],
    object_id: str,
    source_sha256: str,
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    events = episode.get("events", [])
    if not isinstance(events, list):
        return result
    for event in events:
        if not isinstance(event, dict):
            continue
        object_ids = event.get("source_object_ids", [])
        hashes = event.get("source_hashes", {})
        pointer = _source_pointer(event)
        if (
            pointer
            and isinstance(object_ids, list)
            and object_id in object_ids
            and isinstance(hashes, dict)
            and hashes.get(object_id) == source_sha256
        ):
            result.append({
                "source_pointer": pointer,
                "object_id": object_id,
                "source_sha256": source_sha256,
            })
    return result


def attach_edit_events(
    episode_evidence: Dict[str, Any],
    edit_events: Iterable[Dict[str, Any]],
) -> Dict[str, Any]:
    """Attach edit records by episode time only; timing never asserts causality."""
    episodes = episode_evidence.get("episodes")
    if not isinstance(episodes, list):
        return episode_evidence
    edits = [event for event in edit_events if isinstance(event, dict)]
    for episode in episodes:
        if not isinstance(episode, dict):
            continue
        event_times = [
            _time_value(item.get("timestamp"))
            for item in episode.get("events", [])
            if isinstance(item, dict)
        ]
        exact_evidence_timestamp_used = False
        for evidence in episode.get("typed_evidence_events", []) or []:
            if not isinstance(evidence, dict):
                continue
            pairing = evidence.get("exact_pairing")
            pairing = pairing if isinstance(pairing, dict) else {}
            if (pairing.get("state") == "exact_content_match"
                    and pairing.get("basis") == "exact_prompt_completion_content_hash"):
                event_time = _time_value(evidence.get("timestamp"))
                if event_time is not None:
                    event_times.append(event_time)
                    exact_evidence_timestamp_used = True
        event_times = [value for value in event_times if value is not None]
        linked: List[Dict[str, Any]] = []
        if event_times:
            start, end = min(event_times), max(event_times)
            for edit in edits:
                edit_time = _time_value(edit.get("timestamp"))
                if edit_time is None or not start <= edit_time <= end:
                    continue
                linked.append({
                    "edit_event_id": edit.get("event_id"),
                    "timestamp": edit.get("timestamp"),
                    "path": edit.get("path"),
                    "before_sha256": edit.get("before_sha256"),
                    "after_sha256": edit.get("after_sha256"),
                    "changed_ranges": edit.get("changed_ranges", []),
                    "changed_symbols": [
                        item for item in (edit.get("changed_symbols") or [])
                        if isinstance(item, dict)
                    ][:8],
                    "range_transitions": [
                        item for item in (edit.get("range_transitions") or [])
                        if isinstance(item, dict)
                    ][:8],
                    "source_pointer": edit.get("source_pointer"),
                    "association": "temporal_only",
                    "window_basis": (
                        "conversation_turn_and_exact_hash_paired_evidence_timestamps"
                        if exact_evidence_timestamp_used
                        else "conversation_turn_timestamps"
                    ),
                    "causality": "not_established",
                    "acceptance": "not_established",
                    "drill_down": {
                        "journal": ".pecs/continuity/edit_journal.jsonl",
                        "edit_event_id": edit.get("event_id"),
                    },
                })
        episode["temporally_associated_edits"] = linked[:8]
        episode["temporally_associated_edit_count"] = len(linked)
        episode["edit_link_state"] = "temporally_associated" if linked else "none_in_window"
    return episode_evidence


def _episode_time_bounds(episode: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    values = [
        _time_value(event.get("timestamp"))
        for event in episode.get("events", [])
        if isinstance(event, dict)
    ]
    for evidence in episode.get("typed_evidence_events", []) or []:
        if not isinstance(evidence, dict):
            continue
        pairing = evidence.get("exact_pairing")
        pairing = pairing if isinstance(pairing, dict) else {}
        if (pairing.get("state") == "exact_content_match"
                and pairing.get("basis") == "exact_prompt_completion_content_hash"):
            values.append(_time_value(evidence.get("timestamp")))
    values = [value for value in values if value is not None]
    return (min(values), max(values)) if values else None


def _symbol_revision_transition(
    edit: Dict[str, Any],
    expected_qualname: str,
) -> Optional[Dict[str, Any]]:
    """Resolve a changed symbol on both exact source revisions of one edit."""
    before_hash = str(edit.get("before_sha256") or "")
    after_hash = str(edit.get("after_sha256") or "")
    if not before_hash or not after_hash or before_hash == after_hash:
        return None

    for transition in edit.get("range_transitions", []) or []:
        if not isinstance(transition, dict):
            continue
        if (
            transition.get("qualname") == expected_qualname
            and transition.get("historical_source_sha256") == before_hash
            and transition.get("current_source_sha256") == after_hash
        ):
            return {
                "historical_range": transition.get("historical_range"),
                "current_range": transition.get("current_range"),
                "resolution": transition.get("resolution"),
            }

    def matching_symbol_rows(key: str) -> List[Dict[str, Any]]:
        rows = edit.get(key, [])
        if not isinstance(rows, list):
            return []
        return [
            row for row in rows
            if isinstance(row, dict) and row.get("qualname") == expected_qualname
        ]

    historical = matching_symbol_rows("historical_symbols")
    current = matching_symbol_rows("changed_symbols")
    if len(historical) != 1 or len(current) != 1:
        return None
    old_range = {
        "start_line": historical[0].get("start_line"),
        "end_line": historical[0].get("end_line"),
    }
    new_range = {
        "start_line": current[0].get("start_line"),
        "end_line": current[0].get("end_line"),
    }
    if not all(isinstance(value, int) for value in old_range.values()):
        return None
    if not all(isinstance(value, int) for value in new_range.values()):
        return None
    return {
        "historical_range": old_range,
        "current_range": new_range,
        "resolution": "exact_path_and_ast_qualname_across_source_hashes",
    }


def _revision_transition_edges(
    earlier: Dict[str, Any],
    later: Dict[str, Any],
    shared_object_ids: Iterable[str],
    edit_events: List[Dict[str, Any]],
    candidate_objects: Mapping[str, Dict[str, str]],
) -> List[Dict[str, Any]]:
    earlier_pointer = _episode_source_pointer(earlier)
    later_pointer = _episode_source_pointer(later)
    if not earlier_pointer or not later_pointer:
        return []
    earlier_bounds = _episode_time_bounds(earlier)
    later_bounds = _episode_time_bounds(later)
    if not earlier_bounds or not later_bounds:
        return []
    window_start = min(earlier_bounds[0], later_bounds[0])
    window_end = max(earlier_bounds[1], later_bounds[1])
    earlier_revisions = {
        str(object_id): str(source_hash)
        for object_id, source_hash in (
            (earlier.get("candidate_binding") or {}).get("object_revisions", [])
        )
        if isinstance(object_id, str) and isinstance(source_hash, str)
    }
    later_revisions = {
        str(object_id): str(source_hash)
        for object_id, source_hash in (
            (later.get("candidate_binding") or {}).get("object_revisions", [])
        )
        if isinstance(object_id, str) and isinstance(source_hash, str)
    }
    output: List[Dict[str, Any]] = []
    for object_id in sorted(set(shared_object_ids)):
        descriptor = candidate_objects.get(object_id, {})
        path = str(descriptor.get("file") or "").replace("\\", "/")
        qualname = str(descriptor.get("qualname") or "")
        if not path or not qualname:
            continue
        for edit in edit_events:
            if str(edit.get("path") or "").replace("\\", "/") != path:
                continue
            edit_time = _time_value(edit.get("timestamp"))
            if edit_time is None or not window_start <= edit_time <= window_end:
                continue
            revision = _symbol_revision_transition(edit, qualname)
            edit_id = str(edit.get("event_id") or "")
            edit_pointer = edit.get("source_pointer")
            if (
                not revision
                or not edit_id
                or not isinstance(edit_pointer, dict)
                or not edit_pointer.get("journal")
            ):
                continue
            before_hash = str(edit.get("before_sha256") or "")
            after_hash = str(edit.get("after_sha256") or "")
            earlier_hash = earlier_revisions.get(object_id)
            later_hash = later_revisions.get(object_id)
            if earlier_hash and earlier_hash != before_hash:
                continue
            if later_hash and later_hash != after_hash:
                continue
            revision_binding = (
                "both_episode_revisions_match_edit"
                if earlier_hash and later_hash else
                "partial_episode_revision_match"
                if earlier_hash or later_hash else
                "episode_revision_hashes_not_provided"
            )
            output.append({
                "from_episode_id": earlier.get("episode_id"),
                "to_episode_id": later.get("episode_id"),
                "edge_type": "candidate_revision_transition_association",
                "candidate_node_id": object_id,
                "file": path,
                "symbol": qualname,
                "edit_event_id": edit_id,
                "before_sha256": before_hash,
                "after_sha256": after_hash,
                "historical_range": revision["historical_range"],
                "current_range": revision["current_range"],
                "range_resolution": revision["resolution"],
                "revision_binding": revision_binding,
                "association_method": (
                    "exact_candidate_id_path_ast_qualname_and_edit_time"
                ),
                "source_pointers": {
                    "from_episode": earlier_pointer,
                    "edit": {
                        **dict(edit_pointer),
                        "event_id": edit_id,
                        "path": path,
                        "before_sha256": before_hash,
                        "after_sha256": after_hash,
                    },
                    "to_episode": later_pointer,
                },
                "identity": "same_candidate_symbol_across_file_revisions",
                "causality": "not_established",
                "acceptance": "not_established",
                "outcome": "not_established",
            })
    return output


def _potential_episode_pairs(
    bindings: List[Tuple[set, set]],
    texts: List[str],
    similarity_engine: Any,
    similarity_fn: Optional[Any] = None,
    *,
    pair_limit: int = 1_000_000,
) -> Optional[List[Tuple[int, int]]]:
    """Return pairs that can emit evidence, or None when a safe sparse plan is too dense.

    Under the deterministic TF-IDF backend, a positive cosine similarity requires
    at least one shared fitted feature. Exact object/revision associations also
    require a shared binding. The normal all-pairs path remains the fallback for
    embedding backends and dense inputs.
    """
    if (
        similarity_engine.backend != "tfidf_synonym_fallback"
        or SEMANTIC_ASSOCIATION_THRESHOLD <= 0
    ):
        return None

    pairs: set[Tuple[int, int]] = set()

    def add_posting_pairs(postings: Mapping[Any, List[int]]) -> bool:
        for indices in postings.values():
            for offset, left_index in enumerate(indices):
                for right_index in indices[offset + 1:]:
                    pairs.add((left_index, right_index))
                    if len(pairs) > pair_limit:
                        return False
        return True

    text_groups: Dict[str, List[int]] = {}
    for index, text in enumerate(texts):
        text_groups.setdefault(text, []).append(index)
    unique_texts = list(text_groups)
    feature_postings: Dict[str, List[int]] = {}
    for text_index, text in enumerate(unique_texts):
        vector = similarity_engine._vectors.get(text, {})
        if not isinstance(vector, dict):
            # Unexpected fitted-vector shape: use the reference exhaustive path.
            return None
        for feature in vector:
            feature_postings.setdefault(feature, []).append(text_index)
    text_pairs: set[Tuple[int, int]] = set()
    for indices in feature_postings.values():
        for offset, left_index in enumerate(indices):
            for right_index in indices[offset + 1:]:
                text_pairs.add((left_index, right_index))
                if len(text_pairs) > pair_limit:
                    return None

    pairs: set[Tuple[int, int]] = set()
    score_pair = similarity_fn or similarity_engine.similarity
    for left_text_index, right_text_index in sorted(text_pairs):
        left_text = unique_texts[left_text_index]
        right_text = unique_texts[right_text_index]
        if score_pair(left_text, right_text) < SEMANTIC_ASSOCIATION_THRESHOLD:
            continue
        for left_index in text_groups[left_text]:
            for right_index in text_groups[right_text]:
                pairs.add(tuple(sorted((left_index, right_index))))
                if len(pairs) > pair_limit:
                    return None
    for text in unique_texts:
        indices = text_groups[text]
        if score_pair(text, text) < SEMANTIC_ASSOCIATION_THRESHOLD:
            continue
        for offset, left_index in enumerate(indices):
            for right_index in indices[offset + 1:]:
                pairs.add((left_index, right_index))
                if len(pairs) > pair_limit:
                    return None

    # Shared object IDs/revisions can produce exact or unresolved identity
    # evidence even when their episode text has no lexical overlap.
    object_postings: Dict[str, List[int]] = {}
    revision_postings: Dict[Tuple[str, str], List[int]] = {}
    for index, (object_ids, revisions) in enumerate(bindings):
        for object_id in object_ids:
            object_postings.setdefault(object_id, []).append(index)
        for revision in revisions:
            revision_postings.setdefault(revision, []).append(index)
    if not add_posting_pairs(object_postings) or not add_posting_pairs(revision_postings):
        return None
    return sorted(pairs)


def build_episode_chain(
    episodes: Iterable[Dict[str, Any]],
    edit_events: Iterable[Dict[str, Any]] = (),
    candidate_objects: Optional[Mapping[str, Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """Connect only exact shared object IDs or explicitly labeled topic similarity."""
    items = [episode for episode in episodes if isinstance(episode, dict)]
    edits = [event for event in edit_events if isinstance(event, dict)]
    object_map = candidate_objects if isinstance(candidate_objects, Mapping) else {}
    from integrations.conversation_episodes import SemanticSimilarityEngine

    def episode_text(episode: Dict[str, Any]) -> str:
        parts = [str(episode.get("subject") or "")]
        for key in ("progress_cues", "reaction_signals"):
            values = episode.get(key, [])
            if isinstance(values, list):
                parts.extend(
                    str(value.get("type") or value.get("cue") or value.get("text") or "")
                    for value in values
                    if isinstance(value, dict)
                )
        return " ".join(part for part in parts if part)

    texts = [episode_text(episode) for episode in items]
    similarity_engine = SemanticSimilarityEngine()
    similarity_engine.fit(texts)
    # Many distinct episodes share the same short subject/reaction text. Keep
    # the full episode list in fit() so document frequencies stay unchanged,
    # then memoize only repeated ordered text pairs during this call.
    cached_similarity = lru_cache(maxsize=65536)(similarity_engine.similarity)
    edges: List[Dict[str, Any]] = []
    semantic_candidates: List[Tuple[int, int, float, Dict[str, Any]]] = []
    unresolved_links: List[Dict[str, Any]] = []
    for episode in items:
        episode_pointer = _episode_source_pointer(episode)
        for edit in episode.get("temporally_associated_edits", []):
            if not isinstance(edit, dict):
                continue
            edit_pointer = edit.get("source_pointer")
            edit_id = str(edit.get("edit_event_id") or "")
            if not episode_pointer or not isinstance(edit_pointer, dict) or not edit_id:
                unresolved_links.append({
                    "from_episode_id": episode.get("episode_id"),
                    "to_event_id": edit_id or None,
                    "identity": "unresolved",
                    "reason": "temporal_edit_source_pointer_or_event_id_missing",
                })
                continue
            edges.append({
                "from_episode_id": episode.get("episode_id"),
                "to_event_id": edit_id,
                "edge_type": "temporal_edit_association",
                "association_method": "user_to_consumer_to_user_time_window",
                "source_pointers": {
                    "episode": episode_pointer,
                    "edit": dict(edit_pointer),
                },
                "identity": "not_established",
                "causality": "not_established",
                "acceptance": "not_established",
                "outcome": "not_established",
            })

    bindings = []
    for episode in items:
        binding = episode.get("candidate_binding") or {}
        bindings.append((
            set(binding.get("object_ids", [])),
            {
                (item[0], item[1])
                for item in binding.get("object_revisions", [])
                if isinstance(item, (list, tuple)) and len(item) == 2
            },
        ))

    potential_pairs = _potential_episode_pairs(
        bindings, texts, similarity_engine, cached_similarity,
    )
    if potential_pairs is None:
        pair_indices = (
            (left_index, right_index)
            for left_index in range(len(items))
            for right_index in range(left_index + 1, len(items))
        )
    else:
        pair_indices = iter(potential_pairs)

    for index, right_index in pair_indices:
        left = items[index]
        left_ids, left_revisions = bindings[index]
        right = items[right_index]
        right_ids, right_revisions = bindings[right_index]
        shared_revisions = sorted(left_revisions & right_revisions)
        if shared_revisions:
            source_events = [
                {
                    "object_id": object_id,
                    "source_sha256": source_hash,
                    "from": _revision_source_events(left, object_id, source_hash),
                    "to": _revision_source_events(right, object_id, source_hash),
                }
                for object_id, source_hash in shared_revisions[:8]
            ]
            if all(item["from"] and item["to"] for item in source_events):
                edges.append({
                    "from_episode_id": left.get("episode_id"),
                    "to_episode_id": right.get("episode_id"),
                    "edge_type": "exact_object_association",
                    "object_revisions": [
                        {"object_id": object_id, "source_sha256": source_hash}
                        for object_id, source_hash in shared_revisions[:8]
                    ],
                    "source_events": source_events,
                    "identity": "exact_object_and_revision",
                    "causality": "not_established",
                    "outcome": "not_established",
                })
                continue
            unresolved_links.append({
                "from_episode_id": left.get("episode_id"),
                "to_episode_id": right.get("episode_id"),
                "object_revisions": [
                    {"object_id": object_id, "source_sha256": source_hash}
                    for object_id, source_hash in shared_revisions[:8]
                ],
                "identity": "unresolved",
                "reason": "exact_revision_source_event_pointer_missing",
            })

        shared_ids = sorted(left_ids & right_ids)
        transition_ids = [
            object_id for object_id in shared_ids
            if object_map.get(object_id, {}).get("file")
            and object_map.get(object_id, {}).get("qualname")
        ]
        if shared_ids and not transition_ids and left_revisions and right_revisions and not shared_revisions:
            unresolved_links.append({
                "from_episode_id": left.get("episode_id"),
                "to_episode_id": right.get("episode_id"),
                "object_ids": shared_ids[:8],
                "identity": "unresolved",
                "reason": "exact_source_revision_hash_missing_or_mismatched",
            })
        if transition_ids:
            left_bounds = _episode_time_bounds(left)
            right_bounds = _episode_time_bounds(right)
            if left_bounds and right_bounds:
                earlier, later = (
                    (left, right) if (left_bounds[0], str(left.get("episode_id")))
                    <= (right_bounds[0], str(right.get("episode_id")))
                    else (right, left)
                )
                transitions = _revision_transition_edges(
                    earlier, later, transition_ids, edits, object_map,
                )
                if transitions:
                    edges.extend(transitions)
                else:
                    unresolved_links.append({
                        "from_episode_id": left.get("episode_id"),
                        "to_episode_id": right.get("episode_id"),
                        "object_ids": transition_ids[:8],
                        "identity": "unresolved",
                        "reason": "exact_source_revision_transition_not_found",
                    })
            else:
                unresolved_links.append({
                    "from_episode_id": left.get("episode_id"),
                    "to_episode_id": right.get("episode_id"),
                    "object_ids": transition_ids[:8],
                    "identity": "unresolved",
                    "reason": "episode_timestamp_missing_for_revision_transition",
                })
        similarity = cached_similarity(texts[index], texts[right_index])
        if similarity >= SEMANTIC_ASSOCIATION_THRESHOLD:
            left_pointer = _episode_source_pointer(left)
            right_pointer = _episode_source_pointer(right)
            if not left_pointer or not right_pointer:
                unresolved_links.append({
                    "from_episode_id": left.get("episode_id"),
                    "to_episode_id": right.get("episode_id"),
                    "identity": "unresolved",
                    "reason": "semantic_episode_source_pointer_missing",
                    "similarity": round(similarity, 3),
                })
                continue
            semantic_candidates.append((
                index,
                right_index,
                similarity,
                {
                    "from_episode_id": left.get("episode_id"),
                    "to_episode_id": right.get("episode_id"),
                    "edge_type": "semantic_episode_association",
                    "similarity": round(similarity, 3),
                    "association_score": round(similarity, 6),
                    "association_method": similarity_engine.backend,
                    "source_pointers": {
                        "from": left_pointer,
                        "to": right_pointer,
                    },
                    "relationship": "semantic_relatedness_only",
                    "identity": "not_established",
                    "causality": "not_established",
                    "outcome": "not_established",
                },
            ))

    semantic_degree = [0] * len(items)
    selected_semantic_edges: List[Dict[str, Any]] = []
    for left_index, right_index, _similarity, edge in sorted(
        semantic_candidates,
        key=lambda item: (
            -item[2],
            str(item[3].get("from_episode_id") or ""),
            str(item[3].get("to_episode_id") or ""),
        ),
    ):
        if (
            semantic_degree[left_index] >= MAX_SEMANTIC_NEIGHBORS_PER_EPISODE
            or semantic_degree[right_index] >= MAX_SEMANTIC_NEIGHBORS_PER_EPISODE
        ):
            continue
        selected_semantic_edges.append(edge)
        semantic_degree[left_index] += 1
        semantic_degree[right_index] += 1

    edges.extend(selected_semantic_edges)
    semantic_edges_pruned = len(semantic_candidates) - len(selected_semantic_edges)
    return {
        "schema": "pecs.conversation_event_chain.v1",
        "episode_ids": [episode.get("episode_id") for episode in items],
        "edges": edges,
        "semantic_selection": {
            "threshold": SEMANTIC_ASSOCIATION_THRESHOLD,
            "candidate_edge_count": len(semantic_candidates),
            "selected_edge_count": len(selected_semantic_edges),
            "pruned_by_degree_bound": semantic_edges_pruned,
            "max_neighbors_per_episode": MAX_SEMANTIC_NEIGHBORS_PER_EPISODE,
            "density": (
                len(selected_semantic_edges) / (len(items) * (len(items) - 1) / 2)
                if len(items) > 1 else 0.0
            ),
        },
        "unresolved_links": unresolved_links,
        "unresolved_identity_policy": "no codeblock identity without exact object and revision evidence",
        "traversal": {
            "completed": True,
            "scope": "all_input_episodes",
            "episode_count": len(items),
            "episode_pair_count": len(items) * (len(items) - 1) // 2,
            "edge_count": len(edges),
            "unresolved_link_count": len(unresolved_links),
        },
    }

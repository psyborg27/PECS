"""Sourced conversation evidence for audits, separate from code authority."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List

SCHEMA = "pecs.conversation_history.v1"
_WORD = re.compile(r"[a-z0-9_]{3,}")
_THREAD_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_STOP = {"about", "after", "also", "been", "before", "code", "could", "does", "from", "have", "history", "into", "issue", "issues", "need", "that", "them", "this", "those", "with", "workspace"}
_OUTCOMES = {"accepted", "rejected", "regression", "unresolved", "observed", "unknown"}
_IDENTITY_NOISE = {
    "app", "base", "builder", "class", "core", "factory", "file", "frame",
    "function", "helper", "main", "manager", "module", "object", "service",
    "util", "utils", "widget", "window", "logic", "selected",
}
_GENERIC_QUERY_CONCEPTS = _IDENTITY_NOISE | {"note", "notes", "code", "implementation"}
_WORKSPACE_IDENTITY_TERMS = {
    "archive", "backup", "beta", "copy", "history", "snapshot", "test", "tests",
    "version",
}
_ACTION_ALIASES = {
    "add": {"add", "adds", "added", "adding", "insert", "inserts", "inserted",
            "send", "sends", "sent", "drop", "drops", "dropped", "attach",
            "attached", "append", "appended", "place", "placed", "create", "created"},
    "remove": {"remove", "removes", "removed", "delete", "deletes", "deleted",
               "detach", "detached", "discard", "discarded"},
    "update": {"update", "updates", "updated", "change", "changes", "changed",
               "modify", "modifies", "modified", "revise", "revised"},
    "restore": {"restore", "restores", "restored", "revert", "reverts", "reverted",
                "rollback", "rolled"},
}


def has_unconflicted_accepted_action_followup(
    associations: Any, query_actions: Iterable[str]
) -> bool:
    """Whether exact current-revision action evidence has uncontradicted acceptance.

    A rejection/regression cancels only the positive ranking hint when it is
    explicitly tied to the same source revision and action and has a cited user
    source. This preserves mixed evidence without asserting temporal supersession.
    """
    if not isinstance(associations, list):
        return False
    actions = {str(value).casefold() for value in query_actions if value}
    if not actions:
        return False

    def eligible(item: Any) -> bool:
        item_actions = item.get("matched_action_concepts") or [] if isinstance(item, dict) else []
        return (
            isinstance(item, dict)
            and item.get("association_type") == "temporal_edit_followup_same_subject"
            and item.get("identity") == "exact_candidate_path_symbol_and_current_source_revision"
            and bool(actions.intersection(
                str(value).casefold() for value in item_actions
            ))
        )

    accepted = [
        item for item in associations
        if eligible(item) and item.get("reported_outcome") == "user_reported_acceptance"
    ]
    if not accepted:
        return False
    for positive in accepted:
        revision = str(positive.get("after_sha256") or "").casefold()
        if not revision:
            continue
        positive_actions = actions.intersection(
            str(value).casefold() for value in (positive.get("matched_action_concepts") or [])
        )
        for reaction in associations:
            if not eligible(reaction) or reaction.get("reported_outcome") not in {
                "user_reported_rejection", "user_reported_regression",
                "user_reported_failure",
            }:
                continue
            if str(reaction.get("after_sha256") or "").casefold() != revision:
                continue
            reaction_actions = actions.intersection(
                str(value).casefold() for value in (reaction.get("matched_action_concepts") or [])
            )
            cited_user_source = any(
                isinstance(pointer, dict)
                and pointer.get("role") == "user"
                and pointer.get("message_id")
                for pointer in (reaction.get("source_pointers") or [])
            )
            if positive_actions.intersection(reaction_actions) and cited_user_source:
                return False
    return True


def _indexed_correlation(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: Dict[str, Any] = {}
    for key in ("object_ids", "error_ids", "result_ids"):
        raw = value.get(key, [])
        if isinstance(raw, list):
            items = raw
        elif raw:
            items = [raw]
        else:
            items = []
        identifiers = sorted({str(item).strip() for item in items if str(item).strip()})
        if identifiers:
            result[key] = identifiers
    hashes = value.get("source_hashes")
    if isinstance(hashes, dict):
        result["source_hashes"] = {
            str(path).replace("\\", "/").strip(): str(digest).strip()
            for path, digest in hashes.items()
            if str(path).strip() and isinstance(digest, str) and digest.strip()
        }
    if isinstance(value.get("query"), str):
        result["query"] = value["query"]
    outcome = str(value.get("validation_outcome", "") or "").strip().lower()
    if outcome in _OUTCOMES:
        result["validation_outcome"] = outcome
    superseded = value.get("superseded_by")
    if isinstance(superseded, str) and superseded.strip():
        result["superseded_by"] = superseded.strip()
    elif isinstance(superseded, list):
        values = [str(item).strip() for item in superseded if str(item).strip()]
        if values:
            result["superseded_by"] = values
    return result


def _adapter_pointer(value: Any) -> Dict[str, Any]:
    """Carry adapter source provenance (file/line/hash) into the index.

    Sources without native message IDs label their generated IDs and supply the
    original record location.  This pointer is navigation only: it never asserts
    a candidate identity or a causal relationship.
    """
    if not isinstance(value, dict):
        return {}
    allowed = (
        "file", "line", "event_hash", "artifact", "identity_source",
        "identity_basis", "role", "prompt_index",
    )
    pointer: Dict[str, Any] = {}
    for key in allowed:
        raw = value.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if key in ("line", "prompt_index"):
            if isinstance(raw, int):
                pointer[key] = raw
            continue
        text = str(raw).strip()
        if text:
            pointer[key] = text
    return pointer


def build_index(entries: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Index sourced turns and separate typed evidence sidecars."""
    threads: Dict[str, Dict[str, Any]] = {}
    evidence_events: List[Dict[str, Any]] = []
    progress_events: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        event_type = entry.get("event_type")
        if event_type == "chat_event":
            message = str(entry.get("message") or "").strip()
            source = str(entry.get("source") or "").strip()
            event_id = str(entry.get("event_id") or "").strip()
            if message and source and event_id:
                timestamp = entry.get("ts")
                progress_events.append({
                    "event_id": event_id,
                    "event_type": "chat_event",
                    "evidence_class": "consumer_progress_summary",
                    "source": source,
                    "timestamp": timestamp,
                    "text": message,
                    "text_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
                    # A summary's artifact event ID is not a native chat
                    # exporter ID. Candidate identity requires transcript
                    # records carrying the explicit consumer marker.
                    "candidate_binding": "unbound",
                    "candidate_ids": [],
                    "outcome": "not_classified",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                    "source_pointer": {
                        "artifact": ".pecs/ai_chat_history.json",
                        "event_id": event_id,
                        "workspace_root": str(entry.get("workspace_root") or "") or None,
                        "source": source,
                        "text_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
                        "pointer_basis": "history_artifact_event_id_not_native_chat_message_id",
                    },
                })
            continue
        if event_type in {"conversation_feedback", "edit_outcome"}:
            pairing = entry.get("exact_pairing")
            pairing = pairing if isinstance(pairing, dict) else {}
            pair_state = str(pairing.get("state") or "unpaired")
            paired_turn_id = (
                str(pairing.get("turn_id") or "")
                if pair_state == "exact_content_match" else ""
            )
            pointer = _adapter_pointer(entry.get("adapter_source_pointer"))
            evidence_events.append({
                "event_id": str(entry.get("event_id") or ""),
                "event_type": event_type,
                "evidence_class": str(entry.get("evidence_class") or event_type),
                "source": str(entry.get("source") or ""),
                "thread_id": str(entry.get("thread_id") or ""),
                "turn_id": paired_turn_id,
                "source_reported_label": str(entry.get("source_reported_label") or "unknown"),
                "reported_path": str(entry.get("reported_path") or "") or None,
                "content_hash": str(entry.get("content_hash") or ""),
                "exact_pairing": {
                    "state": pair_state,
                    "basis": "exact_prompt_completion_content_hash"
                    if paired_turn_id else "no_unique_exact_pair",
                },
                "timestamp": entry.get("source_timestamp"),
                "timestamp_state": str(entry.get("timestamp_state") or "unknown"),
                "source_pointer": {
                    "artifact": ".pecs/ai_chat_history.json",
                    "event_id": str(entry.get("event_id") or "") or None,
                    **pointer,
                },
                "candidate_binding": "unbound",
                "identity": "not_established",
                "implementation_causality": "not_established",
                "independent_verification": "not_established",
                "establishes_functional_success": False,
            })
            continue
        if event_type != "conversation_turn":
            continue
        thread_id = str(entry.get("thread_id", "") or "").strip()
        message_id = str(entry.get("message_id", "") or "").strip()
        role = entry.get("role")
        source = str(entry.get("source", "") or "").strip()
        if not thread_id or not message_id or role not in {"user", "assistant"} or not source:
            continue
        message = str(entry.get("message", "") or "")
        text_truncated = entry.get("text_truncated")
        source_truncated = text_truncated is True
        text_hash_scope = (
            "retrieved_text" if source_truncated else
            "source_text" if entry.get("source_text_sha256") else
            str(entry.get("text_hash_scope") or "") or None
        )
        source_text_sha256 = (
            str(entry.get("source_text_sha256") or "")
            if not source_truncated else ""
        )
        record = threads.setdefault(thread_id, {
            "thread_id": thread_id, "title": str(entry.get("title", "") or ""),
            "source": source, "complete": True, "declared_turn_count": None,
            "events": [],
        })
        record["complete"] = (
            record["complete"] and entry.get("source_complete") is True
            and not source_truncated
        )
        declared = entry.get("source_turn_count")
        if isinstance(declared, int) and not isinstance(declared, bool) and declared >= 0:
            if record["declared_turn_count"] not in (None, declared):
                record["complete"] = False
            record["declared_turn_count"] = declared
        else:
            record["complete"] = False
        indexed_event = {
            "thread_id": thread_id, "title": record["title"], "source": source,
            "event_id": str(entry.get("event_id", "") or ""),
            "turn_id": str(entry.get("turn_id", "") or ""), "message_id": message_id,
            "reply_to_message_id": str(entry.get("reply_to_message_id", "") or ""),
            "role": role, "ts": entry.get("ts", 0), "text": message,
            "sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
            "correlation": _indexed_correlation(entry.get("correlation")),
            "adapter_source_pointer": _adapter_pointer(entry.get("adapter_source_pointer")),
        }
        if isinstance(text_truncated, bool):
            indexed_event["text_truncated"] = text_truncated
        if text_hash_scope:
            indexed_event["text_hash_scope"] = text_hash_scope
        if source_text_sha256:
            indexed_event["source_text_sha256"] = source_text_sha256
        record["events"].append(indexed_event)
    for thread in threads.values():
        events = thread["events"]
        events.sort(key=lambda event: (
            event["ts"],
            event["turn_id"],
            0 if event["role"] == "user" else 1,
            event["message_id"],
        ))
        distinct_turns = {event["turn_id"] for event in events if event["turn_id"]}
        thread["observed_turn_count"] = len(distinct_turns)
        thread["message_count"] = len(events)
        thread["complete"] = bool(thread["complete"] and distinct_turns and
                                  len(distinct_turns) == thread["declared_turn_count"])
        thread["events"] = [
            {**event, "thread_complete": thread["complete"]}
            for event in thread["events"]
        ]
    evidence_events.sort(key=lambda event: (
        str(event.get("thread_id") or ""),
        str(event.get("turn_id") or ""),
        str(event.get("event_id") or ""),
    ))
    progress_events.sort(key=lambda event: (
        str(event.get("source") or ""),
        str(event.get("event_id") or ""),
    ))
    return {"schema": SCHEMA, "threads": {key: threads[key] for key in sorted(threads)},
            "evidence_events": evidence_events,
            "progress_events": progress_events,
            "progress_event_count": len(progress_events),
            "evidence_event_count": len(evidence_events),
            "thread_count": len(threads),
            "message_count": sum(item["message_count"] for item in threads.values())}


def candidate_history_evidence_by_node(
    index: Dict[str, Any],
    candidates: Iterable[Dict[str, Any]],
    query: str,
    limit: int = 25,
) -> Dict[str, Dict[str, Any]]:
    """Return explicitly object-correlated history without inferring outcomes."""
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")

    by_node: Dict[str, Dict[str, Any]] = {}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        node_id = str(candidate.get("node_id") or "").strip()
        file_path = str(candidate.get("file") or "").replace("\\", "/").strip()
        if node_id and node_id not in by_node:
            by_node[node_id] = {
                "file": file_path,
                "source_sha256": str(candidate.get("source_sha256") or "").strip(),
                "records": [],
            }

    threads = index.get("threads", {}) if isinstance(index, dict) else {}
    if not isinstance(threads, dict):
        threads = {}
    terms = set(_WORD.findall(query.lower())) - _STOP
    required_hits = min(2, len(terms))
    for thread in threads.values():
        if not isinstance(thread, dict):
            continue
        ordered_events = thread.get("events", []) or []
        for event_index, event in enumerate(ordered_events):
            if not isinstance(event, dict):
                continue
            correlation = _indexed_correlation(event.get("correlation"))
            object_ids = set(correlation.get("object_ids", []))
            if not object_ids:
                continue
            haystack_terms = set(_WORD.findall(
                (str(thread.get("title", "")) + " " + str(event.get("text", ""))).lower()))
            matched_terms = sorted(terms & haystack_terms)
            if terms and len(matched_terms) < required_hits:
                continue
            for node_id in object_ids.intersection(by_node):
                candidate = by_node[node_id]
                hashes = correlation.get("source_hashes", {})
                reported_hash = hashes.get(candidate["file"]) or hashes.get(node_id)
                current_hash = candidate["source_sha256"]
                if not reported_hash:
                    revision_state = "unknown"
                elif current_hash and reported_hash == current_hash:
                    revision_state = "current"
                elif current_hash:
                    revision_state = "stale"
                else:
                    revision_state = "unverified"
                event_id = str(event.get("event_id") or "").strip()
                thread_id = str(event.get("thread_id") or thread.get("thread_id") or "")
                message_id = str(event.get("message_id") or "")
                source_role = str(event.get("role") or "")
                validation_outcome = correlation.get("validation_outcome")
                candidate["records"].append({
                    "candidate_node_id": node_id,
                    "source": str(event.get("source") or thread.get("source") or ""),
                    "role": source_role,
                    "thread_id": thread_id,
                    "turn_id": str(event.get("turn_id") or ""),
                    "message_id": message_id,
                    "event_id": event_id,
                    "timestamp": event.get("ts"),
                    "text_sha256": str(event.get("sha256") or ""),
                    "matched_query_terms": matched_terms,
                    "query_match": correlation.get("query") == query,
                    # This field is reserved for feedback authored by the user.
                    # Preserve assistant metadata separately so no consumer can
                    # mistake an agent's own status for user acceptance/rejection.
                    "source_reported_outcome": (
                        validation_outcome if source_role == "user" else None
                    ),
                    "assistant_reported_outcome": (
                        validation_outcome if source_role == "assistant" else None
                    ),
                    "source_code_sha256": reported_hash,
                    "current_source_sha256": current_hash or None,
                    "code_revision_state": revision_state,
                    "superseded_by": correlation.get("superseded_by"),
                    "independent_verification": "not_established",
                    "source_pointer": {
                        "artifact": ".pecs/continuity/conversation_history_index.json",
                        "event_id": event_id or None,
                        "thread_id": thread_id,
                        "turn_id": str(event.get("turn_id") or ""),
                        "message_id": message_id,
                        "text_sha256": str(event.get("sha256") or ""),
                        **({"text_truncated": True, "text_hash_scope": "retrieved_text"}
                           if event.get("text_truncated") is True else {}),
                        **({"text_hash_scope": "source_text"}
                           if event.get("source_text_sha256") else {}),
                        **({"source_text_sha256": event["source_text_sha256"]}
                           if event.get("source_text_sha256") else {}),
                    },
                    # Nearby turns are supplied only as drill-down leads. Their
                    # proximity in a transcript does not establish that they
                    # describe this implementation or caused its outcome.
                    "nearby_chat_context": _nearby_context_pointers(
                        ordered_events, event_index, event,
                    ),
                })

    def timestamp_key(value: Any) -> tuple:
        try:
            return 0, float(value)
        except (TypeError, ValueError):
            return 1, str(value or "")

    result: Dict[str, Dict[str, Any]] = {}
    for node_id, candidate in by_node.items():
        records = candidate["records"]
        records.sort(key=lambda item: (
            timestamp_key(item.get("timestamp")), item["thread_id"], item["message_id"]))
        result[node_id] = {
            "state": "available" if records else "unknown",
            "reason": (
                "explicit candidate object correlation found"
                if records else
                "no query-matched history explicitly names this candidate object"
            ),
            "total_record_count": len(records),
            "truncated": len(records) > limit,
            "records": records[:limit],
        }
    return result


def candidate_episode_associations_by_node(
    index: Dict[str, Any],
    candidates: Iterable[Dict[str, Any]],
    episodes: Iterable[Dict[str, Any]],
    query: str,
    limit: int = 4,
) -> Dict[str, Dict[str, Any]]:
    """Infer bounded candidate/episode links from cited chat language.

    These links are deliberately separate from ``candidate_binding`` and exact
    object correlation. A candidate is associated only when the episode names
    its path/symbol, or when at least two candidate identity anchors occur in
    the cited episode and overlap the request. The result never asserts that an
    edit happened, that the candidate caused an outcome, or that the reported
    outcome was independently verified.
    """
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        raise ValueError("limit must be an integer from 1 to 20")
    episode_rows = [episode for episode in episodes if isinstance(episode, dict)]

    def words(value: str) -> set[str]:
        # Split code identifiers only for comparing a candidate identity with
        # natural-language descriptions. Exact whole identifiers are checked
        # separately and fragments alone are never sufficient to create a link.
        camel = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value or "")
        return {
            token.casefold()
            for token in re.findall(r"[A-Za-z0-9]+", camel.replace("_", " "))
            if len(token) >= 3 and not token.isdigit()
        }

    def candidate_actions(value: str) -> set[str]:
        found = words(value)
        return {canonical for canonical, aliases in _ACTION_ALIASES.items()
                if found & aliases}

    def text_actions(value: str) -> set[str]:
        found = words(value)
        return {canonical for canonical, aliases in _ACTION_ALIASES.items()
                if found & aliases}

    # Reuse lexical facts for source messages that appear in more than one
    # episode or candidate association. Keep original-case and casefolded token
    # views separate: the former preserves CamelCase identity anchors, while
    # the latter matches the historical episode-level behavior.
    event_lexical_facts: Dict[int, Tuple[str, set[str], set[str]]] = {}

    def lexical_facts(event: Dict[str, Any]) -> Tuple[str, set[str], set[str]]:
        key = id(event)
        cached = event_lexical_facts.get(key)
        if cached is None:
            raw = str(event.get("text") or "")
            folded = raw.casefold()
            cached = (folded, words(raw), words(folded))
            event_lexical_facts[key] = cached
        return cached

    def actions_for_terms(terms: set[str]) -> set[str]:
        return {canonical for canonical, aliases in _ACTION_ALIASES.items()
                if terms & aliases}

    def timestamp(value: Any):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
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

    def episode_bounds(episode: Dict[str, Any]):
        values = [
            timestamp(event.get("timestamp"))
            for event in episode.get("events", []) or []
            if isinstance(event, dict)
        ]
        for evidence in episode.get("typed_evidence_events", []) or []:
            if not isinstance(evidence, dict):
                continue
            pairing = evidence.get("exact_pairing")
            pairing = pairing if isinstance(pairing, dict) else {}
            if (pairing.get("state") == "exact_content_match"
                    and pairing.get("basis") == "exact_prompt_completion_content_hash"):
                values.append(timestamp(evidence.get("timestamp")))
        values = [value for value in values if value is not None]
        return (min(values), max(values)) if values else None

    query_terms = words(query)
    query_actions = text_actions(query)
    query_concepts = query_terms - _IDENTITY_NOISE - {
        alias for aliases in _ACTION_ALIASES.values() for alias in aliases
    }
    if not query_concepts:
        query_concepts = query_terms - _IDENTITY_NOISE
    specific_query_concepts = query_concepts - _GENERIC_QUERY_CONCEPTS

    thread_events: Dict[tuple[str, str], Dict[str, Any]] = {}
    threads = index.get("threads", {}) if isinstance(index, dict) else {}
    if isinstance(threads, dict):
        for thread_id, thread in threads.items():
            if not isinstance(thread, dict):
                continue
            for event in thread.get("events", []) or []:
                if not isinstance(event, dict):
                    continue
                message_id = str(event.get("message_id") or "")
                if message_id:
                    thread_events[(str(thread_id), message_id)] = event

    by_node: Dict[str, Dict[str, Any]] = {}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        node_id = str(candidate.get("node_id") or "").strip()
        if not node_id:
            continue
        file_path = str(candidate.get("file") or "").replace("\\", "/").strip()
        class_name = str(candidate.get("probable_class") or candidate.get("class_name") or "").strip()
        method_name = str(candidate.get("probable_method") or candidate.get("method_name") or "").strip()
        basename = file_path.rsplit("/", 1)[-1]
        stem = basename.rsplit(".", 1)[0]
        # Workspace labels and copy-path markers classify a candidate's role;
        # they are not feature-language anchors for linking history.
        identity = " ".join((stem, class_name, method_name))
        identity_terms = words(identity) - _IDENTITY_NOISE - _WORKSPACE_IDENTITY_TERMS
        identity_terms -= {
            alias for aliases in _ACTION_ALIASES.values() for alias in aliases
        }
        identity_actions = candidate_actions(method_name)
        # If the request has a distinctive feature term (for example
        # ``annotation``), a generic workspace/folder match such as ``notes``
        # cannot make an unrelated function history-relevant by itself.
        active_query_concepts = specific_query_concepts or query_concepts
        related_query_terms = identity_terms & active_query_concepts
        related_query_actions = identity_actions & query_actions
        by_node[node_id] = {
            "file": file_path,
            "class_name": class_name,
            "method_name": method_name,
            "identity_terms": identity_terms,
            "identity_actions": identity_actions,
            "query_terms": related_query_terms,
            "query_actions": related_query_actions,
            "qualname": ".".join(part for part in (class_name, method_name) if part),
            "source_sha256": str(candidate.get("source_sha256") or ""),
            "basename": basename,
            "direct_reference_values": tuple(
                (label, str(value or "").casefold())
                for label, value in (("path", file_path), ("filename", basename),
                                     ("symbol", method_name), ("class", class_name))
                if len(str(value or "")) >= 4
            ),
            "message_reference_values": tuple(
                str(value or "").casefold()
                for value in (file_path, basename, method_name, class_name)
                if len(str(value or "")) >= 4
            ),
            "stem": stem,
            "episodes": [],
            "edit_attempts": [],
        }

    episode_rows = [episode for episode in episode_rows if episode.get("episode_id")]
    episodes_by_thread: Dict[str, List[Dict[str, Any]]] = {}
    for episode in episode_rows:
        thread_id = str(episode.get("thread_id") or "")
        bounds = episode_bounds(episode)
        if thread_id and bounds:
            episodes_by_thread.setdefault(thread_id, []).append(episode)
    for values in episodes_by_thread.values():
        values.sort(key=lambda episode: (
            episode_bounds(episode)[0], str(episode.get("episode_id") or "")
        ))

    for episode in episode_rows:
        episode_id = str(episode.get("episode_id") or "").strip()
        thread_id = str(episode.get("thread_id") or "").strip()
        binding = episode.get("candidate_binding")
        binding = binding if isinstance(binding, dict) else {}
        exact_ids = {str(value) for value in binding.get("object_ids", []) if value}
        source_events = []
        for item in episode.get("events", []) or []:
            if not isinstance(item, dict):
                continue
            pointer = item.get("source_pointer")
            pointer = pointer if isinstance(pointer, dict) else {}
            message_id = str(pointer.get("message_id") or "")
            event = thread_events.get((str(pointer.get("thread_id") or thread_id), message_id))
            if isinstance(event, dict):
                source_events.append((event, item.get("role") or event.get("role")))
        if not source_events:
            continue
        texts = [(str(event.get("text") or ""), str(role or ""), event)
                 for event, role in source_events]
        joined = "\n".join(text for text, _, _ in texts).casefold()
        # Newlines delimit tokens, so tokenizing each already-casefolded event
        # yields the same ordered-token set as tokenizing the joined text.
        episode_terms: set[str] = set()
        for _, _, event in texts:
            episode_terms.update(lexical_facts(event)[2])
        episode_actions = actions_for_terms(episode_terms)
        temporal_edits = episode.get("temporally_associated_edits", [])
        temporal_edits = temporal_edits if isinstance(temporal_edits, list) else []
        for node_id, candidate in by_node.items():
            if node_id in exact_ids or not (candidate["query_terms"] or candidate["query_actions"]):
                continue

            candidate_path = candidate["file"].casefold()
            for edit in temporal_edits:
                if not isinstance(edit, dict):
                    continue
                edit_path = str(edit.get("path") or "").replace("\\", "/").casefold()
                if not candidate_path or edit_path != candidate_path:
                    continue
                after_hash = str(edit.get("after_sha256") or "")
                if not candidate["source_sha256"] or after_hash != candidate["source_sha256"]:
                    continue
                symbols = edit.get("changed_symbols", [])
                if not isinstance(symbols, list):
                    continue
                exact_symbol = next((
                    symbol for symbol in symbols
                    if isinstance(symbol, dict)
                    and str(symbol.get("qualname") or "") == candidate["qualname"]
                ), None)
                if not exact_symbol or not candidate["qualname"]:
                    continue
                candidate["edit_attempts"].append({
                    "episode_id": episode_id,
                    "thread_id": thread_id,
                    "episode_end": episode_bounds(episode)[1]
                    if episode_bounds(episode) else None,
                    "edit_event_id": edit.get("edit_event_id"),
                    "edit_timestamp": edit.get("timestamp"),
                    "edit_path": edit_path,
                    "edit_qualname": candidate["qualname"],
                    "edit_line_range": {
                        "start": exact_symbol.get("start_line"),
                        "end": exact_symbol.get("end_line"),
                    },
                    "before_sha256": edit.get("before_sha256"),
                    "after_sha256": after_hash,
                    "source_pointer": edit.get("source_pointer"),
                    "drill_down": edit.get("drill_down"),
                })

            direct_matches = []
            for label, normalized in candidate["direct_reference_values"]:
                if normalized in joined:
                    direct_matches.append(label)

            matched_terms = episode_terms & candidate["identity_terms"]
            matched_query_terms = matched_terms & candidate["query_terms"]
            matched_actions = episode_actions & candidate["identity_actions"]
            # A direct path/symbol mention is a reported reference. Otherwise
            # require at least two discriminating identity anchors, including a
            # query concept; an action overlap can support but never replace it.
            required_anchor_count = min(2, len(candidate["query_terms"]))
            inferred_ok = (
                bool(matched_query_terms)
                and len(matched_terms) >= max(2, required_anchor_count)
            )
            if not direct_matches and not inferred_ok:
                continue
            matched_roles = sorted({
                role for _text, role, event in texts
                if lexical_facts(event)[1] & candidate["identity_terms"]
            })
            pointers = []
            for _text, role, event in texts:
                message_text, message_terms, _folded_terms = lexical_facts(event)
                direct_in_message = any(
                    value in message_text
                    for value in candidate["message_reference_values"]
                )
                if not (direct_in_message or
                        (message_terms & candidate["identity_terms"])):
                    continue
                pointers.append({
                    "artifact": ".pecs/continuity/conversation_history_index.json",
                    "thread_id": str(event.get("thread_id") or thread_id),
                    "turn_id": str(event.get("turn_id") or ""),
                    "message_id": str(event.get("message_id") or ""),
                    "event_id": str(event.get("event_id") or "") or None,
                    "text_sha256": str(event.get("sha256") or ""),
                    "role": role,
                    **({"text_truncated": True, "text_hash_scope": "retrieved_text"}
                       if event.get("text_truncated") is True else {}),
                    **({"text_hash_scope": "source_text"}
                       if event.get("source_text_sha256") else {}),
                    **({"source_text_sha256": event["source_text_sha256"]}
                       if event.get("source_text_sha256") else {}),
                    "thread_coverage": (
                        "complete" if event.get("thread_complete") else "partial_or_unknown"
                    ),
                })
            pointer_keys = set()
            unique_pointers = []
            for pointer in pointers:
                key = (pointer["thread_id"], pointer["message_id"])
                if key not in pointer_keys:
                    pointer_keys.add(key)
                    unique_pointers.append(pointer)
            causality = episode.get("causality_assessment")
            causality = causality if isinstance(causality, dict) else {}
            typed_evidence = []
            for evidence in episode.get("typed_evidence_events", [])[:3]:
                if not isinstance(evidence, dict):
                    continue
                typed_evidence.append({
                    key: evidence.get(key)
                    for key in (
                        "event_id", "event_type", "evidence_class",
                        "source_reported_label", "reported_path", "exact_pairing",
                        "timestamp", "timestamp_state", "source_pointer",
                        "candidate_binding", "identity", "implementation_causality",
                        "independent_verification", "establishes_functional_success",
                    )
                    if key in evidence
                })
            candidate["episodes"].append({
                "episode_id": episode_id or None,
                "association_type": "reported_code_reference" if direct_matches else "inferred_language_match",
                "association_state": "reported_reference" if direct_matches else "inferred_uncertain",
                "direct_reference_kinds": direct_matches,
                "matched_candidate_anchors": sorted(matched_terms)[:8],
                "matched_query_anchors": sorted(matched_query_terms)[:8],
                "matched_action_concepts": sorted(matched_actions)[:4],
                "query_action_concepts": sorted(candidate["query_actions"])[:4],
                "supporting_roles": matched_roles,
                "source_pointers": unique_pointers[:4],
                "typed_evidence_events": typed_evidence,
                "episode_context_ref": {
                    "source": "conversation_episode_evidence",
                    "episode_id": episode_id or None,
                    "note": "Resolve the cited episode for its user reaction and full turn pointers.",
                },
                "reported_outcome": causality.get("state", "association_only"),
                "outcome_scope": "episode_level_unattributed",
                "claim_status": "source_reported_not_independently_verified",
                "identity": "not_established",
                "implementation_causality": "not_established",
                "independent_verification": "not_established",
                "uncertainty": (
                    "Chat text names this candidate path or symbol; this reports a reference, "
                    "not proof of an edit or its outcome."
                    if direct_matches else
                    "Inferred from multiple query-relevant code-identity terms in the episode; "
                    "association may be ambiguous and is not proof of an edit or causality."
                ),
                "query_similarity": (
                    (episode.get("pairing") or {}).get("query_similarity")
                    if isinstance(episode.get("pairing"), dict) else None
                ),
            })

    for node_id, candidate in by_node.items():
        for attempt in candidate["edit_attempts"]:
            thread_episodes = episodes_by_thread.get(attempt["thread_id"], [])
            attempt_position = next((
                index for index, episode in enumerate(thread_episodes)
                if episode.get("episode_id") == attempt["episode_id"]
            ), None)
            if attempt_position is None or attempt_position + 1 >= len(thread_episodes):
                continue
            feedback_episode = thread_episodes[attempt_position + 1]
            feedback_bounds = episode_bounds(feedback_episode)
            if not feedback_bounds or feedback_bounds[0] <= (attempt.get("episode_end") or 0):
                continue
            pairing = feedback_episode.get("pairing")
            pairing = pairing if isinstance(pairing, dict) else {}
            if pairing.get("subject_transition") != "same_subject_continuation":
                continue
            attribution = feedback_episode.get("reaction_attribution")
            attribution = attribution if isinstance(attribution, dict) else {}
            if attribution.get("state") == "embedded_material_unattributed":
                continue
            causality = feedback_episode.get("causality_assessment")
            causality = causality if isinstance(causality, dict) else {}
            outcome = str(causality.get("state") or "")
            if outcome not in {
                "user_reported_regression", "user_reported_rejection",
                "user_reported_failure", "user_reported_acceptance",
                "user_stated_architectural_constraint",
                "user_stated_correction_or_direction",
            }:
                continue
            user_event = next((
                event for event in feedback_episode.get("events", []) or []
                if isinstance(event, dict) and event.get("role") == "user"
            ), None)
            user_pointer = user_event.get("source_pointer") if isinstance(user_event, dict) else None
            if not isinstance(user_pointer, dict) or not user_pointer.get("message_id"):
                continue
            pairing_similarity = pairing.get("subject_similarity_to_prior_user_turn")
            candidate["episodes"].append({
                "episode_id": feedback_episode.get("episode_id"),
                "association_type": "temporal_edit_followup_same_subject",
                "association_state": "inferred_temporal_followup",
                "attempt_episode_id": attempt["episode_id"],
                "attempt_episode_ref": {
                    "source": "conversation_episode_evidence",
                    "episode_id": attempt["episode_id"],
                },
                "edit_event_id": attempt["edit_event_id"],
                "edit_path": attempt["edit_path"],
                "edit_symbol": attempt["edit_qualname"],
                "edit_line_range": attempt["edit_line_range"],
                "before_sha256": attempt["before_sha256"],
                "after_sha256": attempt["after_sha256"],
                "edit_source_pointer": attempt["source_pointer"],
                "edit_drill_down": attempt["drill_down"],
                "matched_candidate_anchors": [attempt["edit_qualname"]],
                "matched_query_anchors": sorted(candidate["query_terms"])[:8],
                "matched_action_concepts": sorted(candidate["query_actions"])[:4],
                "source_pointers": [{**user_pointer, "role": "user"}],
                "episode_context_ref": {
                    "source": "conversation_episode_evidence",
                    "episode_id": feedback_episode.get("episode_id"),
                    "note": "Resolve this user response and the preceding attempt episode.",
                },
                "reported_outcome": outcome,
                "outcome_scope": "user_feedback_after_exact_candidate_edit_with_same_subject_transition",
                "claim_status": "source_reported_not_independently_verified",
                "identity": "exact_candidate_path_symbol_and_current_source_revision",
                "implementation_causality": "not_established",
                "independent_verification": "not_established",
                "subject_transition": pairing.get("subject_transition"),
                "subject_similarity_to_prior_user_turn": pairing_similarity,
                "query_similarity": pairing.get("query_similarity"),
                "uncertainty": (
                    "The daemon edit matches this candidate's exact path, AST symbol, and source revision. "
                    "A later user episode continues the same subject; this is temporal/contextual association, "
                    "not proof the user response was caused by that edit."
                ),
            })

    result: Dict[str, Dict[str, Any]] = {}
    for node_id, candidate in by_node.items():
        associations = candidate["episodes"]
        associations.sort(key=lambda item: (
            0 if item["association_type"] == "temporal_edit_followup_same_subject" else
            1 if item["association_state"] == "reported_reference" else 2,
            -len(item["matched_query_anchors"]),
            -len(item["matched_candidate_anchors"]),
            -int(bool(item.get("matched_action_concepts"))),
            -(float(item.get("query_similarity") or 0.0)),
            str(item.get("episode_id") or ""),
        ))
        result[node_id] = {
            "state": "inferred_available" if associations else "unknown",
            "total_association_count": len(associations),
            "truncated": len(associations) > limit,
            "episodes": associations[:limit],
        }
    return result


def _nearby_context_pointers(events: List[Dict[str, Any]], index: int,
                             source_event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return at most two provenance pointers around a candidate-linked turn.

    Explicit reply links are distinguished from chronological neighbors. No
    text, outcome, or causal relationship is inferred into the projection.
    """
    message_id = str(source_event.get("message_id") or "")
    explicit_target = str(source_event.get("reply_to_message_id") or "")
    candidates = []
    for neighbor_index in (index - 1, index + 1):
        if not 0 <= neighbor_index < len(events):
            continue
        neighbor = events[neighbor_index]
        neighbor_id = str(neighbor.get("message_id") or "")
        if not neighbor_id or neighbor_id == message_id:
            continue
        explicit = bool(
            (explicit_target and neighbor_id == explicit_target)
            or str(neighbor.get("reply_to_message_id") or "") == message_id
        )
        candidates.append((0 if explicit else 1, abs(neighbor_index - index), neighbor))
    candidates.sort(key=lambda item: (item[0], item[1],
                                     str(item[2].get("message_id") or "")))
    output = []
    for explicit_rank, _, neighbor in candidates[:2]:
        output.append({
            "role": str(neighbor.get("role") or ""),
            "association_basis": (
                "explicit_reply_to_message_id" if explicit_rank == 0
                else "adjacent_transcript_message"
            ),
            "association_uncertainty": (
                "explicit_message_reference; causal_relationship_not_established"
                if explicit_rank == 0 else
                "contextual_proximity_only; relevance_and_causality_unverified"
            ),
            "consumer_action": (
                "read the linked chat context for a possible user reaction; do not treat "
                "transcript proximity as candidate attribution"
            ),
            "source_pointer": {
                "artifact": ".pecs/continuity/conversation_history_index.json",
                "event_id": str(neighbor.get("event_id") or "") or None,
                "thread_id": str(neighbor.get("thread_id") or ""),
                "turn_id": str(neighbor.get("turn_id") or ""),
                "message_id": str(neighbor.get("message_id") or ""),
                "text_sha256": str(neighbor.get("sha256") or ""),
                "thread_coverage": (
                    "complete" if neighbor.get("thread_complete") else "partial_or_unknown"
                ),
            },
        })
    return output


def lookup_history(index: Dict[str, Any], query: str = "", thread_ids: Iterable[str] = (),
                   limit: int = 25, offset: int = 0, full_text: bool = False) -> Dict[str, Any]:
    """Return attributable text and source coverage; never infer a bug outcome."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    requested = list(dict.fromkeys(str(item).strip() for item in thread_ids if str(item).strip()))
    if not requested:
        requested = list(dict.fromkeys(_THREAD_ID.findall(query)))
    threads = index.get("threads", {}) if isinstance(index, dict) else {}
    if not isinstance(threads, dict):
        threads = {}
    coverage = {thread_id: ("not_ingested" if thread_id not in threads else
                           "complete" if threads[thread_id].get("complete") else "partial")
                for thread_id in requested}
    selected = [threads[key] for key in (requested or sorted(threads)) if key in threads]
    terms = set(_WORD.findall(query.lower())) - _STOP
    required_hits = min(2, len(terms))
    records: List[Dict[str, Any]] = []
    for thread in selected:
        for event in thread.get("events", []):
            if not isinstance(event, dict):
                continue
            haystack_terms = set(_WORD.findall(
                (str(thread.get("title", "")) + " " + str(event.get("text", ""))).lower()))
            hits = len(terms & haystack_terms)
            if not requested and terms and hits < required_hits:
                continue
            records.append({**event, "match_terms": hits})
    records.sort(key=lambda event: (-event["match_terms"], event["thread_id"], event["ts"], event["message_id"]))
    page = []
    for event in records[offset:offset + limit]:
        item = dict(event)
        item.pop("match_terms")
        if not full_text and len(item["text"]) > 2000:
            item["text"] = item["text"][:2000]
            item["audit_text_truncated"] = True
            item["audit_text_sha256"] = hashlib.sha256(
                item["text"].encode("utf-8")
            ).hexdigest()
            item["audit_text_hash_scope"] = "audit_response_excerpt"
        page.append(item)
    progress_notes = _related_progress_notes(index, query, limit=min(limit, 2), full_text=full_text)
    progress_events = index.get("progress_events", []) if isinstance(index, dict) else []
    progress_event_count = (
        index.get("progress_event_count", len(progress_events))
        if isinstance(index, dict) else 0
    )
    return {"schema": "pecs.conversation_history_lookup.v1", "evidence_class": "historical_conversation",
            "coverage_scope": "user_assistant_text_only",
            "runtime_authority": "unconfirmed", "code_locality_validation": "separate",
            "source_state": "ingested" if threads else "no_conversations_ingested",
            "indexed_thread_count": len(threads), "indexed_message_count": index.get("message_count", 0),
            "requested_thread_coverage": coverage, "matched_message_count": len(records),
            "query_terms": sorted(terms),
            "match_rule": "explicit_thread_ids" if requested else
                          "all_events" if not terms else
                          "all_terms" if len(terms) == 1 else "at_least_two_distinct_terms",
            "offset": offset, "limit": limit,
            "next_offset": offset + limit if offset + limit < len(records) else None,
            "events": page,
            "progress_notes": progress_notes,
            "progress_note_count": len(progress_notes),
            "progress_event_count": int(progress_event_count or 0),
            "progress_note_state": "available" if progress_event_count else "no_progress_events_indexed",
            "note": "Coverage describes available user/assistant text; attachments and tool outputs are excluded. No fix status or current code owner is inferred."}


def _related_progress_notes(
    index: Dict[str, Any], query: str, *, limit: int, full_text: bool = False
) -> List[Dict[str, Any]]:
    """Return query-related chat summaries separately from transcript episodes.

    Progress summaries have artifact event IDs, not native transcript message
    IDs. They remain unbound unless an exact candidate ID was explicitly stored,
    and their wording is never classified as user feedback or proof of success.
    """
    if not query or limit < 1:
        return []
    events = index.get("progress_events", []) if isinstance(index, dict) else []
    events = [event for event in events if isinstance(event, dict) and event.get("text")]
    if not events:
        return []
    try:
        from integrations.conversation_episodes import SemanticSimilarityEngine
        texts = [str(event.get("text") or "") for event in events]
        engine = SemanticSimilarityEngine()
        engine.fit([query, *texts])
    except Exception:
        return []
    ranked = []
    for event, text in zip(events, texts):
        similarity = engine.similarity(query, text)
        if similarity < 0.055:
            continue
        ranked.append((similarity, event))
    ranked.sort(key=lambda item: (
        -item[0],
        -float(item[1].get("timestamp") or 0.0),
        str(item[1].get("event_id") or ""),
    ))
    result = []
    for similarity, event in ranked[:limit]:
        text = str(event.get("text") or "")
        summary = text
        if not full_text and len(summary) > 320:
            prefix = summary[:319].rsplit(" ", 1)[0].rstrip(" ,;:")
            summary = (prefix or summary[:319].rstrip()) + "…"
        item = {
            "event_id": event.get("event_id"),
            "source": event.get("source"),
            "timestamp": event.get("timestamp"),
            "relevance": round(similarity, 4),
            "relevance_basis": "existing_conversation_semantic_similarity",
            "summary": text if full_text else summary,
            "summary_truncated": not full_text and len(text) > 320,
            "candidate_binding": event.get("candidate_binding", "unbound"),
            "candidate_ids": list(event.get("candidate_ids") or [])[:8],
            "outcome": "not_classified",
            "implementation_causality": "not_established",
            "independent_verification": "not_established",
            "source_pointer": event.get("source_pointer"),
        }
        result.append(item)
    return result

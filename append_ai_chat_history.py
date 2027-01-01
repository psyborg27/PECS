from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

from pecs_pro.interprocess_lock import LockTimeoutError, history_lock
from pecs_pro.secure_fs import ensure_private_dir, restrict_new_file


_PECS_OBJECT_MARKER = re.compile(
    r"^\s*<!--\s*PECS_OBJECT_IDS:\s*(.*?)\s*-->\s*$"
)


def _explicit_consumer_object_ids(message: str, role: str) -> List[str]:
    """Read only a final, standalone assistant marker; never infer from prose."""
    if role != "assistant" or not isinstance(message, str):
        return []
    lines = message.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return []

    # Do not interpret an identical marker shown inside a Markdown code fence.
    in_fence = False
    fence_pattern = re.compile(r"^\s*(```+|~~~+)")
    for line in lines[:-1]:
        match = fence_pattern.match(line)
        if match:
            fence = match.group(1)[0]
            if not in_fence:
                in_fence = fence
            elif fence == in_fence:
                in_fence = False
    if in_fence:
        return []

    match = _PECS_OBJECT_MARKER.fullmatch(lines[-1])
    if not match:
        return []
    raw_ids = [value.strip() for value in match.group(1).split(",")]
    if not raw_ids or len(raw_ids) > 8 or any(
        not value or any(character.isspace() for character in value)
        or "<" in value or ">" in value
        for value in raw_ids
    ):
        return []
    return sorted(set(raw_ids))


def _load_history(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []

    if not isinstance(data, list):
        return []

    return [item for item in data if isinstance(item, dict)]


def _workspace_id(workspace_root: Path) -> str:
    return hashlib.sha256(str(workspace_root.resolve()).encode("utf-8")).hexdigest()


def _write_json_atomically(path: Path, payload: Any) -> None:
    """Replace a history file only after its complete payload is durable."""
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f"{path.stem}_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=True, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _safe_json_object(raw: str) -> Dict[str, Any]:
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON payload must decode to an object")
    return parsed


_POINTER_TEXT_FIELDS = (
    "file", "line", "event_hash", "artifact", "thread_id", "turn_id",
    "message_id", "identity_source", "identity_basis", "role", "prompt_index",
)


def _source_pointer(value: Any) -> Dict[str, Any]:
    """Bound and whitelist an adapter-supplied source pointer.

    Sources without native message IDs (for example Continue dev data) supply
    file/line/hash provenance.  Only known scalar fields are retained, so an
    adapter cannot smuggle arbitrary structure into the history record, and the
    pointer never asserts a PECS candidate identity.
    """
    if not isinstance(value, dict):
        return {}
    pointer: Dict[str, Any] = {}
    for key in _POINTER_TEXT_FIELDS:
        if key not in value:
            continue
        raw = value[key]
        if raw is None or isinstance(raw, bool):
            continue
        if key == "line" or key == "prompt_index":
            if isinstance(raw, int):
                pointer[key] = raw
            continue
        text = str(raw).strip()
        if text:
            pointer[key] = text
    return pointer


def _event_id(payload: Dict[str, Any]) -> str:
    preferred = str(payload.get("event_id", "") or "").strip()
    if preferred:
        return preferred

    stable = {
        "workspace_id": payload.get("workspace_id", ""),
        "source": payload.get("source", ""),
        "event_type": payload.get("event_type", "chat_event"),
        "message": payload.get("message", ""),
        "correlation": payload.get("correlation", {}),
        "locality_access": payload.get("locality_access", {}),
        "reply_to_message_id": payload.get("reply_to_message_id", ""),
        "ts_bucket": int(float(payload.get("ts", time.time()))),
    }
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _normalize_payload(raw_payload: Dict[str, Any], workspace_root: Path) -> Dict[str, Any]:
    workspace_identity = _workspace_id(workspace_root)
    payload = dict(raw_payload)
    payload["workspace_root"] = str(workspace_root)
    payload["workspace_id"] = workspace_identity
    payload["continuity_namespace"] = workspace_identity
    payload["source"] = str(payload.get("source", "manual") or "manual")
    payload["event_type"] = str(payload.get("event_type", "chat_event") or "chat_event")
    payload["message"] = str(payload.get("message", "") or "")
    reply_to = payload.get("reply_to_message_id", "")
    if reply_to is not None and not isinstance(reply_to, str):
        raise ValueError("reply_to_message_id must be a string or null")
    payload["reply_to_message_id"] = str(reply_to or "").strip()

    ts = payload.get("ts", time.time())
    try:
        payload["ts"] = float(ts)
    except Exception:
        payload["ts"] = time.time()

    correlation = payload.get("correlation", {})
    if not isinstance(correlation, dict):
        correlation = {}

    # Normalize compact observational continuity fields only.
    for key in (
        "attempted_locality",
        "runtime_authority_candidate",
        "runtime_confirmation_signal",
        "runtime_effect_confirmed",
        "unresolved_persistence",
        "regression_confirmed",
        "accepted_fix",
        "rejected_fix",
        "duplicate_shadow_suspicion",
        "dead_execution_path_suspicion",
        "topology_mismatch_suspicion",
        "ownership_ambiguity",
        "locality_authority_confidence",
        "continuity_survivability_confidence",
        "rollback_after_no_effect",
        "wrapper_only_mutation",
        "runtime_activity_density",
        "historical_retention_signal",
        "validation_outcome",
    ):
        if key in payload and key not in correlation:
            correlation[key] = payload[key]

    for key in (
        "object_ids",
        "error_ids",
        "result_ids",
    ):
        if key in payload and key not in correlation:
            correlation[key] = payload[key]

    for key in (
        "runtime_confirmation_signal",
        "runtime_effect_confirmed",
        "unresolved_persistence",
        "regression_confirmed",
        "accepted_fix",
        "rejected_fix",
        "rollback_after_no_effect",
        "wrapper_only_mutation",
    ):
        if key in correlation:
            value = correlation[key]
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"correlation.{key} must be a boolean or null")

    for key in (
        "duplicate_shadow_suspicion",
        "dead_execution_path_suspicion",
        "topology_mismatch_suspicion",
        "ownership_ambiguity",
        "locality_authority_confidence",
        "continuity_survivability_confidence",
        "runtime_activity_density",
        "historical_retention_signal",
    ):
        if key in correlation:
            try:
                correlation[key] = float(correlation[key])
            except Exception:
                correlation.pop(key, None)

    for key in ("object_ids", "error_ids", "result_ids"):
        value = correlation.get(key, [])
        if isinstance(value, list):
            correlation[key] = sorted(
                {
                    str(item).strip()
                    for item in value
                    if str(item).strip()
                }
            )
        elif str(value).strip():
            correlation[key] = [str(value).strip()]
        elif key in correlation:
            correlation[key] = []

    if "validation_outcome" in correlation:
        outcome = str(correlation.get("validation_outcome", "") or "").strip().lower()
        allowed = {
            "accepted",
            "rejected",
            "regression",
            "unresolved",
            "observed",
            "unknown",
        }
        correlation["validation_outcome"] = outcome if outcome in allowed else "unknown"

    payload["correlation"] = correlation

    access = payload.get("locality_access")
    if payload["event_type"] == "locality_access" or access is not None:
        if payload["event_type"] != "locality_access" or not isinstance(access, dict):
            raise ValueError("locality_access must be an object on locality_access events")
        if access.get("schema") != "pecs.locality_access.v1":
            raise ValueError("Unsupported locality_access schema")
        signal = access.get("signal")
        if signal not in {
            "consumer_inspected_range", "consumer_opened_file",
            "ide_document_open", "ide_active_range",
        }:
            raise ValueError("Unsupported locality_access signal")
        raw_path = access.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("locality_access.path must be a nonblank workspace-relative path")
        relative = Path(raw_path.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("locality_access.path must stay within the workspace")
        normalized_path = relative.as_posix()
        if normalized_path in {"", "."}:
            raise ValueError("locality_access.path must name a file")
        resolved_path = (workspace_root / normalized_path).resolve()
        try:
            resolved_path.relative_to(workspace_root.resolve())
        except ValueError as exc:
            raise ValueError("locality_access.path resolves outside the workspace") from exc
        line_range = access.get("line_range")
        normalized_range = None
        if line_range is not None:
            if not isinstance(line_range, dict):
                raise ValueError("locality_access.line_range must be an object or null")
            start, end = line_range.get("start"), line_range.get("end")
            if (not isinstance(start, int) or isinstance(start, bool)
                    or not isinstance(end, int) or isinstance(end, bool)
                    or start < 1 or end < start):
                raise ValueError("locality_access.line_range must have valid start/end lines")
            normalized_range = {"start": start, "end": end}
        if signal in {"consumer_inspected_range", "ide_active_range"} and normalized_range is None:
            raise ValueError("range access signals require line_range")
        source_hash = access.get("source_sha256")
        if source_hash is not None:
            if (not isinstance(source_hash, str)
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", source_hash)):
                raise ValueError("locality_access.source_sha256 must be a SHA-256 hex digest")
            source_hash = source_hash.lower()
        observed_at = access.get("observed_at")
        if observed_at is not None:
            if not isinstance(observed_at, str):
                raise ValueError("locality_access.observed_at must be an ISO timestamp")
            try:
                parsed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("locality_access.observed_at must be an ISO timestamp") from exc
            if parsed.tzinfo is None:
                raise ValueError("locality_access.observed_at must include a timezone")
            observed_at = parsed.astimezone(timezone.utc).isoformat()
            payload["ts"] = parsed.timestamp()
        else:
            observed_at = datetime.fromtimestamp(
                payload["ts"], timezone.utc
            ).isoformat()
        try:
            file_stat = resolved_path.stat()
            if not resolved_path.is_file():
                raise ValueError("locality_access.path must name a file")
            file_mtime_ns = int(file_stat.st_mtime_ns)
            file_modified_at = datetime.fromtimestamp(
                file_stat.st_mtime, timezone.utc
            ).isoformat()
        except OSError:
            file_mtime_ns = None
            file_modified_at = None
        source_event_id = access.get("source_event_id")
        if source_event_id is not None and (
            not isinstance(source_event_id, str) or not source_event_id.strip()
            or len(source_event_id) > 256
        ):
            raise ValueError("locality_access.source_event_id must be a nonblank string")
        if isinstance(source_event_id, str):
            source_event_id = source_event_id.strip()
        producer = access.get("producer", "mcp_consumer")
        if producer not in {"mcp_consumer", "vscode_extension"}:
            raise ValueError("Unsupported locality_access producer")
        payload["locality_access"] = {
            "schema": "pecs.locality_access.v1",
            "signal": signal,
            "path": normalized_path,
            "line_range": normalized_range,
            "source_sha256": source_hash,
            "observed_at": observed_at,
            "file_mtime_ns": file_mtime_ns,
            "file_modified_at": file_modified_at,
            "source_event_id": source_event_id,
            "producer": producer,
            "attribution": (
                "ide_adapter_reported"
                if producer == "vscode_extension" else "caller_reported"
            ),
        }

    if payload["event_type"] == "locality_access":
        access_event_id = payload.get("locality_access", {}).get("source_event_id")
        if isinstance(access_event_id, str) and access_event_id:
            stable = "\0".join((
                workspace_identity, payload["source"], access_event_id,
            ))
            payload["event_id"] = "access-" + hashlib.sha256(
                stable.encode("utf-8")
            ).hexdigest()
        else:
            payload["event_id"] = _event_id(payload)
    else:
        payload["event_id"] = _event_id(payload)
    return payload


def append_history_event(workspace_root: Path, raw_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Append one source-attributed event through the shared history writer."""
    workspace_root = Path(workspace_root).resolve()
    payload = _normalize_payload(raw_payload, workspace_root)
    pecs_dir = workspace_root / ".pecs"
    chat_file = pecs_dir / "ai_chat_history.json"
    with history_lock(workspace_root):
        ensure_private_dir(pecs_dir)
        history = _load_history(chat_file)
        known_events = {
            str(entry.get("event_id", "")): entry
            for entry in history
            if isinstance(entry, dict) and entry.get("event_id")
        }
        prior = known_events.get(payload["event_id"])
        if prior is not None:
            if payload["event_type"] == "locality_access":
                fields = ("schema", "signal", "path", "line_range", "source_sha256", "source_event_id", "producer")
                prior_access = prior.get("locality_access", {})
                current_access = payload.get("locality_access", {})
                if (prior.get("source") != payload.get("source")
                        or any(prior_access.get(key) != current_access.get(key) for key in fields)):
                    raise ValueError("Conflicting locality access event ID")
            return {"appended": False, "duplicate": True, "event_id": payload["event_id"]}
        history.append(payload)
        _write_json_atomically(chat_file, history)
    return {"appended": True, "duplicate": False, "event_id": payload["event_id"]}


def _build_payload(args: argparse.Namespace, workspace_root: Path) -> Dict[str, Any]:
    if args.payload_json:
        payload = _safe_json_object(args.payload_json)
        return _normalize_payload(payload, workspace_root)

    correlation = _safe_json_object(args.correlation_json)

    payload: Dict[str, Any] = {
        "source": args.source,
        "event_type": args.event_type,
        "message": args.message,
        "ts": time.time(),
        "correlation": correlation,
    }
    return _normalize_payload(payload, workspace_root)


def import_conversation_bundle(workspace_root: Path, bundle_path: Path) -> Dict[str, Any]:
    """Import an explicit, source-attributed transcript export without inferring outcomes."""
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    if not isinstance(bundle, dict) or bundle.get("schema") != "pecs.conversation_export.v1":
        raise ValueError("Expected pecs.conversation_export.v1 bundle")
    threads = bundle.get("threads")
    evidence_events = bundle.get("evidence_events", [])
    if not isinstance(threads, list):
        raise ValueError("Bundle threads must be a list")
    if (not threads and not evidence_events) or not isinstance(evidence_events, list):
        raise ValueError("Bundle must contain sourced threads or typed evidence events")

    pending: List[Dict[str, Any]] = []
    pending_evidence: List[Dict[str, Any]] = []
    seen_ids = set()
    for thread in threads:
        if not isinstance(thread, dict):
            raise ValueError("Each thread must be an object")
        source = thread.get("source")
        thread_id = thread.get("thread_id")
        title = thread.get("title")
        events = thread.get("events")
        complete = thread.get("complete")
        turn_count = thread.get("turn_count")
        if not all(isinstance(value, str) and value.strip() for value in (source, thread_id, title)):
            raise ValueError("Thread source, ID, and title must be nonempty strings")
        if not isinstance(complete, bool) or not isinstance(turn_count, int) or isinstance(turn_count, bool) or turn_count < 1:
            raise ValueError("Thread completeness and turn count must be explicit")
        if not isinstance(events, list) or not events:
            raise ValueError("Each thread needs nonempty events")
        turns = set()
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Conversation event must be an object")
            turn_id, message_id = event.get("turn_id"), event.get("message_id")
            role, message, ts = event.get("role"), event.get("text"), event.get("ts")
            if not all(isinstance(value, str) and value.strip() for value in (turn_id, message_id)):
                raise ValueError("Conversation turn and message IDs are required")
            if role not in {"user", "assistant"} or not isinstance(message, str):
                raise ValueError("Conversation role or text is invalid")
            text_truncated = event.get("text_truncated")
            if text_truncated is not None and not isinstance(text_truncated, bool):
                raise ValueError("Conversation text_truncated must be a boolean or null")
            text_hash_scope = event.get("text_hash_scope")
            source_text_sha256 = event.get("source_text_sha256")
            retrieved_text_sha256 = event.get("retrieved_text_sha256")
            message_sha256 = hashlib.sha256(message.encode("utf-8")).hexdigest()
            if text_truncated is True:
                if text_hash_scope != "retrieved_text":
                    raise ValueError("Truncated conversation text must use retrieved_text hash scope")
                if source_text_sha256 is not None:
                    raise ValueError("Truncated conversation text cannot claim a source-full hash")
                if retrieved_text_sha256 is not None and retrieved_text_sha256 != message_sha256:
                    raise ValueError("Retrieved-text hash does not match stored conversation text")
            else:
                if text_hash_scope not in (None, "source_text", "retrieved_text"):
                    raise ValueError("Unsupported conversation text hash scope")
                if source_text_sha256 is not None:
                    if (not isinstance(source_text_sha256, str)
                            or not re.fullmatch(r"[0-9a-fA-F]{64}", source_text_sha256)
                            or source_text_sha256.lower() != message_sha256):
                        raise ValueError("Source-text hash does not match complete conversation text")
                if text_hash_scope == "source_text" and source_text_sha256 is None:
                    raise ValueError("source_text hash scope requires a verified source-text hash")
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
                raise ValueError("Conversation timestamp must be finite")
            turns.add(turn_id)
            event_id = hashlib.sha256(f"{source}\0{thread_id}\0{message_id}".encode("utf-8")).hexdigest()
            if event_id in seen_ids:
                raise ValueError("Duplicate conversation message ID in bundle")
            seen_ids.add(event_id)
            correlation = event.get("correlation", {})
            correlation = dict(correlation) if isinstance(correlation, dict) else {}
            marker_ids = _explicit_consumer_object_ids(message, role)
            if marker_ids:
                existing_ids = correlation.get("object_ids", [])
                if not isinstance(existing_ids, list):
                    existing_ids = [existing_ids] if str(existing_ids).strip() else []
                correlation["object_ids"] = sorted({
                    str(value).strip()
                    for value in [*existing_ids, *marker_ids]
                    if str(value).strip()
                })
            pending.append(_normalize_payload({
                "event_id": event_id, "source": source, "event_type": "conversation_turn",
                "thread_id": thread_id, "turn_id": turn_id, "message_id": message_id,
                "reply_to_message_id": str(event.get("reply_to_message_id", "") or ""),
                "title": title, "role": role, "message": message, "ts": ts,
                "source_complete": complete and text_truncated is not True,
                "source_turn_count": turn_count,
                **({"text_truncated": text_truncated} if text_truncated is not None else {}),
                **({"text_hash_scope": "retrieved_text"} if text_truncated is True else {}),
                **({"source_text_sha256": source_text_sha256.lower()}
                   if source_text_sha256 is not None and not text_truncated else {}),
                "correlation": correlation,
                # Adapter/reader provenance for sources without native message
                # IDs.  Retained verbatim so a consumer can point back to the
                # original record; it asserts no candidate identity.
                "adapter_source_pointer": _source_pointer(event.get("adapter_source_pointer")),
            }, workspace_root))
        if len(turns) != turn_count:
            raise ValueError(f"Declared turn count differs from supplied turns: {thread_id}")

    raw_evidence_events = evidence_events
    if raw_evidence_events is None:
        raw_evidence_events = []
    if not isinstance(raw_evidence_events, list):
        raise ValueError("evidence_events must be a list when supplied")
    for event in raw_evidence_events:
        if not isinstance(event, dict):
            raise ValueError("Typed evidence event must be an object")
        event_type = event.get("event_type")
        if event_type not in {"conversation_feedback", "edit_outcome"}:
            raise ValueError("Unsupported typed conversation evidence event")
        event_id = event.get("event_id")
        source = event.get("source")
        thread_id = event.get("thread_id")
        if not all(isinstance(value, str) and value.strip()
                   for value in (event_id, source, thread_id)):
            raise ValueError("Typed evidence needs stable event, source, and thread IDs")
        if event_id in seen_ids:
            raise ValueError("Duplicate typed evidence event ID in bundle")
        seen_ids.add(event_id)
        pairing = event.get("exact_pairing", {})
        if not isinstance(pairing, dict) or pairing.get("state") not in {
            "exact_content_match", "ambiguous_multiple_exact_matches", "unpaired"
        }:
            raise ValueError("Typed evidence exact_pairing state is invalid")
        if pairing.get("state") == "exact_content_match" and not str(
            pairing.get("turn_id") or ""
        ).strip():
            raise ValueError("Exact typed evidence pairing needs a turn ID")
        pointer = event.get("adapter_source_pointer")
        pointer = _source_pointer(pointer)
        if (not pointer.get("file") or not isinstance(pointer.get("line"), int)
                or not re.fullmatch(r"[0-9a-f]{64}", str(pointer.get("event_hash") or ""))):
            raise ValueError("Typed evidence needs an exact adapter source pointer")
        raw_ts = event.get("ts")
        source_ts = (
            float(raw_ts) if isinstance(raw_ts, (int, float))
            and not isinstance(raw_ts, bool) and math.isfinite(raw_ts) else None
        )
        pending_evidence.append(_normalize_payload({
            "event_id": event_id,
            "source": source,
            "event_type": event_type,
            "message": "",
            "thread_id": thread_id,
            "turn_id": str(event.get("turn_id") or ""),
            "ts": source_ts if source_ts is not None else 0.0,
            "source_timestamp": source_ts,
            "timestamp_state": "source_timestamp" if source_ts is not None else "missing",
            "evidence_class": str(event.get("evidence_class") or event_type),
            "source_reported_label": str(event.get("source_reported_label") or "unknown"),
            "reported_path": str(event.get("filepath") or "") or None,
            "content_hash": str(event.get("content_hash") or ""),
            "exact_pairing": pairing,
            "adapter_source_pointer": pointer,
            "candidate_binding": "unbound",
            "causality": "not_established",
            "establishes_functional_success": False,
            "independent_verification": "not_established",
        }, workspace_root))
    pecs_dir = workspace_root / ".pecs"
    ensure_private_dir(pecs_dir)
    chat_file = pecs_dir / "ai_chat_history.json"
    with history_lock(workspace_root):
        return _import_conversation_bundle_locked(
            workspace_root, pecs_dir, chat_file, threads, pending, pending_evidence
        )


def _import_conversation_bundle_locked(
    workspace_root: Path,
    pecs_dir: Path,
    chat_file: Path,
    threads: List[Any],
    pending: List[Dict[str, Any]],
    pending_evidence: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if chat_file.exists():
        history = json.loads(chat_file.read_text(encoding="utf-8"))
        if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
            raise ValueError("Existing chat history is not a list of objects")
    else:
        history = []
    known = {str(item.get("event_id")): item for item in history if item.get("event_id")}
    replacements = []
    incoming_threads = {(item["source"], item["thread_id"]) for item in pending}
    incoming_ids = {item["event_id"] for item in pending}
    for item in history:
        if (item.get("source"), item.get("thread_id")) in incoming_threads and item.get("event_type") == "conversation_turn":
            if item.get("event_id") not in incoming_ids:
                raise ValueError("Imported thread update omits an existing message")
    for item in pending:
        prior = known.get(item["event_id"])
        if prior is not None:
            if prior.get("event_type") != "conversation_turn" or prior.get("source") != item["source"] or prior.get("thread_id") != item["thread_id"] or prior.get("role") != item["role"] or prior.get("turn_id") != item["turn_id"]:
                raise ValueError(f"Conflicting imported event: {item['event_id']}")
            if not item["message"].startswith(str(prior.get("message", ""))):
                raise ValueError(f"Updated text conflicts with previous export: {item['event_id']}")
            if prior.get("source_complete") is True and item.get("source_complete") is not True:
                raise ValueError("A complete source export cannot be downgraded")
            if int(prior.get("source_turn_count", 0) or 0) > item["source_turn_count"]:
                raise ValueError("Updated export cannot have fewer turns")
        replacements.append(item)
    evidence_replacements = []
    for item in pending_evidence:
        prior = known.get(item["event_id"])
        if prior is not None and prior != item:
            raise ValueError(f"Conflicting imported evidence event: {item['event_id']}")
        evidence_replacements.append(item)
    if (all(item["event_id"] in known and known[item["event_id"]] == item for item in pending)
            and all(item["event_id"] in known and known[item["event_id"]] == item
                    for item in pending_evidence)):
        return {"imported": 0, "evidence_events_imported": 0,
                "updated": 0, "threads": len(threads),
                "history_path": str(chat_file)}
    merged = [item for item in history if not (item.get("event_type") == "conversation_turn" and
              (item.get("source"), item.get("thread_id")) in incoming_threads)] + replacements
    merged_ids = {str(item.get("event_id") or "") for item in merged}
    merged.extend(item for item in evidence_replacements if item["event_id"] not in merged_ids)
    if chat_file.exists():
        backup_dir = pecs_dir / "backups"
        ensure_private_dir(backup_dir)
        backup = backup_dir / f"chat_history_before_import_{time.time_ns()}.json"
        shutil.copy2(chat_file, backup)
        restrict_new_file(backup)
    _write_json_atomically(chat_file, merged)
    return {"imported": len([item for item in pending if item["event_id"] not in known]),
            "evidence_events_imported": len([
                item for item in pending_evidence if item["event_id"] not in known
            ]),
            "updated": len([item for item in pending if item["event_id"] in known and item != known[item["event_id"]]]),
            "threads": len(threads), "history_path": str(chat_file)}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Append one chat event to .pecs/ai_chat_history.json"
    )
    parser.add_argument("workspace_root", help="Workspace root path")
    parser.add_argument(
        "--source",
        default="manual",
        help="Chat source name (e.g. copilot, continue)",
    )
    parser.add_argument(
        "--message",
        default="",
        help="Simple message text for manual append mode",
    )
    parser.add_argument(
        "--event-type",
        default="chat_event",
        help="Engineering continuity event type (e.g. attempted_fix, accepted_fix)",
    )
    parser.add_argument(
        "--correlation-json",
        default="",
        help=(
            "JSON object with continuity correlation fields "
            "(object_ids/error_ids/result_ids, fix outcomes, and runtime authority signals)."
        ),
    )
    parser.add_argument(
        "--payload-json",
        default="",
        help="Full JSON payload object string to append",
    )
    parser.add_argument("--import-json", default="", help="Import an explicit conversation export bundle")
    args = parser.parse_args()

    workspace_root = Path(args.workspace_root).resolve()
    if args.import_json:
        try:
            print(json.dumps(import_conversation_bundle(workspace_root, Path(args.import_json))))
        except LockTimeoutError as exc:
            print(json.dumps({"imported": 0, "reason": str(exc)}), file=sys.stderr)
            raise SystemExit(1)
        return
    try:
        result = append_history_event(
            workspace_root, _build_payload(args, workspace_root)
        )
    except LockTimeoutError as exc:
        print(json.dumps({"appended": False, "reason": str(exc)}), file=sys.stderr)
        raise SystemExit(1)
    if result["duplicate"]:
        print(f"Skipped duplicate chat history event: {result['event_id']}")
        return
    print(f"Appended chat history to {workspace_root / '.pecs' / 'ai_chat_history.json'}")


if __name__ == "__main__":
    main()

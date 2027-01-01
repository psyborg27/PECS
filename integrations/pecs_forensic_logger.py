"""Diagnostic, append-only records for PECS consultation reconstruction.

Records are internal forensic diagnostics, not the consumer-visible evidence
projection.  Rotation and append are serialized with an advisory OS lock so
concurrent writers (multiple MCP processes) cannot interleave a record or race
a rotation.  A failed write is reported, never silently treated as persisted.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from pecs_pro.persistence_guard import persistence_disabled
from pecs_pro.secure_fs import ensure_private_dir, private_open

LOG = logging.getLogger(__name__)

FORENSIC_LOG_NAME = "forensic_query_consultations.jsonl"
FORENSIC_LOG_MAX_BYTES = 8 * 1024 * 1024
FORENSIC_LOG_BACKUPS = 3


def _rotate(path: Path) -> None:
    if not path.exists() or path.stat().st_size <= FORENSIC_LOG_MAX_BYTES:
        return
    for index in range(FORENSIC_LOG_BACKUPS - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        target = path.with_name(f"{path.name}.{index + 1}")
        if source.exists():
            source.replace(target)
    path.replace(path.with_name(f"{path.name}.1"))


class _ForensicLock:
    """Advisory inter-process lock guarding rotate+append for one log file."""

    def __init__(self, path: Path) -> None:
        self._lock_path = path.with_name(f"{path.name}.lock")
        self._handle = None

    def __enter__(self) -> "_ForensicLock":
        try:
            ensure_private_dir(self._lock_path.parent)
            self._handle = private_open(self._lock_path, "a+")
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
        except Exception as exc:  # best-effort: never fail a consultation
            LOG.warning("PECS forensic log lock unavailable (%s); writing unlocked", exc)
            if self._handle is not None:
                try:
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None


def append_consultation_record(workspace_root: Path, record: Dict[str, Any]) -> Dict[str, Any]:
    """Append one diagnostic consultation record without changing PECS state.

    Returns a status describing whether the record was persisted and its byte
    size, so a logging failure is never mistaken for successful persistence.
    """
    log_path = workspace_root.resolve() / ".pecs" / "logs" / FORENSIC_LOG_NAME
    request_id = str(record.get("request_id") or uuid.uuid4())
    if persistence_disabled():
        return {
            "request_id": request_id,
            "persisted": False,
            "record_bytes": None,
            "suppressed": True,
            "reason": "strict_no_write",
        }
    payload = {
        "schema": "pecs.forensic_consultation.v1",
        "diagnostic_only": True,
        "timestamp": datetime.utcnow().isoformat() + "Z",
        **record,
        "request_id": request_id,
    }
    line = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    record_bytes = len(line.encode("utf-8"))
    status = {"request_id": request_id, "persisted": False, "record_bytes": record_bytes}
    if record_bytes > FORENSIC_LOG_MAX_BYTES:
        LOG.warning(
            "PECS forensic record (%s bytes) exceeds the %s-byte limit and was "
            "rejected rather than persisted",
            record_bytes,
            FORENSIC_LOG_MAX_BYTES,
        )
        status.update(rejected=True, reason="record_exceeds_max_bytes")
        return status
    try:
        ensure_private_dir(log_path.parent)
        with _ForensicLock(log_path):
            _rotate(log_path)
            with private_open(log_path, "a") as handle:
                handle.write(line + "\n")
        status["persisted"] = True
    except OSError as exc:
        LOG.warning(
            "PECS forensic record not persisted (%s bytes): %s", record_bytes, exc
        )
        return status
    return status

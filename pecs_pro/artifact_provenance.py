"""Atomic provenance binding for PECS topology producer artifacts.

The currentness marker is a commit record: it is published only after both
authoritative topology artifacts are readable and hashed.  A marker therefore
never certifies a partially published pair.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

from pecs_pro.secure_fs import (
    ManagedArtifactReadError,
    ensure_private_dir,
    managed_artifact_max_bytes,
    read_workspace_artifact,
)


CORE_ARTIFACTS = ("locality_index.json", "topology_compact.json")


def producer_identity(repo_root: Path) -> Dict[str, str]:
    """Return the identity of the producer implementation in *repo_root*."""
    repo_root = repo_root.resolve()
    source_files = (
        "run_pecs_pro.py",
        "runtime/daemon/workspace_continuity_daemon.py",
        # This is imported by the daemon and produces the revision-aware edit
        # journal.  Its implementation must participate in the producer
        # fingerprint so installed daemons cannot appear current after only the
        # daemon entrypoint was refreshed.
        "integrations/edit_journal.py",
        "topology/indexing/locality_index.py",
        "pecs_pro/artifact_provenance.py",
        "pecs_pro/daemon_authority.py",
    )
    digest = hashlib.sha256()
    for relative_path in source_files:
        path = repo_root / relative_path
        if not path.is_file():
            raise RuntimeError(
                f"Cannot establish producer identity; missing {relative_path}"
            )
        digest.update(relative_path.encode("utf-8"))
        digest.update(path.read_bytes())
    return {
        "install_root": str(repo_root),
        "version": _read_repo_version(repo_root) or "unknown",
        "fingerprint": digest.hexdigest(),
    }


def publish_currentness(
    workspace_root: Path,
    repo_root: Path,
    authority: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Atomically publish a marker binding the current core artifact pair."""
    artifact_dir = workspace_root.resolve() / ".pecs"
    artifacts = _artifact_records(artifact_dir)
    marker = {
        "schema": "pecs.producer_currentness.v2",
        "produced_at_ns": time.time_ns(),
        "producer": producer_identity(repo_root),
        "artifacts": artifacts,
    }
    if authority is not None:
        marker["authority"] = {
            key: authority.get(key)
            for key in ("lease_id", "generation", "kind", "workspace_root", "pid", "process_start_identity")
        }
    write_json_atomically(artifact_dir / "producer_currentness.json", marker)
    return marker


def currentness_status(
    workspace_root: Path,
    repo_root: Path,
    expected_authority: Optional[Dict[str, Any]] = None,
    require_authority: bool = False,
) -> Dict[str, Any]:
    """Validate whether the marker binds the live authoritative pair.

    With ``require_authority=True`` the marker must carry a maintenance
    authority block whose ``generation`` and ``lease_id`` match
    ``expected_authority`` for the canonical workspace.  That binds *which
    transaction* published the pair to *what was published* (the artifact
    hashes).  The default (``require_authority=False``) preserves legacy and
    bootstrap markers that were published without an authority.
    """
    workspace = workspace_root.resolve()
    artifact_dir = workspace / ".pecs"
    marker_path = artifact_dir / "producer_currentness.json"
    try:
        marker_raw, _marker_metadata = read_workspace_artifact(
            workspace, ".pecs/producer_currentness.json",
            max_bytes=managed_artifact_max_bytes(".pecs/producer_currentness.json"),
        )
        marker = json.loads(marker_raw)
    except (ManagedArtifactReadError, UnicodeDecodeError, ValueError):
        return {"current": False, "reason": "marker unavailable or invalid"}
    if not isinstance(marker, dict):
        return {"current": False, "reason": "marker is not an object"}
    authority = marker.get("authority")
    if require_authority:
        if not isinstance(authority, dict):
            return {"current": False, "reason": "marker has no maintenance authority"}
        if not isinstance(expected_authority, dict):
            return {
                "current": False,
                "reason": "generation-bound verification requires an expected authority",
            }
        for key in ("generation", "lease_id"):
            if authority.get(key) is None or authority.get(key) != expected_authority.get(key):
                return {"current": False, "reason": f"authority {key} mismatch"}
        if authority.get("workspace_root") != str(workspace):
            return {"current": False, "reason": "authority workspace mismatch"}
    elif isinstance(authority, dict) and authority.get("workspace_root") not in (None, str(workspace)):
        return {"current": False, "reason": "authority workspace mismatch"}
    try:
        producer = producer_identity(repo_root)
        if marker.get("producer", {}).get("fingerprint") != producer["fingerprint"]:
            return {"current": False, "reason": "producer fingerprint mismatch"}
        if marker.get("producer", {}).get("install_root") != producer["install_root"]:
            return {"current": False, "reason": "producer install root mismatch"}
        live_artifacts = _artifact_records(artifact_dir)
    except RuntimeError as exc:
        return {"current": False, "reason": str(exc)}
    if marker.get("artifacts") != live_artifacts:
        return {"current": False, "reason": "artifact identity mismatch"}
    return {"current": True, "reason": "marker binds live producer artifacts"}


def _artifact_records(artifact_dir: Path) -> Dict[str, Dict[str, Any]]:
    records: Dict[str, Dict[str, Any]] = {}
    workspace_root = artifact_dir.parent
    for filename in CORE_ARTIFACTS:
        relative = f".pecs/{filename}"
        try:
            raw, metadata = read_workspace_artifact(
                workspace_root, relative,
                max_bytes=managed_artifact_max_bytes(relative),
            )
            payload = json.loads(raw)
        except (ManagedArtifactReadError, UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError(
                f"Current producer artifact unavailable or invalid: {filename}"
            ) from exc
        if not isinstance(payload, dict) or not payload:
            raise RuntimeError(f"Current producer wrote empty {filename}")
        records[filename] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mtime_ns": metadata.st_mtime_ns,
        }
    return records


def write_json_atomically(path: Path, payload: Any) -> None:
    """Replace a JSON artifact only after its complete payload is durable."""
    ensure_private_dir(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _fsync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _read_repo_version(repo_root: Path) -> Optional[str]:
    try:
        payload = json.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = None
    if isinstance(payload, dict):
        version = payload.get("project", {}).get("version")
        if isinstance(version, str):
            return version
    try:
        for line in (repo_root / "pyproject.toml").read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("version"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None

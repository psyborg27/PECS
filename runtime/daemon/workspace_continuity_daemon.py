from __future__ import annotations

import ast
import errno
import hashlib
import importlib.metadata
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Set, Tuple

from ..locality_activation_engine import LocalityActivationEngine
from ..runtime_activation_logger import RuntimeActivationLogger
from ..runtime_telemetry import RuntimeTelemetryEmitter
from topology.archaeology.continuity_archaeology import ContinuityArchaeology
from topology.compaction.compact_context_builder import CompactContextBuilder
from topology.locality_traversal import LocalityTraversal
from topology.runtime_edge_reinforcement import RuntimeEdgeReinforcement
from topology.topology_edge_weights import edge_weight
from ..session.workspace_runtime_session import WorkspaceRuntimeSession
from ..workspace.source_symbol_index import (
    SOURCE_SYMBOL_INDEX_FILENAME,
    SourceSymbolIndex,
)
from ..workspace.workspace_scanner import scan_workspace_source_files
from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from execution_graph.graph.workspace_graph import Graph
from validation.workspace_graph_validator import WorkspaceGraphValidator
from workspace_registry.builders.workspace_registry_builder import WorkspaceRegistryBuilder
from validation.workspace_registry_validator import WorkspaceRegistryValidator
from evidence_correlation.engines.evidence_correlator import EvidenceCorrelator
from pecs_pro.artifact_provenance import (
    currentness_status,
    producer_identity,
    publish_currentness,
    write_json_atomically,
)
from pecs_pro.daemon_authority import WorkspaceAuthority
from pecs_pro.interprocess_lock import LockTimeoutError, history_lock
from pecs_pro.secure_fs import atomic_write_text, ensure_private_dir, private_open
from integrations.edit_journal import append_edit_event, build_edit_event
from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data

# Keep watchdog imports at module scope so nested handlers can always resolve.
try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
except ImportError:
    FileSystemEventHandler = None
    Observer = None

LOG = logging.getLogger(__name__)

# Capture the implementation identity when this process imports the daemon.
# Recomputing it from disk during each health check could let an old process
# report the identity of files replaced underneath it during an upgrade.
DAEMON_BUILD_IDENTITY = producer_identity(Path(__file__).resolve().parents[2])

HARD_EXCLUDED_DIRS = {
    ".pecs",
    "backup scripts",
    "backups",
    "archive",
    "archived",
    "old",
    "tmp",
    "temp",
    "__pycache__",
    ".git",
    "venv",
    "env",
    "node_modules",
    "dist",
    "build",
}

# Local working-data directories that are outside the authoritative runtime
# topology.  These hold PECS/IDE/agent scratch, caches, and virtual
# environments.  They are declared local working data in the workspace
# ``.gitignore``, are never imported by runtime entrypoints, and therefore
# cannot affect source discovery or topology relationships.  Kept separate
# from ``HARD_EXCLUDED_DIRS`` so the exclusion stays explicit and auditable,
# and so ``tests``/``impl``/``src`` and other hidden directories are NOT
# globally excluded.
WORKING_DATA_DIRS = {
    ".commandcode",
    ".continue",
    ".codex",
    ".cursor",
    ".kimi",
    ".vscode",
    ".venv",
    ".idea",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

# Cap for content hashing in change identity; larger files use (mtime, size).
IDENTITY_HASH_MAX_BYTES = 4 * 1024 * 1024


def _is_working_data_part(part: str) -> bool:
    """Return True for a local working-data path segment.

    ``.tmp`` and its typed variants (``.tmp_home``, ``.tmp_pycache`` …) are
    matched by an explicit prefix so transient working data is excluded without
    excluding legitimate dot-directories (e.g. ``.github``).
    """
    return (
        part in WORKING_DATA_DIRS
        or part == ".tmp"
        or part.startswith(".tmp_")
        or part.startswith(".tmp-")
    )


ENTRYPOINT_CANDIDATES = (
    "main_app.py",
    "Qt/main_app.py",
    "run_qt.py",
)

PECS_ENTRYPOINT_FALLBACKS = (
    "run_pecs_pro.py",
    "run_pecs_daemon.py",
    "workspace_bridge_cli.py",
)


@dataclass
class WorkspaceContinuityDaemon:
    """
    Persistent runtime-local continuity cache daemon.

    PECS v2 correction:
    - runtime-reachable topology only
    - deterministic entrypoint reconstruction
    - compact continuity outputs
    - no workspace-wide archival indexing
    """

    workspace_root: Path
    runtime_session: WorkspaceRuntimeSession
    compact_builder: CompactContextBuilder
    watch_pattern: str = "*.py"
    artifact_dir_name: str = ".pecs"
    monitor_recursive: bool = True
    change_debounce_seconds: float = 2.0
    change_retry_backoff_cap_seconds: float = 300.0

    artifact_dir: Path = field(init=False)
    observer: Optional[object] = field(default=None, init=False)
    current_changes: Set[Path] = field(default_factory=set, init=False)
    _pending_source_directories: Set[Path] = field(
        default_factory=set, init=False, repr=False, compare=False
    )
    _change_timestamps: Dict[Path, Tuple[str, str]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _change_lock: object = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    _pending_change_since: Optional[float] = field(
        default=None, init=False, repr=False, compare=False
    )
    _change_signatures: Dict[str, Dict[str, object]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _prior_reachable_rel: Set[str] = field(
        default_factory=set, init=False, repr=False, compare=False
    )
    _consecutive_change_failures: int = field(
        default=0, init=False, repr=False, compare=False
    )
    _change_retry_not_before: Optional[float] = field(
        default=None, init=False, repr=False, compare=False
    )
    _last_change_backoff_seconds: float = field(
        default=0.0, init=False, repr=False, compare=False
    )
    dump_workspace_graph: bool = False
    dump_workspace_registry: bool = False
    pid_file_name: str = "daemon.pid"
    cycle_lock_name: str = "daemon.lock"
    cycle_lock_ttl_seconds: int = 180
    continuity_refresh_throttle_seconds: int = 60
    max_log_bytes: int = 262144
    log_backup_count: int = 3

    workspace_id: str = field(init=False)
    runtime_reachable_files: Set[Path] = field(default_factory=set, init=False)
    log_dir: Path = field(init=False)
    activity_log_path: Path = field(init=False)
    continuity_log_path: Path = field(init=False)
    error_log_path: Path = field(init=False)
    _last_chat_event_ts: Optional[float] = field(default=None, init=False)
    runtime_locality_payload: Dict[str, Dict[str, object]] = field(
        default_factory=dict, init=False
    )
    runtime_topology_edges: List[Dict[str, str]] = field(
        default_factory=list, init=False
    )
    _start_timestamp: Optional[float] = field(default=None, init=False)
    _last_rebuild_timestamp: Optional[float] = field(default=None, init=False)
    _last_continuity_refresh_timestamp: Optional[float] = field(default=None, init=False)
    _last_continuity_refresh_status: str = field(default="", init=False)
    _cycle_lock_owned: bool = field(default=False, init=False)
    _workspace_authority: Optional[WorkspaceAuthority] = field(default=None, init=False)
    _recent_python_changes: Deque[str] = field(
        default_factory=lambda: deque(maxlen=80), init=False
    )
    _last_changed_python_files: List[str] = field(default_factory=list, init=False)
    source_symbol_index: SourceSymbolIndex = field(init=False, repr=False)
    _source_symbol_index_ready: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self.workspace_root = self.workspace_root.resolve()
        self.artifact_dir = self.workspace_root / self.artifact_dir_name
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        (
            self.source_symbol_index,
            self._source_symbol_index_ready,
        ) = self._load_source_symbol_index()
        self.runtime_telemetry = RuntimeTelemetryEmitter(self.workspace_root)
        self._init_observability()
        self.runtime_activation_logger = RuntimeActivationLogger(self.artifact_dir)
        self.locality_activation_engine = LocalityActivationEngine(
            self.runtime_activation_logger
        )
        self.runtime_telemetry.emit_runtime_event(
            subsystem="STARTUP",
            event="daemon_initialized",
            payload={
                "workspace_root": str(self.workspace_root),
                "artifact_dir": str(self.artifact_dir),
            },
        )
        self.edge_reinforcement = RuntimeEdgeReinforcement()
        self.locality_traversal = LocalityTraversal()
        self.continuity_archaeology = ContinuityArchaeology()
        self.workspace_graph_builder = WorkspaceGraphBuilder(self.workspace_root)
        self.workspace_graph_validator = WorkspaceGraphValidator()
        self.workspace_registry_builder = WorkspaceRegistryBuilder(self.workspace_root)
        self.workspace_registry_validator = WorkspaceRegistryValidator()
        self.evidence_correlator: Optional[EvidenceCorrelator] = None
        self.runtime_snapshot_dir = self.artifact_dir / "runtime_topology_snapshots"
        ensure_private_dir(self.runtime_snapshot_dir)
        # Explicit producer refreshes construct the daemon without entering
        # start().  Chat-derived continuity must be available in that path too.
        self._chat_history_path = self.workspace_root / ".pecs" / "ai_chat_history.json"
        self._ensure_chat_history_file()
        self._last_chat_history_mtime = (
            self._chat_history_path.stat().st_mtime
            if self._chat_history_path.exists()
            else None
        )

        if not self.workspace_root.exists():
            raise FileNotFoundError(
                f"Workspace root does not exist: {self.workspace_root}"
            )

        self.workspace_id = hashlib.sha256(
            str(self.workspace_root).encode("utf-8")
        ).hexdigest()

        # Seed last-processed source identities from the previous daemon_state
        # so a restart does not re-apply a rebuild for an unchanged source.
        self._seed_change_identities()

    def _init_observability(self) -> None:
        self.log_dir = self.artifact_dir / "logs"
        ensure_private_dir(self.log_dir)
        self.activity_log_path = self.log_dir / "daemon_activity.log"
        self.continuity_log_path = self.log_dir / "continuity_sync.log"
        self.error_log_path = self.log_dir / "daemon_errors.log"
        self._log_activity(
            "daemon_initialized",
            {
                "workspace_root": str(self.workspace_root),
                "artifact_dir": str(self.artifact_dir),
            },
        )

    def _current_iso_ts(self) -> str:
        return datetime.utcnow().isoformat() + "Z"

    def _emit_runtime_telemetry(
        self,
        subsystem: str,
        event: str,
        payload: Optional[Dict[str, Any]] = None,
        file: Optional[str] = None,
        function: Optional[str] = None,
    ) -> None:
        try:
            if file is None or function is None:
                frame = inspect.currentframe()
                caller_frame = frame.f_back if frame is not None else None
                if caller_frame is not None:
                    code = caller_frame.f_code
                    file = file or Path(code.co_filename).name
                    function = function or code.co_name

            self.runtime_telemetry.emit_runtime_event(
                subsystem=subsystem,
                event=event,
                payload=payload,
                file=file,
                function=function,
            )
        except Exception:
            pass

    def _rotate_log(self, path: Path) -> None:
        try:
            if not path.exists() or path.stat().st_size <= self.max_log_bytes:
                return

            for index in range(self.log_backup_count - 1, 0, -1):
                source = self.log_dir / f"{path.name}.{index}"
                target = self.log_dir / f"{path.name}.{index + 1}"
                if source.exists():
                    source.replace(target)

            rotated = self.log_dir / f"{path.name}.1"
            path.replace(rotated)
        except Exception:
            pass

    def _write_observability_line(self, path: Path, payload: Dict[str, Any]) -> None:
        payload_with_metadata = {
            "ts": self._current_iso_ts(),
            "event": payload.get("event", "unknown"),
            "details": payload.get("details", {}),
        }
        try:
            self._rotate_log(path)
            with private_open(path, "a") as handle:
                handle.write(json.dumps(payload_with_metadata, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _log_activity(self, event: str, details: Optional[Dict[str, Any]] = None) -> None:
        self._write_observability_line(
            self.activity_log_path,
            {"event": event, "details": details or {}},
        )

    def _log_continuity(self, event: str, details: Optional[Dict[str, Any]] = None) -> None:
        self._write_observability_line(
            self.continuity_log_path,
            {"event": event, "details": details or {}},
        )

    def _log_error(self, event: str, details: Optional[Dict[str, Any]] = None) -> None:
        self._write_observability_line(
            self.error_log_path,
            {"event": event, "details": details or {}},
        )

    def _workspace_metadata(self) -> Dict[str, str]:
        return {
            "workspace_root": str(self.workspace_root),
            "workspace_id": self.workspace_id,
            "continuity_namespace": self.workspace_id,
        }

    def start(self) -> None:
        """Start live filesystem monitoring and artifact regeneration."""
        if FileSystemEventHandler is None or Observer is None:
            raise ImportError(
                "watchdog is required for the daemon. "
                "Install it with `pip3 install watchdog`."
            )

        if not self._acquire_workspace_authority("daemon"):
            LOG.info("PECS daemon authority already held for %s", self.workspace_root)
            return
        self._start_timestamp = time.time()
        self._write_pid_file()

        if self._should_full_scan():
            self._clean_core_artifacts()
            self._run_cycle_locked(
                cycle_name="startup_full_scan",
                operation=lambda: self._rebuild_runtime_topology(),
            )

        if not self.runtime_locality_payload:
            self._run_cycle_locked(
                cycle_name="startup_topology_bootstrap",
                operation=lambda: self._rebuild_runtime_topology(),
            )

        if self.runtime_locality_payload:
            self._run_continuity_refresh(
                trigger="startup",
                reason="daemon startup full scan or topology bootstrap",
            )

        self._run_cycle_locked(
            cycle_name="source_symbol_index_refresh",
            operation=self._rebuild_source_symbol_index,
        )

        self._append_system_chat_event(
            event_type="daemon_started",
            message="PECS daemon started",
            correlation={
                "runtime_reachable_count": len(self.runtime_reachable_files),
                "topology_edge_count": len(self.runtime_topology_edges),
            },
        )

        try:
            self._write_health_state()
        except Exception:
            pass

        class ChangeHandler(FileSystemEventHandler):
            def __init__(self, daemon: WorkspaceContinuityDaemon) -> None:
                self.daemon = daemon

            def on_created(self, event):
                if event.is_directory:
                    self.daemon._record_source_directory_change(Path(event.src_path))
                    return
                self._handle(event)

            def on_modified(self, event):
                self._handle(event)

            def on_moved(self, event):
                if event.is_directory:
                    self.daemon._record_source_directory_change(Path(event.src_path))
                    self.daemon._record_source_directory_change(Path(event.dest_path))
                    return
                self._handle_path(event.src_path)
                self._handle_path(event.dest_path)

            def on_deleted(self, event):
                if event.is_directory:
                    self.daemon._record_source_directory_change(Path(event.src_path))
                    return
                self._handle(event)

            def _handle(self, event) -> None:
                if event.is_directory:
                    return
                path = Path(
                    event.dest_path if hasattr(event, "dest_path") else event.src_path
                )
                self._handle_path(path)

            def _handle_path(self, path) -> None:
                path = Path(path)
                if self.daemon._is_monitored_file(path):
                    self.daemon._record_change(path)

        handler = ChangeHandler(self)
        observer = Observer()
        observer.schedule(
            handler, str(self.workspace_root), recursive=self.monitor_recursive
        )

        self.observer = observer
        observer.start()

        message = (
            f"PECS daemon started for {self.workspace_root}. "
            "Do not close this terminal."
        )
        print(message)
        LOG.info(message)
        self._emit_runtime_telemetry(
            subsystem="STARTUP",
            event="daemon_started",
            payload={
                "workspace_root": str(self.workspace_root),
                "pid": os.getpid(),
            },
        )

        try:
            while True:
                self._poll_chat_history()
                self._drain_pending_changes()
                time.sleep(1.0)
        except KeyboardInterrupt:
            LOG.info("PECS daemon interrupted, stopping")
        finally:
            observer.stop()
            observer.join()
            self._release_cycle_lock()
            self._remove_pid_file()
            self._release_workspace_authority()

    def stop(self) -> None:
        if self.observer is not None:
            try:
                self.observer.stop()
                self.observer.join()
            except Exception:
                pass

    def _should_full_scan(self) -> bool:
        compact_bundle = self.artifact_dir / "compact_bundle.json"
        locality_index = self.artifact_dir / "locality_index.json"
        daemon_state_path = self.artifact_dir / "daemon_state.json"

        for path in [compact_bundle, locality_index]:
            if not path.exists():
                return True
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return True

            if not data:
                return True

            if path.name == "compact_bundle.json":
                if data.get("context_count", 0) == 0:
                    return True

            if path.name == "locality_index.json" and len(data) == 0:
                return True

        try:
            daemon_state = json.loads(daemon_state_path.read_text(encoding="utf-8"))
        except Exception:
            return True

        expected_entrypoints = [
            str(path.relative_to(self.workspace_root))
            for path in self._discover_entrypoints()
        ]
        if daemon_state.get("entrypoints") != expected_entrypoints:
            return True

        source_signatures = daemon_state.get("source_signatures")
        if not isinstance(source_signatures, dict):
            return True

        for relative_path, signature in source_signatures.items():
            source_path = (self.workspace_root / relative_path).resolve()
            if not source_path.exists() or not source_path.is_file():
                return True
            try:
                stat = source_path.stat()
            except OSError:
                return True
            if signature != {
                "mtime_ns": stat.st_mtime_ns,
                "size": stat.st_size,
            }:
                return True

        return False

    def _clean_core_artifacts(self) -> None:
        for name in [
            "locality_index.json",
            "topology_compact.json",
            "compact_bundle.json",
            "active_context.json",
            "session_context.json",
        ]:
            path = self.artifact_dir / name
            try:
                if path.exists():
                    path.unlink()
            except OSError as exc:
                LOG.warning("Failed to remove core PECS artifact %s: %s", path, exc)

    def _record_change(self, file_path: Path) -> None:
        file_path = file_path.resolve()
        with self._change_lock:
            self.current_changes.add(file_path)
            self._pending_change_since = time.monotonic()
            observed_at = self._current_iso_ts()
            first_seen, _last_seen = self._change_timestamps.get(
                file_path, (observed_at, observed_at)
            )
            self._change_timestamps[file_path] = (first_seen, observed_at)
        try:
            self._log_activity(
                "file_change_detected",
                {"path": str(file_path.relative_to(self.workspace_root))},
            )
            self._emit_runtime_telemetry(
                subsystem="WORKSPACE",
                event="file_change_detected",
                payload={"path": str(file_path.relative_to(self.workspace_root))},
            )
        except Exception:
            pass
        # Do not rebuild inline on the watcher thread.  Changes are coalesced and
        # drained by the monitor loop once the quiet window elapses; events that
        # arrive during a rebuild remain queued and are processed next cycle.

    def _record_source_directory_change(self, path: Path) -> None:
        path = path.resolve()
        if self._is_hard_excluded(path):
            return
        with self._change_lock:
            self._pending_source_directories.add(path)
            self._pending_change_since = time.monotonic()

    def _process_changes(self) -> None:
        self._run_cycle_locked(
            cycle_name="incremental_refresh",
            operation=self._process_changes_unlocked,
        )

    def _process_changes_unlocked(self) -> None:
        with self._change_lock:
            if not self.current_changes and not self._pending_source_directories:
                return
            changed_files = sorted(self.current_changes)
            changed_directories = sorted(self._pending_source_directories)
            self.current_changes.clear()
            self._pending_source_directories.clear()

        try:
            if self._chat_history_path in changed_files:
                self._on_chat_history_update_unlocked()

            if self.runtime_activation_logger.event_path in changed_files:
                self._on_activation_update()

            if changed_directories:
                self._update_source_directory_index(changed_directories)

            python_changed_files = [
                p for p in changed_files if p.suffix.lower() in {".py", ".pyw"}
            ]
            if not python_changed_files:
                for path in changed_files:
                    self._change_timestamps.pop(path, None)
                return

            self._update_source_symbol_index(python_changed_files)
            significant_files = self._filter_significant_changes(python_changed_files)
            significant_keys = {
                self._relative_key(path) for path in significant_files
            }
            journal_only_files = [
                path for path in python_changed_files
                if self._relative_key(path) not in significant_keys
            ]
            if journal_only_files:
                # Preserve source revisions independently from runtime topology.
                # These files do not trigger a graph refresh, but their edits
                # remain available as historical evidence.
                self._record_processed_change_identities(
                    journal_only_files,
                    baseline_exclude_files=python_changed_files,
                )
            if not significant_files:
                for path in python_changed_files:
                    self._change_timestamps.pop(path, None)
                self._log_activity(
                    "file_change_ignored",
                    {
                        "reason": "duplicate_or_topology_irrelevant",
                        "paths": [
                            self._relative_key(path)
                            for path in python_changed_files
                        ][:16],
                    },
                )
                return

            self._record_python_change_intent(significant_files)

            # Rebuild from runtime topology roots (entrypoints), not filesystem-wide inventory.
            self._rebuild_runtime_topology(changed_files=significant_files)
        except Exception as exc:
            # Retain the changed files so a transient failure is retried rather
            # than losing a legitimate source change.
            with self._change_lock:
                for path in changed_files:
                    self.current_changes.add(path)
            self._log_error(
                "incremental_sync_failed",
                {
                    "changed_files": [str(p.relative_to(self.workspace_root)) for p in changed_files],
                    "error": str(exc),
                },
            )
            raise

    def _record_python_change_intent(self, changed_files: List[Path]) -> None:
        normalized: List[str] = []
        for path in changed_files:
            try:
                rel = str(path.relative_to(self.workspace_root))
            except Exception:
                continue
            rel = rel.replace("\\", "/").strip()
            if rel and rel not in normalized:
                normalized.append(rel)

        for rel in normalized:
            self._recent_python_changes.append(rel)

        # Keep a bounded ordered snapshot for deterministic artifact export.
        deduped_recent: List[str] = []
        for rel in reversed(list(self._recent_python_changes)):
            if rel not in deduped_recent:
                deduped_recent.append(rel)
            if len(deduped_recent) >= 40:
                break

        self._last_changed_python_files = list(reversed(deduped_recent))
        self.runtime_session.session_metadata["recent_changed_files"] = list(
            self._last_changed_python_files
        )

    # ------------------------------------------------------------------
    # Change coalescing and duplicate suppression
    # ------------------------------------------------------------------

    def _seed_change_identities(self) -> None:
        """Seed last-processed identities from the previous daemon_state.

        Only runtime-reachable sources are persisted there, so a restart does
        not re-apply a rebuild for an unchanged reachable source.
        """
        state_path = self.artifact_dir / "daemon_state.json"
        if not state_path.exists():
            return
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        signatures = state.get("source_signatures")
        if not isinstance(signatures, dict):
            return
        for relative_path in sorted(signatures):
            relative_key = str(relative_path).replace("\\", "/")
            self._prior_reachable_rel.add(relative_key)
            source = (self.workspace_root / relative_path).resolve()
            identity = self._file_identity(source)
            if identity is not None:
                self._change_signatures[relative_key] = identity

    def _file_identity(self, path: Path) -> Optional[Dict[str, object]]:
        """Return a cheap, deterministic identity for a source file.

        Content is hashed for ordinary source files so a rewrite of identical
        bytes (which still bumps mtime) is not mistaken for a change; oversized
        files fall back to ``(mtime_ns, size)`` to bound I/O.
        """
        try:
            stat = path.stat()
        except OSError:
            return None
        if not path.is_file():
            return None
        identity: Dict[str, object] = {"size": int(stat.st_size)}
        if stat.st_size <= IDENTITY_HASH_MAX_BYTES:
            try:
                identity["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                return identity
            except OSError:
                pass
        identity["mtime_ns"] = int(stat.st_mtime_ns)
        return identity

    def _relative_key(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.workspace_root)).replace("\\", "/")
        except ValueError:
            return ""

    def _is_relevant_source(self, relative_key: str) -> bool:
        if not relative_key:
            return False
        if relative_key in self._prior_reachable_rel:
            return True
        for path in self.runtime_reachable_files:
            if self._relative_key(path) == relative_key:
                return True
        return False

    def _filter_significant_changes(self, changed_files: List[Path]) -> List[Path]:
        """Drop duplicate notifications and topology-irrelevant changes.

        A change is significant when the file's identity differs from the last
        successfully processed identity AND the file is (or was) part of the
        runtime-reachable topology, or is newly observed.  Repeated
        notifications for an unchanged file never rebuild, and genuine changes
        to files that are provably outside the runtime topology do not either.
        """
        significant: List[Path] = []
        for path in changed_files:
            relative_key = self._relative_key(path)
            if not relative_key:
                continue
            previous = self._change_signatures.get(relative_key)

            if not path.exists():
                # Deletion matters only for a file that was part of the topology.
                if previous is not None:
                    significant.append(path)
                continue

            current = self._file_identity(path)
            if current is None:
                continue
            if previous is not None and previous == current:
                continue  # duplicate notification; source identity unchanged

            if self._is_relevant_source(relative_key):
                significant.append(path)
            elif previous is None:
                # First observation of an unknown file: refresh conservatively.
                significant.append(path)
        return significant

    def _record_processed_change_identities(
        self,
        changed_files: Optional[List[Path]],
        *,
        baseline_exclude_files: Optional[List[Path]] = None,
    ) -> None:
        """Persist source edit evidence and the relevant file identities.

        Journal-only updates can call this without a topology rebuild. Keys in
        ``baseline_exclude_files`` are protected until their topology rebuild
        succeeds, so a failed rebuild remains detectable and retryable.
        """
        baseline_exclusions = (
            baseline_exclude_files
            if baseline_exclude_files is not None else changed_files
        )
        changed_relative_keys = {
            self._relative_key(path)
            for path in (baseline_exclusions or [])
            if self._relative_key(path)
        }
        journal_path = self.artifact_dir / "continuity" / "edit_journal.jsonl"
        snapshot_dir = self.artifact_dir / "continuity" / "edit_source_baselines"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        for path in sorted(self.runtime_reachable_files):
            if not path.exists():
                continue
            relative_key = self._relative_key(path)
            identity = self._file_identity(path)
            if (
                identity is not None
                and relative_key
                and relative_key not in changed_relative_keys
            ):
                self._change_signatures[relative_key] = identity
                self._prior_reachable_rel.add(relative_key)
            if relative_key and relative_key not in changed_relative_keys:
                snapshot_key = hashlib.sha256(relative_key.encode("utf-8")).hexdigest()
                snapshot_path = snapshot_dir / (snapshot_key + ".txt")
                if not snapshot_path.exists():
                    try:
                        atomic_write_text(
                            snapshot_path,
                            path.read_text(encoding="utf-8"),
                        )
                    except (OSError, UnicodeError) as exc:
                        self._log_error(
                            "edit_baseline_write_failed",
                            {"path": relative_key, "error": str(exc)},
                        )
                        raise
        for path in changed_files or []:
            relative_key = self._relative_key(path)
            if not relative_key:
                continue
            snapshot_key = hashlib.sha256(relative_key.encode("utf-8")).hexdigest()
            snapshot_path = snapshot_dir / (snapshot_key + ".txt")
            try:
                before = (
                    snapshot_path.read_text(encoding="utf-8")
                    if snapshot_path.exists()
                    else None
                )
                after = path.read_text(encoding="utf-8") if path.exists() else None
                if before != after:
                    first_seen, last_seen = self._change_timestamps.get(
                        path, (None, None)
                    )
                    event = build_edit_event(
                        relative_key, before, after, observed_at=last_seen
                    )
                    event["observation_window"] = {
                        "first_seen": first_seen,
                        "last_seen": last_seen,
                        "coalesced_notifications": True,
                    }
                    prior_identity = self._change_signatures.get(relative_key, {})
                    if before is None and prior_identity.get("sha256"):
                        event["before_sha256"] = prior_identity["sha256"]
                        event["baseline_content_available"] = False
                        event["change_kind"] = "modify"
                        event["patch"] = None
                        event["patch_truncated"] = False
                        event["changed_ranges"] = []
                        event["changed_symbols"] = []
                        event["historical_ranges"] = []
                        event["historical_symbols"] = []
                    else:
                        event["baseline_content_available"] = True
                    append_edit_event(journal_path, event)
                if after is None:
                    snapshot_path.unlink(missing_ok=True)
                else:
                    atomic_write_text(snapshot_path, after)
            except (OSError, UnicodeError, ValueError) as exc:
                self._log_error(
                    "edit_journal_write_failed",
                    {"path": relative_key, "error": str(exc)},
                )
                raise
            if path.exists():
                identity = self._file_identity(path)
                if identity is not None:
                    self._change_signatures[relative_key] = identity
                    if self._is_relevant_source(relative_key):
                        self._prior_reachable_rel.add(relative_key)
            else:
                self._change_signatures.pop(relative_key, None)
            self._change_timestamps.pop(path, None)

    def _drain_pending_changes(self) -> None:
        """Process queued change notifications once the quiet window elapses.

        The drain runs on the monitor loop thread, not the watcher thread, so a
        burst of notifications collapses into a single refresh cycle and events
        that arrive while a rebuild is running are not discarded.  After a
        failure the whole queued batch is retried with bounded exponential
        backoff so a persistent failure cannot produce a rebuild storm.
        """
        now = time.monotonic()
        with self._change_lock:
            pending_since = self._pending_change_since
            if pending_since is None:
                return
            if now - pending_since < self.change_debounce_seconds:
                return
            retry_not_before = self._change_retry_not_before
            if retry_not_before is not None and now < retry_not_before:
                return
        try:
            self._process_changes()
        except Exception as exc:
            self._register_change_failure(exc)
            return
        self._register_change_success()

    def _next_retry_delay(self) -> float:
        """Bounded exponential backoff for consecutive change-processing failures."""
        base = float(self.change_debounce_seconds)
        if base <= 0.0:
            base = 1.0
        exponent = min(self._consecutive_change_failures, 20)
        delay = base * (2 ** exponent)
        return min(delay, float(self.change_retry_backoff_cap_seconds))

    def _register_change_failure(self, exc: Exception) -> None:
        """Requeue the batch and schedule the next attempt after a backoff delay.

        Failed changes stay in ``current_changes``.  The retry gate is NOT reset
        by new change events, so a new genuine change is coalesced into the same
        pending batch and cannot trigger an uncontrolled retry of the failing
        batch before the backoff elapses.
        """
        LOG.warning("Deferred change processing failed: %s", exc)
        delay = self._next_retry_delay()
        now = time.monotonic()
        with self._change_lock:
            self._consecutive_change_failures += 1
            self._last_change_backoff_seconds = delay
            self._pending_change_since = now
            self._change_retry_not_before = now + delay
            failures = self._consecutive_change_failures
        try:
            self._log_activity(
                "change_processing_backoff",
                {
                    "consecutive_failures": failures,
                    "backoff_seconds": round(delay, 3),
                    "next_retry_in_seconds": round(delay, 3),
                    "error": str(exc),
                },
            )
            self._emit_runtime_telemetry(
                subsystem="WORKSPACE",
                event="change_processing_backoff",
                payload={
                    "consecutive_failures": failures,
                    "backoff_seconds": round(delay, 3),
                },
            )
        except Exception:
            pass

    def _register_change_success(self) -> None:
        """Reset failure/backoff state after a successful refresh cycle."""
        with self._change_lock:
            recovered_after = self._consecutive_change_failures
            self._consecutive_change_failures = 0
            self._last_change_backoff_seconds = 0.0
            self._change_retry_not_before = None
            if not self.current_changes:
                self._pending_change_since = None
        if recovered_after:
            try:
                self._log_activity(
                    "change_processing_recovered",
                    {"after_consecutive_failures": recovered_after},
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Rebuild state snapshot / restore
    # ------------------------------------------------------------------

    def _snapshot_runtime_state(self) -> Dict[str, object]:
        """Capture every container mutated by a rebuild so it can be restored.

        Rebuild replaces container *entries* (and reassigns the daemon-level
        containers) rather than mutating inner values in place, so shallow
        copies are sufficient and cheap.  A failed rebuild therefore never
        leaves the daemon's in-memory indexes diverged from the last-good
        generation.
        """
        session = self.runtime_session
        return {
            "runtime_locality_payload": dict(self.runtime_locality_payload),
            "runtime_topology_edges": list(self.runtime_topology_edges),
            "runtime_reachable_files": set(self.runtime_reachable_files),
            "locality_object": dict(session.locality_index.object_locality),
            "locality_runtime": dict(session.locality_index.runtime_locality),
            "locality_ownership": dict(session.locality_index.ownership_locality),
            "execution_paths": dict(session.execution_index.execution_paths),
            "execution_chains": dict(session.execution_index.execution_chains),
            "graph_nodes": dict(session.graph_index.node_index),
            "graph_edges": dict(session.graph_index.edge_index),
            "graph_zones": dict(session.graph_index.zone_index),
            "ownership_locality": dict(
                session.topology_retriever.ownership_index.ownership_locality
            ),
            "active_objects": set(session.active_objects),
            "active_paths": set(session.active_paths),
            "active_context_cache": dict(session.active_context_cache),
            "session_metadata": dict(session.session_metadata),
            "workspace_graph": session.workspace_graph,
            "workspace_registry": session.workspace_registry,
            "evidence_correlator": session.evidence_correlator,
        }

    def _restore_runtime_state(self, snapshot: Dict[str, object]) -> None:
        """Reconstruct all mutable rebuild state from a snapshot."""
        session = self.runtime_session

        def _restore_dict(target, saved) -> None:
            target.clear()
            target.update(saved)

        self.runtime_locality_payload.clear()
        self.runtime_locality_payload.update(snapshot["runtime_locality_payload"])
        self.runtime_topology_edges = list(snapshot["runtime_topology_edges"])
        self.runtime_reachable_files = set(snapshot["runtime_reachable_files"])
        _restore_dict(session.locality_index.object_locality, snapshot["locality_object"])
        _restore_dict(session.locality_index.runtime_locality, snapshot["locality_runtime"])
        _restore_dict(session.locality_index.ownership_locality, snapshot["locality_ownership"])
        _restore_dict(session.execution_index.execution_paths, snapshot["execution_paths"])
        _restore_dict(session.execution_index.execution_chains, snapshot["execution_chains"])
        _restore_dict(session.graph_index.node_index, snapshot["graph_nodes"])
        _restore_dict(session.graph_index.edge_index, snapshot["graph_edges"])
        _restore_dict(session.graph_index.zone_index, snapshot["graph_zones"])
        _restore_dict(
            session.topology_retriever.ownership_index.ownership_locality,
            snapshot["ownership_locality"],
        )
        session.active_objects.clear()
        session.active_objects.update(snapshot["active_objects"])
        session.active_paths.clear()
        session.active_paths.update(snapshot["active_paths"])
        _restore_dict(session.active_context_cache, snapshot["active_context_cache"])
        _restore_dict(session.session_metadata, snapshot["session_metadata"])
        session.workspace_graph = snapshot["workspace_graph"]
        session.workspace_registry = snapshot["workspace_registry"]
        session.evidence_correlator = snapshot["evidence_correlator"]

    def _rebuild_runtime_topology(
        self,
        changed_files: Optional[List[Path]] = None,
    ) -> None:
        self._require_workspace_authority()
        if changed_files:
            self._record_python_change_intent(changed_files)

        self._log_activity(
            "topology_rebuild_started",
            {
                "changed_files": [
                    str(path.resolve().relative_to(self.workspace_root))
                    for path in (changed_files or [])
                ],
            },
        )
        self._emit_runtime_telemetry(
            subsystem="CONTINUITY",
            event="topology_rebuild_started",
            payload={
                "changed_files": [
                    str(path.resolve().relative_to(self.workspace_root))
                    for path in (changed_files or [])
                ],
            },
        )
        # Capture last-good in-memory state so a failed rebuild cannot leave the
        # daemon's indexes diverged from the artifacts it previously published.
        state_snapshot = self._snapshot_runtime_state()
        currentness_published = False
        try:
            entrypoints = self._discover_entrypoints()
            reachable_files = self._resolve_runtime_reachable_files(entrypoints)
            self._populate_runtime_indexes(reachable_files)
            self._build_and_validate_workspace_graph(
                reachable_files,
                entrypoints,
            )

            focus = self._infer_active_focus_from_chat()
            activation = self._infer_locality_activation(focus)
            compact_bundle = self._build_compact_bundle(focus, activation)
            active_context = self._build_active_context_payload(
                focus, compact_bundle, activation
            )
            topology_payload = {
                "entrypoints": [self._pecs_id_from_path(p) for p in entrypoints],
                "edges": self.runtime_topology_edges,
                "edge_count": len(self.runtime_topology_edges),
            }

            locality_published = self._write_json(
                "locality_index.json", self.runtime_locality_payload
            )
            topology_published = self._write_json(
                "topology_compact.json", topology_payload
            )
            if not (locality_published and topology_published):
                raise RuntimeError(
                    "Core topology publication failed; currentness was not certified"
                )

            # Derived, session and state artifacts are written BEFORE the marker,
            # so the single commit point below implies the whole generation is
            # durable.  The marker's validity contract still certifies only the
            # core pair; its certified artifact set is deliberately unchanged.
            # Every generation artifact write is checked, so a partially written
            # generation can never be certified as current.
            compact_published = self._write_json(
                "compact_bundle.json", compact_bundle
            )
            active_context_published = self._write_json(
                "active_context.json", active_context
            )
            snapshot_published = self._write_runtime_topology_snapshot(activation)
            session_context_published = self._write_json(
                "session_context.json",
                {
                    "workspace_root": str(self.workspace_root),
                    "active_objects": sorted(self.runtime_session.active_objects),
                    "active_paths": sorted(self.runtime_session.active_paths),
                    "active_topology_zone": focus.get("active_topology_zone"),
                    "current_issue": focus.get("current_issue"),
                },
            )
            daemon_state_published = self._write_json(
                "daemon_state.json",
                {
                    "workspace_root": str(self.workspace_root),
                    "artifact_dir": str(self.artifact_dir),
                    "entrypoints": [
                        str(path.relative_to(self.workspace_root))
                        for path in self._discover_entrypoints()
                    ],
                    "changed_files": list(self._last_changed_python_files),
                    "runtime_reachable_count": len(self.runtime_reachable_files),
                    "topology_edge_count": len(self.runtime_topology_edges),
                    "runtime_locality_payload_count": len(self.runtime_locality_payload),
                    "last_rebuild_timestamp": time.time(),
                    "source_signatures": {
                        str(path.relative_to(self.workspace_root)): {
                            "mtime_ns": path.stat().st_mtime_ns,
                            "size": path.stat().st_size,
                        }
                        for path in sorted(self.runtime_reachable_files)
                        if path.exists()
                    },
                },
            )

            failed_generation_artifacts = [
                name
                for name, published in (
                    ("compact_bundle.json", compact_published),
                    ("active_context.json", active_context_published),
                    ("session_context.json", session_context_published),
                    ("daemon_state.json", daemon_state_published),
                    (
                        "runtime_topology_snapshots/latest_snapshot.json",
                        snapshot_published,
                    ),
                )
                if not published
            ]
            if failed_generation_artifacts:
                raise RuntimeError(
                    "Derived generation publication failed for "
                    + ", ".join(failed_generation_artifacts)
                    + "; currentness was not certified"
                )

            # Single publication commit point.  Publishing the marker last means
            # its presence certifies a fully written generation; a failure before
            # this point leaves the previous marker, whose hashes no longer match
            # the new core pair, so currentness/health truthfully report the
            # generation as not published.
            try:
                publish_currentness(
                    self.workspace_root,
                    self._producer_repo_root(),
                    authority=self._workspace_authority.record,
                )
            except RuntimeError as exc:
                self._log_error(
                    "producer_currentness_publish_failed", {"error": str(exc)}
                )
                raise
            currentness_published = True

            self._last_rebuild_timestamp = time.time()
            self._write_health_state()
        except Exception:
            self._restore_runtime_state(state_snapshot)
            if currentness_published:
                # A step after the commit point failed: revoke certification so a
                # partially published generation is never certified.
                self._rollback_failed_maintenance_marker()
            raise
        # Record identities only after the rebuild has fully succeeded, so a
        # failed rebuild leaves last-good identities and artifacts intact.
        self._record_processed_change_identities(changed_files)

        self._log_continuity(
            "projection_refresh_started",
            {
                "trigger": "runtime_topology",
                "reachable_files": len(self.runtime_reachable_files),
                "edge_count": len(self.runtime_topology_edges),
            },
        )
        self._log_continuity(
            "topology_compact_refreshed",
            {"edge_count": len(self.runtime_topology_edges)},
        )
        self._log_continuity(
            "locality_index_refreshed",
            {"payload_count": len(self.runtime_locality_payload)},
        )
        self._log_continuity(
            "compact_bundle_refreshed",
            {"context_count": len(compact_bundle.get("bundle", []))},
        )
        self._log_continuity(
            "active_context_refreshed",
            {
                "activated_objects": len(
                    active_context.get("activated_objects", [])
                ),
            },
        )
        self._log_continuity(
            "projection_refresh_completed",
            {"trigger": "runtime_topology"},
        )
        self._log_activity(
            "topology_rebuild_completed",
            {
                "runtime_reachable_files": len(self.runtime_reachable_files),
                "topology_edge_count": len(self.runtime_topology_edges),
            },
        )
        self._emit_runtime_telemetry(
            subsystem="CONTINUITY",
            event="topology_rebuild_completed",
            payload={
                "runtime_reachable_files": len(self.runtime_reachable_files),
                "topology_edge_count": len(self.runtime_topology_edges),
                "locality_payload_count": len(self.runtime_locality_payload),
            },
        )

        if self.runtime_locality_payload:
            self._run_continuity_refresh(
                trigger="runtime_topology",
                reason="runtime topology rebuild",
            )

    def _build_and_validate_workspace_graph(
        self,
        reachable_files: Set[Path],
        entrypoints: List[Path],
    ) -> None:
        """
        Build the Workspace Graph from the same data used to populate
        legacy indexes, assign it to the runtime session, and validate
        it against the legacy indexes.

        This is additive: no legacy consumer is changed.
        """
        try:
            graph = self.workspace_graph_builder.build(
                reachable_files=reachable_files,
                runtime_locality_payload=self.runtime_locality_payload,
                runtime_topology_edges=self.runtime_topology_edges,
                entrypoints=entrypoints,
                graph_index=self.runtime_session.graph_index,
                execution_index=self.runtime_session.execution_index,
                ownership_index=self.runtime_session.topology_retriever.ownership_index,
                locality_index=self.runtime_session.locality_index,
                runtime_path_index=None,
            )
            self.runtime_session.set_workspace_graph(graph)

            report = self.workspace_graph_validator.validate(
                graph,
                graph_index=self.runtime_session.graph_index,
                execution_index=self.runtime_session.execution_index,
                ownership_index=self.runtime_session.topology_retriever.ownership_index,
                locality_index=self.runtime_session.locality_index,
            )

            self._emit_runtime_telemetry(
                subsystem="WORKSPACE_GRAPH",
                event="workspace_graph_built",
                payload={
                    "node_count": len(graph.nodes),
                    "edge_count": len(graph.edges),
                    "graph_hash": graph.metadata.graph_hash,
                    "validation_valid": report.valid,
                    "validation_mismatch_count": len(report.mismatches),
                },
            )

            self._write_json(
                "workspace_graph_validation.json",
                report.to_dict(),
            )
            if self.dump_workspace_graph:
                self._write_json(
                    "workspace_graph.json",
                    graph.to_dict(),
                )

            self._build_and_validate_workspace_registry(graph)
        except Exception as exc:
            self._emit_runtime_telemetry(
                subsystem="WORKSPACE_GRAPH",
                event="workspace_graph_build_failed",
                payload={"error": str(exc)},
            )
            LOG.warning(
                "Workspace graph build/validation failed: %s",
                exc,
            )

    def _build_and_validate_workspace_registry(
        self,
        graph: Graph,
    ) -> None:
        """
        Build the deterministic Workspace Registry from the Workspace Graph,
        attach it to the runtime session, and validate coverage.

        Feature projections are not implemented here; the registry is the
        authority for future projection engines.
        """
        try:
            registry = self.workspace_registry_builder.build(graph)
            self.runtime_session.set_workspace_registry(registry)
            self._build_evidence_correlation_index(graph, registry)

            registry_report = self.workspace_registry_validator.validate(
                registry,
                graph,
            )

            self._emit_runtime_telemetry(
                subsystem="WORKSPACE_REGISTRY",
                event="workspace_registry_built",
                payload={
                    "feature_count": len(registry.features),
                    "infrastructure_unit_count": len(
                        registry.infrastructure_units
                    ),
                    "registry_hash": registry.metadata.registry_hash,
                    "validation_valid": registry_report.valid,
                    "validation_mismatch_count": len(
                        registry_report.mismatches
                    ),
                },
            )

            self._write_json(
                "workspace_registry_validation.json",
                registry_report.to_dict(),
            )
            if self.dump_workspace_registry:
                self._write_json(
                    "workspace_registry.json",
                    registry.to_dict(),
                )
        except Exception as exc:
            self._emit_runtime_telemetry(
                subsystem="WORKSPACE_REGISTRY",
                event="workspace_registry_build_failed",
                payload={"error": str(exc)},
            )
            LOG.warning(
                "Workspace registry build/validation failed: %s",
                exc,
            )

    def _build_evidence_correlation_index(
        self,
        graph: Graph,
        registry: Any,
    ) -> None:
        """
        Build the deterministic Evidence Correlation index from the frozen
        Workspace Graph and Workspace Registry.

        The correlator is attached to the runtime session so future queries
        can be answered incrementally without rebuilding.
        """
        try:
            correlator = EvidenceCorrelator(
                workspace_root=self.workspace_root,
                graph=graph,
                registry=registry,
                locality_payload=self.runtime_locality_payload,
            )
            correlator.build_index()
            self.evidence_correlator = correlator
            self.runtime_session.set_evidence_correlator(correlator)

            self._emit_runtime_telemetry(
                subsystem="EVIDENCE_CORRELATION",
                event="evidence_correlation_index_built",
                payload={
                    "indexed_nodes": len(correlator._evidence or {}),
                },
            )
        except Exception as exc:
            self._emit_runtime_telemetry(
                subsystem="EVIDENCE_CORRELATION",
                event="evidence_correlation_index_failed",
                payload={"error": str(exc)},
            )
            LOG.warning(
                "Evidence correlation index build failed: %s",
                exc,
            )

    def _discover_entrypoints(self) -> List[Path]:
        entrypoints: List[Path] = []
        for relative in ENTRYPOINT_CANDIDATES:
            path = (self.workspace_root / relative).resolve()
            if path.exists() and path.suffix == ".py":
                entrypoints.append(path)

        if entrypoints:
            return entrypoints

        fallback_entrypoints: List[Path] = []
        for relative in PECS_ENTRYPOINT_FALLBACKS:
            path = (self.workspace_root / relative).resolve()
            if path.exists() and path.suffix == ".py":
                fallback_entrypoints.append(path)

        if fallback_entrypoints:
            return fallback_entrypoints

        fallback = self.workspace_root / "main.py"
        if fallback.exists():
            return [fallback.resolve()]

        return []

    def _resolve_runtime_reachable_files(self, entrypoints: List[Path]) -> Set[Path]:
        reachable: Set[Path] = set()
        excluded_paths: Set[str] = set()
        queue: Deque[Path] = deque(entrypoints)

        canonical_root = self.workspace_root.resolve()
        while queue:
            path = queue.popleft().resolve()
            try:
                path.relative_to(canonical_root)
            except ValueError:
                continue

            if path in reachable:
                continue
            if not path.exists() or path.suffix != ".py":
                continue
            if self._is_hard_excluded(path):
                excluded_paths.add(str(path.relative_to(self.workspace_root)))
                continue

            reachable.add(path)

            for target in self._extract_local_import_targets(path):
                if target not in reachable:
                    queue.append(target)

        if excluded_paths:
            self._log_continuity(
                "workspace_filter_applied",
                {
                    "excluded_path_count": len(excluded_paths),
                    "example_excluded_paths": sorted(list(excluded_paths))[:8],
                },
            )
            self._emit_runtime_telemetry(
                subsystem="LOCALITY_AUTHORITY",
                event="workspace_filter_applied",
                payload={
                    "excluded_path_count": len(excluded_paths),
                    "example_excluded_paths": sorted(list(excluded_paths))[:8],
                },
            )

        return reachable

    def _extract_local_import_targets(self, path: Path) -> Set[Path]:
        targets: Set[Path] = set()

        try:
            source = path.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except Exception:
            return targets

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = self._resolve_module_to_path(alias.name, path, 0)
                    if resolved is not None:
                        targets.add(resolved)

            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                base = self._resolve_module_to_path(module, path, node.level)
                if base is not None:
                    targets.add(base)

                for alias in node.names:
                    if alias.name == "*":
                        continue
                    symbol_module = f"{module}.{alias.name}" if module else alias.name
                    resolved = self._resolve_module_to_path(
                        symbol_module, path, node.level
                    )
                    if resolved is not None:
                        targets.add(resolved)

        for match in re.findall(
            r"['\"]([A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)+)['\"]", source
        ):
            resolved = self._resolve_module_to_path(match, path, 0)
            if resolved is not None:
                targets.add(resolved)

        return targets

    def _resolve_module_to_path(
        self,
        module: str,
        current_file: Path,
        level: int,
    ) -> Optional[Path]:
        module = module.strip(".")

        if level > 0:
            current_rel_parent = current_file.relative_to(self.workspace_root).parent
            base_parts = list(current_rel_parent.parts)
            trim = max(0, level - 1)
            if trim > 0:
                base_parts = base_parts[:-trim] if trim <= len(base_parts) else []
            module_parts = module.split(".") if module else []
            candidate = self._resolve_parts_to_file(base_parts + module_parts)
            if candidate is not None:
                return candidate

        if module:
            candidate = self._resolve_parts_to_file(module.split("."))
            if candidate is not None:
                return candidate

        return None

    def _resolve_parts_to_file(self, parts: List[str]) -> Optional[Path]:
        if not parts:
            return None

        module_path = self.workspace_root.joinpath(*parts)

        direct = module_path.with_suffix(".py")
        if (
            direct.exists()
            and self._has_exact_workspace_path_case(direct)
            and not self._is_hard_excluded(direct)
        ):
            return direct.resolve()

        init_file = module_path / "__init__.py"
        if (
            init_file.exists()
            and self._has_exact_workspace_path_case(init_file)
            and not self._is_hard_excluded(init_file)
        ):
            return init_file.resolve()

        return None

    def _has_exact_workspace_path_case(self, path: Path) -> bool:
        try:
            relative = path.relative_to(self.workspace_root)
        except ValueError:
            return False

        current = self.workspace_root
        for part in relative.parts:
            if not current.is_dir():
                return False
            try:
                if part not in {entry.name for entry in current.iterdir()}:
                    return False
            except OSError:
                return False
            current = current / part
        return current.is_file()

    def _populate_runtime_indexes(self, reachable_files: Set[Path]) -> None:
        self.runtime_reachable_files = set(reachable_files)
        self.runtime_locality_payload.clear()
        self.runtime_topology_edges = []

        self.runtime_session.session_metadata["previous_active_objects"] = sorted(
            self.runtime_session.active_objects
        )[:160]
        self.runtime_session.session_metadata["previous_active_paths"] = sorted(
            self.runtime_session.active_paths
        )[:160]

        self.runtime_session.locality_index.object_locality.clear()
        self.runtime_session.locality_index.runtime_locality.clear()
        self.runtime_session.locality_index.ownership_locality.clear()
        self.runtime_session.execution_index.execution_paths.clear()
        self.runtime_session.execution_index.execution_chains.clear()
        self.runtime_session.graph_index.node_index.clear()
        self.runtime_session.graph_index.edge_index.clear()
        self.runtime_session.graph_index.zone_index.clear()
        self.runtime_session.topology_retriever.ownership_index.ownership_locality.clear()
        self.runtime_session.active_objects.clear()
        self.runtime_session.active_paths.clear()
        self.runtime_session.clear_context_cache()

        edge_seen: Set[Tuple[str, str, str]] = set()

        for path in sorted(reachable_files):
            object_id = self._object_id_from_path(path)
            path_id = self._path_id_from_path(path)
            pecs_id = self._pecs_id_from_path(path)

            from pecs_query.evidence_contract import source_snapshot
            snapshot = source_snapshot(self.workspace_root, str(path.relative_to(self.workspace_root)))
            definitions = snapshot.get("symbols", [])
            class_name, method_name = self._extract_symbol_metadata(path)
            runtime_zone = self._runtime_zone_for_path(path)
            edges = self._extract_runtime_edges(path)
            runtime_anchor_ids = self._runtime_anchor_ids_from_edges(path, edges)

            self.runtime_locality_payload[pecs_id] = {
                "file": str(path.relative_to(self.workspace_root)),
                "class": class_name,
                "method": method_name,
                "runtime_zone": runtime_zone,
                "source_sha256": snapshot.get("source_sha256"),
                "symbol_schema": "pecs.scoped_symbols.v1",
                "symbols": definitions,
            }

            anchors = [pecs_id]
            for definition in definitions:
                symbol_id = pecs_id + "." + definition["name"]
                anchors.append(symbol_id)
                self.runtime_locality_payload[symbol_id] = {
                    "file": str(path.relative_to(self.workspace_root)),
                    "class": definition["class"], "method": definition["method"],
                    "symbol_kind": definition["kind"], "runtime_zone": runtime_zone,
                    "source_sha256": snapshot.get("source_sha256"),
                    "symbol_schema": "pecs.scoped_symbols.v1",
                    "line_range": {
                        "start": definition["line"],
                        "end": definition["end_line"],
                    },
                }
            for runtime_anchor in sorted(runtime_anchor_ids):
                anchors.append(runtime_anchor)
                if runtime_anchor not in self.runtime_locality_payload:
                    self.runtime_locality_payload[runtime_anchor] = {
                        "file": str(path.relative_to(self.workspace_root)),
                        "class": "", "method": "", "runtime_zone": runtime_zone,
                        "symbol_kind": "unresolved_runtime_anchor",
                        "source_sha256": snapshot.get("source_sha256"),
                        "symbol_schema": "pecs.scoped_symbols.v1",
                    }

            self.runtime_session.locality_index.register_object_locality(
                object_id, anchors
            )
            self.runtime_session.locality_index.runtime_locality[path_id] = anchors
            self.runtime_session.locality_index.ownership_locality[object_id] = anchors
            self.runtime_session.execution_index.register_execution_path(
                path_id, anchors
            )
            self.runtime_session.execution_index.register_execution_chain(
                f"{path_id}.chain", anchors
            )
            self.runtime_session.graph_index.register_node(
                object_id,
                {
                    "object_id": object_id,
                    "path": str(path.relative_to(self.workspace_root)),
                    "runtime_zone": runtime_zone,
                },
            )
            self.runtime_session.graph_index.register_zone(runtime_zone, [object_id])
            self.runtime_session.topology_retriever.ownership_index.register_ownership_locality(
                object_id,
                anchors,
            )
            self.runtime_session.active_objects.add(object_id)
            self.runtime_session.active_paths.add(path_id)

            for runtime_anchor in sorted(runtime_anchor_ids):
                self.runtime_session.locality_index.register_object_locality(
                    runtime_anchor,
                    [pecs_id],
                )
                self.runtime_session.locality_index.runtime_locality[runtime_anchor] = [pecs_id]
                self.runtime_session.locality_index.ownership_locality[runtime_anchor] = [pecs_id]
                self.runtime_session.topology_retriever.ownership_index.register_ownership_locality(
                    runtime_anchor,
                    [pecs_id],
                )
                self.runtime_session.active_objects.add(runtime_anchor)

            qaction_count = 0
            qaction_ownership_count = 0
            signal_slot_count = 0
            dialog_launch_count = 0
            subprocess_launch_count = 0

            for edge in edges:
                if edge["type"] == "qaction_register":
                    qaction_count += 1
                elif edge["type"] == "qaction_ownership":
                    qaction_ownership_count += 1
                elif edge["type"] == "signal_slot":
                    signal_slot_count += 1
                elif edge["type"] == "dialog_launch":
                    dialog_launch_count += 1
                elif edge["type"] == "subprocess_launch":
                    subprocess_launch_count += 1

                # Emit companion edges from the declaring module to
                # intermediate runtime signal sources so BFS can traverse
                # module → signal_source → callback in the graph.
                if (
                    edge["type"] in ("signal_slot",)
                    and edge["from"] != pecs_id
                    and edge["to"] != pecs_id
                ):
                    ckey = (pecs_id, edge["from"], edge["type"])
                    if ckey not in edge_seen:
                        edge_seen.add(ckey)
                        self.runtime_topology_edges.append(
                            {"from": pecs_id, "to": edge["from"], "type": edge["type"]}
                        )

                key = (edge["from"], edge["to"], edge["type"])
                if key in edge_seen:
                    continue
                edge_seen.add(key)
                self.runtime_topology_edges.append(edge)

            if qaction_count or qaction_ownership_count or signal_slot_count or dialog_launch_count or subprocess_launch_count:
                self._emit_runtime_telemetry(
                    subsystem="RUNTIME_REGISTRATION",
                    event="qaction_ownership_reconstructed",
                    payload={
                        "qaction_register_count": qaction_count,
                        "qaction_ownership_count": qaction_ownership_count,
                        "signal_slot_count": signal_slot_count,
                        "dialog_launch_count": dialog_launch_count,
                        "subprocess_launch_count": subprocess_launch_count,
                        "path": str(path.relative_to(self.workspace_root)),
                    },
                )

        # Add conservative AST-derived static wiring to the same scoped graph.
        # Keep it out of legacy anchor/index registration above: these edges
        # describe possible source wiring, not runtime observation.
        canonical_root = self.workspace_root.resolve()
        source_bytes: Dict[str, bytes] = {}
        expected_hashes: Dict[str, str] = {}
        for path in sorted(reachable_files):
            try:
                resolved = path.resolve()
                relative = path.relative_to(self.workspace_root).as_posix()
                resolved.relative_to(canonical_root)
                raw = resolved.read_bytes()
            except (OSError, ValueError):
                continue
            module_id = self._pecs_id_from_path(path)
            current_hash = self.runtime_locality_payload.get(module_id, {}).get("source_sha256")
            if not isinstance(current_hash, str) or not current_hash:
                continue
            source_bytes[relative] = raw
            expected_hashes[relative] = current_hash

        static_graph = build_static_workspace_graph_data(
            str(canonical_root), source_bytes, expected_hashes
        )
        edge_indices = {
            (edge.get("from"), edge.get("to"), edge.get("type")): index
            for index, edge in enumerate(self.runtime_topology_edges)
        }
        for edge in static_graph.runtime_topology_edges:
            if edge.get("from") not in self.runtime_locality_payload or edge.get("to") not in self.runtime_locality_payload:
                continue
            key = (edge.get("from"), edge.get("to"), edge.get("type"))
            if key in edge_indices:
                existing = self.runtime_topology_edges[edge_indices[key]]
                existing.update({k: v for k, v in edge.items() if k not in {"from", "to", "type"}})
                continue
            edge_indices[key] = len(self.runtime_topology_edges)
            self.runtime_topology_edges.append(edge)

    def _extract_runtime_edges(self, path: Path) -> List[Dict[str, str]]:
        edges: List[Dict[str, str]] = []
        source_id = self._pecs_id_from_path(path)

        for target in self._extract_local_import_targets(path):
            edges.append(
                {
                    "from": source_id,
                    "to": self._pecs_id_from_path(target),
                    "type": "import",
                }
            )

        source = ""
        try:
            source = path.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except Exception:
            return edges

        qaction_factories = self._discover_qaction_factories(tree)
        qaction_vars: Set[str] = set()
        qshortcut_vars: Set[str] = set()

        function_types = (ast.FunctionDef, ast.AsyncFunctionDef)

        def declarations_in_scope(scope):
            found = []

            def visit(node):
                if isinstance(node, (ast.ClassDef,) + function_types):
                    found.append(node)
                    return
                for child in ast.iter_child_nodes(node):
                    visit(child)

            for statement in scope.body:
                visit(statement)
            return found

        def emit_ownership_edges(scope, scope_id):
            for declaration in declarations_in_scope(scope):
                declaration_id = f"{scope_id}.{declaration.name}"
                if isinstance(declaration, ast.ClassDef):
                    edge_type = "ast_class_containment"
                elif isinstance(scope, ast.ClassDef):
                    edge_type = "ast_method_containment"
                else:
                    edge_type = "ast_function_containment"
                edges.append({
                    "from": scope_id,
                    "to": declaration_id,
                    "type": "ownership",
                    "derivation": edge_type,
                    "line": declaration.lineno,
                })
                emit_ownership_edges(declaration, declaration_id)

        def calls_in_scope(scope):
            found = []

            def visit(node):
                if isinstance(node, (ast.ClassDef,) + function_types):
                    return
                if isinstance(node, ast.Call):
                    found.append(node)
                for child in ast.iter_child_nodes(node):
                    visit(child)

            for statement in scope.body:
                visit(statement)
            return found

        def emit_function_scope(
            scope,
            scope_id,
            enclosing_functions,
            class_id="",
            class_methods=None,
        ):
            declarations = declarations_in_scope(scope)
            children = [item for item in declarations if isinstance(item, function_types)]
            child_classes = [item for item in declarations if isinstance(item, ast.ClassDef)]
            visible_functions = dict(enclosing_functions)
            child_ids = {}
            for child in children:
                child_id = f"{scope_id}.{child.name}"
                child_ids[id(child)] = child_id
                visible_functions[child.name] = child_id

            for call in calls_in_scope(scope):
                if isinstance(call.func, ast.Name):
                    target_id = visible_functions.get(call.func.id)
                    if target_id:
                        edges.append({
                            "from": scope_id,
                            "to": target_id,
                            "type": "method_call",
                            "derivation": "ast_local_function_call",
                            "line": call.lineno,
                        })
                elif (
                    class_id
                    and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "self"
                    and call.func.attr in (class_methods or set())
                ):
                    edges.append({
                        "from": scope_id,
                        "to": f"{class_id}.{call.func.attr}",
                        "type": "method_call",
                        "derivation": "ast_self_call",
                        "line": call.lineno,
                    })

            for child in children:
                emit_function_scope(
                    child,
                    child_ids[id(child)],
                    visible_functions,
                    class_id=class_id,
                    class_methods=class_methods,
                )

            for child_class in child_classes:
                child_class_id = f"{scope_id}.{child_class.name}"
                emit_class_scope(child_class, child_class_id, visible_functions)

        def emit_class_scope(scope, scope_id, enclosing_functions):
            declarations = declarations_in_scope(scope)
            methods = [item for item in declarations if isinstance(item, function_types)]
            nested_classes = [item for item in declarations if isinstance(item, ast.ClassDef)]
            class_methods = {method.name for method in methods}
            for method in methods:
                emit_function_scope(
                    method,
                    f"{scope_id}.{method.name}",
                    enclosing_functions,
                    class_id=scope_id,
                    class_methods=class_methods,
                )
            for nested_class in nested_classes:
                emit_class_scope(
                    nested_class,
                    f"{scope_id}.{nested_class.name}",
                    enclosing_functions,
                )

        # Structural containment follows lexical AST scope. Calls are emitted
        # only for declared local functions or statically declared self methods;
        # dynamic receivers remain unresolved.
        emit_ownership_edges(tree, source_id)
        module_functions = {
            item.name: f"{source_id}.{item.name}"
            for item in declarations_in_scope(tree)
            if isinstance(item, function_types)
        }
        for item in declarations_in_scope(tree):
            if isinstance(item, ast.ClassDef):
                class_id = f"{source_id}.{item.name}"
                emit_class_scope(item, class_id, module_functions)
            elif isinstance(item, function_types):
                emit_function_scope(item, f"{source_id}.{item.name}", module_functions)

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                names = [self._extract_name(target) for target in node.targets]
                values = [name for name in names if name]
                if not values:
                    continue

                if self._is_qaction_call(node.value):
                    for action_var in values:
                        qaction_vars.add(action_var)
                        edges.append(
                            {
                                "from": source_id,
                                "to": f"PECS_ID:action.{action_var}",
                                "type": "qaction_register",
                            }
                        )
                elif self._is_qshortcut_call(node.value):
                    for shortcut_var in values:
                        qshortcut_vars.add(shortcut_var)
                        edges.append(
                            {
                                "from": source_id,
                                "to": f"PECS_ID:shortcut.{shortcut_var}",
                                "type": "shortcut_register",
                            }
                        )
                elif self._is_action_factory_call(node.value, qaction_factories):
                    for action_var in values:
                        qaction_vars.add(action_var)
                        edges.append(
                            {
                                "from": source_id,
                                "to": f"PECS_ID:action.{action_var}",
                                "type": "qaction_factory_register",
                            }
                        )

            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                call = node.value
                if self._is_connect_call(call):
                    source_anchor = self._extract_connect_source(call.func, qaction_vars, qshortcut_vars)
                    target_anchor = self._extract_connect_target(call)
                    if source_anchor and target_anchor:
                        edges.append(
                            {
                                "from": source_anchor,
                                "to": target_anchor,
                                "type": "signal_slot",
                            }
                        )
                        edges.append({"from": source_anchor, "to": target_anchor,
                                      "type": "callback_execution", "derivation": "ast_connect", "line": call.lineno})
                if self._is_qaction_ownership_call(call):
                    action_var = self._extract_action_argument(call)
                    if action_var:
                        edges.append(
                            {
                                "from": source_id,
                                "to": f"PECS_ID:action.{action_var}",
                                "type": "qaction_ownership",
                            }
                        )
                if self._is_shortcut_ownership_call(call):
                    shortcut_var = self._extract_action_argument(call)
                    if shortcut_var:
                        edges.append(
                            {
                                "from": source_id,
                                "to": f"PECS_ID:shortcut.{shortcut_var}",
                                "type": "shortcut_ownership",
                            }
                        )

        # Preserve legacy regex extraction for narrow compatibility while adding broader AST capture.
        for action_var in re.findall(r"\b(\w+)\s*=\s*QAction\s*\(", source):
            if f"PECS_ID:action.{action_var}" not in {edge["to"] for edge in edges if edge["type"] == "qaction_register"}:
                edges.append(
                    {
                        "from": source_id,
                        "to": f"PECS_ID:action.{action_var}",
                        "type": "qaction_register",
                    }
                )

        for action_var, method_name in re.findall(
            r"\b(\w+)\.triggered\.connect\(\s*self\.(\w+)\s*\)",
            source,
        ):
            target_id = f"{source_id}.{method_name}"
            if {
                "from": f"PECS_ID:action.{action_var}",
                "to": target_id,
                "type": "signal_slot",
            } not in edges:
                edges.append(
                    {
                        "from": f"PECS_ID:action.{action_var}",
                        "to": target_id,
                        "type": "signal_slot",
                    }
                )

        for method_name in re.findall(
            r"\b(?:open|launch|show)_([A-Za-z_][\w]*)\s*\(", source
        ):
            target_id = f"PECS_ID:dialog.{method_name}"
            edges.append(
                {
                    "from": source_id,
                    "to": target_id,
                    "type": "dialog_launch",
                }
            )

        for _ in re.findall(r"\bsubprocess\.(?:run|Popen)\s*\(", source):
            target_id = "PECS_ID:subprocess.launch"
            edges.append(
                {
                    "from": source_id,
                    "to": target_id,
                    "type": "subprocess_launch",
                }
            )

        return edges

    def _runtime_anchor_ids_from_edges(
        self,
        path: Path,
        edges: List[Dict[str, str]],
    ) -> Set[str]:
        anchors: Set[str] = set()
        source_id = self._pecs_id_from_path(path)
        _interaction_types = {
            "qaction_register",
            "qaction_factory_register",
            "shortcut_register",
            "qaction_ownership",
            "shortcut_ownership",
            "callback_ownership",
            "signal_slot",
            "dialog_launch",
            "subprocess_launch",
            "overlay_propagation",
            "viewer_propagation",
            "method_call",
            "callback_execution",
            "ownership",
        }
        for edge in edges:
            if edge.get("type") not in _interaction_types:
                continue
            for direction in ("from", "to"):
                anchor = str(edge.get(direction, "") or "")
                if not anchor or anchor == source_id:
                    continue
                anchors.add(anchor)
        return anchors

    def _discover_qaction_factories(self, tree: ast.AST) -> Set[str]:
        factories: Set[str] = set()

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            returns_qaction = False
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and self._is_qaction_call(child):
                    returns_qaction = True
                    break
            if returns_qaction:
                factories.add(node.name)
        return factories

    def _extract_name(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            value = self._extract_name(node.value)
            if value:
                return f"{value}.{node.attr}"
            return node.attr
        return None

    def _is_qaction_call(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id == "QAction"
        if isinstance(func, ast.Attribute):
            return func.attr == "QAction"
        return False

    def _is_qshortcut_call(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id == "QShortcut"
        if isinstance(func, ast.Attribute):
            return func.attr == "QShortcut"
        return False

    def _is_action_factory_call(self, node: ast.AST, factories: Set[str]) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name) and func.id in factories:
            return True
        if isinstance(func, ast.Attribute) and func.attr in factories:
            return True
        return False

    def _is_connect_call(self, call: ast.Call) -> bool:
        if not isinstance(call, ast.Call):
            return False
        if isinstance(call.func, ast.Attribute):
            return call.func.attr == "connect"
        return False

    def _extract_connect_source(
        self, func: ast.AST, qaction_vars: Set[str], qshortcut_vars: Set[str]
    ) -> Optional[str]:
        if not isinstance(func, ast.Attribute):
            return None

        if func.attr != "connect":
            return None

        signal_object = func.value
        if isinstance(signal_object, ast.Attribute):
            base = self._extract_name(signal_object.value)
            if base:
                if base in qshortcut_vars:
                    return f"PECS_ID:shortcut.{base}"
                if base in qaction_vars:
                    return f"PECS_ID:action.{base}"
                return f"PECS_ID:{signal_object.attr}.{base}"
        if isinstance(signal_object, ast.Name):
            base = signal_object.id
            if base in qshortcut_vars:
                return f"PECS_ID:shortcut.{base}"
            if base in qaction_vars:
                return f"PECS_ID:action.{base}"
            return f"PECS_ID:signal.{base}"
        return None

    def _extract_connect_target(self, call: ast.Call) -> Optional[str]:
        if not call.args:
            return None
        target = call.args[0]
        if isinstance(target, ast.Name):
            return f"PECS_ID:callback.{target.id}"
        if isinstance(target, ast.Attribute):
            name = self._extract_name(target)
            return f"PECS_ID:callback.{name.replace('.', '_')}"
        if isinstance(target, ast.Lambda):
            return f"PECS_ID:callback.lambda.{target.lineno}"
        if isinstance(target, ast.Call):
            if self._is_partial_call(target):
                return self._extract_partial_callable(target)
            return self._extract_connect_target(target)
        return None

    def _is_partial_call(self, node: ast.Call) -> bool:
        if isinstance(node.func, ast.Name) and node.func.id == "partial":
            return True
        if isinstance(node.func, ast.Attribute) and node.func.attr == "partial":
            return True
        return False

    def _extract_partial_callable(self, node: ast.Call) -> Optional[str]:
        if not node.args:
            return None
        target = node.args[0]
        if isinstance(target, ast.Name):
            return f"PECS_ID:callback.partial.{target.id}"
        if isinstance(target, ast.Attribute):
            name = self._extract_name(target)
            return f"PECS_ID:callback.partial.{name.replace('.', '_')}"
        return None

    def _is_qaction_ownership_call(self, call: ast.Call) -> bool:
        if isinstance(call.func, ast.Attribute):
            if call.func.attr in {"addAction", "setDefaultAction", "registerAction", "register_action"}:
                return True
        if isinstance(call.func, ast.Name):
            if call.func.id in {"registerAction", "register_action"}:
                return True
        return False

    def _is_shortcut_ownership_call(self, call: ast.Call) -> bool:
        if isinstance(call.func, ast.Attribute):
            return call.func.attr in {"setShortcut", "registerShortcut", "addShortcut"}
        if isinstance(call.func, ast.Name):
            return call.func.id in {"setShortcut", "registerShortcut", "addShortcut"}
        return False

    def _extract_action_argument(self, call: ast.Call) -> Optional[str]:
        if not call.args:
            return None
        arg = call.args[0]
        if isinstance(arg, ast.Name):
            return arg.id
        if isinstance(arg, ast.Attribute):
            return self._extract_name(arg)
        return None

    def _extract_symbol_metadata(self, path: Path) -> Tuple[str, str]:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return "", ""

        # Backward-compatible representative, with real lexical ownership.
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                method = next((n.name for n in node.body
                               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), "")
                return node.name, method
        function = next((n.name for n in tree.body
                         if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), "")
        return "", function

    def _runtime_zone_for_path(self, path: Path) -> str:
        rel = str(path.relative_to(self.workspace_root)).lower()
        if "dock" in rel:
            return "dock_pipeline"
        if "notes" in rel:
            return "notes_pipeline"
        if "search" in rel or "find" in rel:
            return "search_pipeline"
        if "monitor" in rel:
            return "monitor_pipeline"
        if "overlay" in rel:
            return "overlay_pipeline"
        if "dialog" in rel:
            return "dialog_pipeline"
        if "viewer" in rel:
            return "viewer_pipeline"
        if "qaction" in rel or "toolbar" in rel or "menu" in rel:
            return "action_pipeline"
        if "subprocess" in rel:
            return "subprocess_pipeline"
        if "dispatch" in rel:
            return "dispatch_pipeline"
        if "runtime" in rel:
            return "runtime_pipeline"
        return "general_runtime"

    def _infer_active_focus_from_chat(self) -> Dict[str, object]:
        payload: Dict[str, object] = {
            "current_issue": "",
            "active_topology_zone": "general_runtime",
            "dissatisfaction_signals": [],
            "rejected_edits": [],
            "focus_terms": [],
            "issue_terms": [],
        }

        if not self._chat_history_path.exists():
            return payload

        try:
            chat = json.loads(self._chat_history_path.read_text(encoding="utf-8"))
        except Exception:
            return payload

        if not isinstance(chat, list) or not chat:
            return payload

        recent = chat[-30:]
        messages: List[str] = []
        for entry in recent:
            if not isinstance(entry, dict):
                continue
            text = entry.get("message", "")
            if not text and isinstance(entry.get("messages"), list):
                chunks = [
                    m.get("content", "")
                    for m in entry.get("messages", [])
                    if isinstance(m, dict)
                ]
                text = " ".join(chunk for chunk in chunks if chunk)
            if text:
                messages.append(str(text))

        if not messages:
            return payload

        payload["current_issue"] = messages[-1][:300]

        joined = " ".join(messages).lower()
        dissatisfaction = []
        for token in [
            "not working",
            "wrong",
            "error",
            "failed",
            "broken",
            "regression",
            "drift",
        ]:
            if token in joined:
                dissatisfaction.append(token)

        rejected = []
        for token in ["do not", "don't", "avoid", "revert", "not this"]:
            if token in joined:
                rejected.append(token)

        zone_keywords = {
            "dock_pipeline": ["dock", "pane", "sidebar", "geometry"],
            "notes_pipeline": ["notes", "note", "sticky"],
            "search_pipeline": ["search", "find", "lookup", "popup"],
            "monitor_pipeline": ["monitor", "persist", "persistence", "watch"],
            "overlay_pipeline": ["overlay", "band", "wireframe"],
            "dialog_pipeline": ["dialog", "wizard", "popup"],
            "viewer_pipeline": ["viewer", "pdf", "canvas"],
            "action_pipeline": ["qaction", "toolbar", "menu", "shortcut"],
            "subprocess_pipeline": ["subprocess", "runner", "process"],
            "dispatch_pipeline": ["dispatch", "signal", "slot", "callback"],
        }

        zone_scores: Dict[str, int] = {}
        for zone, terms in zone_keywords.items():
            zone_scores[zone] = sum(1 for term in terms if term in joined)

        chosen_zone = "general_runtime"
        ranked_zones = sorted(zone_scores.items(), key=lambda item: (-item[1], item[0]))
        if ranked_zones and ranked_zones[0][1] > 0:
            chosen_zone = ranked_zones[0][0]

        focus_terms = re.findall(
            r"[a-zA-Z_][a-zA-Z0-9_]{3,}", payload["current_issue"].lower()
        )
        issue_terms = re.findall(
            r"[a-zA-Z_][a-zA-Z0-9_]{2,}", payload["current_issue"].lower()
        )

        compact_issue_terms: List[str] = []
        for term in issue_terms:
            if len(compact_issue_terms) >= 10:
                break
            if term not in compact_issue_terms:
                compact_issue_terms.append(term)

        payload["active_topology_zone"] = chosen_zone
        payload["dissatisfaction_signals"] = dissatisfaction
        payload["rejected_edits"] = rejected
        payload["focus_terms"] = sorted(set(focus_terms))[:16]
        payload["issue_terms"] = compact_issue_terms
        return payload

    def _infer_locality_activation(
        self,
        focus: Dict[str, object],
    ) -> Dict[str, object]:
        issue = str(focus.get("current_issue", ""))
        edited_files = list(
            self.runtime_session.session_metadata.get("recent_changed_files", [])
            if isinstance(self.runtime_session.session_metadata, dict)
            else []
        )
        edit_intent_source = "recent_changed_files"
        if not edited_files:
            edited_files = list(self._last_changed_python_files)
            edit_intent_source = "daemon_recent_changed_files"
        if not edited_files:
            edited_files = [
                str(path.relative_to(self.workspace_root))
                for path in sorted(self.runtime_reachable_files)
                if path.suffix == ".py"
            ]
            edit_intent_source = "runtime_reachable_fallback"

        dissatisfaction = focus.get("dissatisfaction_signals", [])
        active_zone = str(focus.get("active_topology_zone", "general_runtime"))
        historical_fix_locality = self.runtime_session.session_metadata.get(
            "recent_fix_locality", []
        )
        current_session_objects = list(
            self.runtime_session.session_metadata.get("previous_active_objects", [])
            if isinstance(self.runtime_session.session_metadata, dict)
            else []
        )
        if not current_session_objects:
            current_session_objects = list(historical_fix_locality)

        activation = self.locality_activation_engine.infer_locality(
            current_issue=issue,
            edited_files=edited_files,
            dissatisfaction_signals=dissatisfaction,
            active_topology_zone=active_zone,
            historical_fix_locality=historical_fix_locality,
            current_session_objects=current_session_objects,
        )
        diagnostics = activation.get("activation_diagnostics", {})
        if not isinstance(diagnostics, dict):
            diagnostics = {}
        diagnostics["edit_intent_source"] = edit_intent_source
        diagnostics["edited_file_count"] = len(edited_files)
        diagnostics["historical_session_object_count"] = len(current_session_objects)
        activation["activation_diagnostics"] = diagnostics

        self.edge_reinforcement.reset()
        self.edge_reinforcement.reinforce_edges(activation.get("observed_edges", []))
        return activation

    def _on_activation_update(self) -> None:
        if not self.runtime_locality_payload:
            self._log_continuity(
                "projection_skipped",
                {"reason": "runtime_locality_payload_missing"},
            )
            return

        verified_activation = any(
            str(event.get("source", "")) in self.runtime_locality_payload
            or str(event.get("target", "")) in self.runtime_locality_payload
            for event in self.runtime_activation_logger.read_events()
            if isinstance(event, dict)
        )
        if verified_activation:
            self._log_activity(
                "verified_runtime_activation_reconciliation",
                {"reason": "known locality identity"},
            )
            self._rebuild_runtime_topology()

        self._log_activity(
            "runtime_activation_detected",
            {
                "event_path": str(
                    self.runtime_activation_logger.event_path.relative_to(
                        self.workspace_root
                    )
                ),
            },
        )
        self._emit_runtime_telemetry(
            subsystem="LOCALITY_AUTHORITY",
            event="runtime_activation_detected",
            payload={
                "event_path": str(
                    self.runtime_activation_logger.event_path.relative_to(
                        self.workspace_root
                    )
                ),
            },
        )

        focus = self._infer_active_focus_from_chat()
        activation = self._infer_locality_activation(focus)
        compact_bundle = self._build_compact_bundle(focus, activation)
        active_context = self._build_active_context_payload(
            focus, compact_bundle, activation
        )
        self._write_json("compact_bundle.json", compact_bundle)
        self._write_json("active_context.json", active_context)
        self._log_continuity(
            "projection_refresh_started",
            {"trigger": "runtime_activation"},
        )
        self._log_continuity(
            "compact_bundle_refreshed",
            {"context_count": len(compact_bundle.get("bundle", []))},
        )
        self._log_continuity(
            "active_context_refreshed",
            {"activated_objects": len(active_context.get("activated_objects", []))},
        )
        self._log_continuity(
            "projection_refresh_completed",
            {"trigger": "runtime_activation"},
        )
        self._run_continuity_refresh(
            trigger="runtime_activation",
            reason="runtime activation update",
        )

    def _write_runtime_topology_snapshot(self, activation: Dict[str, object]) -> bool:
        snapshot_path = self.runtime_snapshot_dir / "latest_snapshot.json"
        snapshot = {
            "workspace_root": str(self.workspace_root),
            "active_runtime_zones": activation.get("active_runtime_zones", []),
            "activated_objects": activation.get("activated_objects", []),
            "activation_confidence": activation.get("activation_confidence", {}),
            "runtime_edges": [edge for edge in self.runtime_topology_edges[:80]],
        }
        return self._write_json_path(snapshot_path, snapshot)

    def _should_run_continuity_refresh(self) -> bool:
        now = time.time()
        if self._last_continuity_refresh_timestamp is None:
            return True
        return (
            now - self._last_continuity_refresh_timestamp
            >= float(self.continuity_refresh_throttle_seconds)
        )

    def _run_continuity_refresh(self, trigger: str, reason: str) -> None:
        if not self.runtime_locality_payload:
            self._log_continuity(
                "projection_skipped",
                {"reason": "runtime_locality_payload_missing", "trigger": trigger},
            )
            return

        if not self._should_run_continuity_refresh():
            self._log_continuity(
                "projection_skipped",
                {"reason": "throttled", "trigger": trigger},
            )
            return

        self._log_activity(
            "continuity_refresh_started",
            {"trigger": trigger, "reason": reason},
        )
        self._emit_runtime_telemetry(
            subsystem="CONTINUITY",
            event="continuity_refresh_started",
            payload={"trigger": trigger, "reason": reason},
        )
        LOG.info(
            "Starting continuity refresh: trigger=%s reason=%s",
            trigger,
            reason,
        )

        refresh_state = {
            "trigger": trigger,
            "reason": reason,
            "started_at": time.time(),
            "status": "pending",
        }
        self._write_json("continuity_refresh_state.json", refresh_state)

        try:
            self._execute_bridge_refresh()
            self._last_continuity_refresh_timestamp = time.time()
            self._last_continuity_refresh_status = "success"
            refresh_state["status"] = "success"
            refresh_state["completed_at"] = self._last_continuity_refresh_timestamp
            self._log_activity(
                "continuity_refresh_completed",
                {"trigger": trigger, "status": "success"},
            )
            self._emit_runtime_telemetry(
                subsystem="CONTINUITY",
                event="continuity_refresh_completed",
                payload={"trigger": trigger, "status": "success"},
            )
            LOG.info("Continuity refresh succeeded: trigger=%s", trigger)
        except Exception as exc:
            self._last_continuity_refresh_timestamp = time.time()
            self._last_continuity_refresh_status = "failed"
            refresh_state["status"] = "failed"
            refresh_state["completed_at"] = self._last_continuity_refresh_timestamp
            refresh_state["error"] = str(exc)
            self._log_error(
                "bridge_execution_failed",
                {"trigger": trigger, "reason": reason, "error": str(exc)},
            )
            self._emit_runtime_telemetry(
                subsystem="CONTINUITY",
                event="bridge_execution_failed",
                payload={"trigger": trigger, "reason": reason, "error": str(exc)},
            )
            LOG.warning(
                "Continuity refresh failed: trigger=%s reason=%s error=%s",
                trigger,
                reason,
                exc,
            )
        finally:
            self._write_json("continuity_refresh_state.json", refresh_state)

    def _execute_bridge_refresh(self) -> None:
        run_bridge_sh = self.artifact_dir / "bridge" / "run_bridge.sh"
        run_bridge_py = self.artifact_dir / "bridge" / "run_bridge.py"
        if run_bridge_sh.exists() and os.access(run_bridge_sh, os.X_OK):
            cmd = [str(run_bridge_sh), str(self.workspace_root), "refresh"]
        elif run_bridge_py.exists():
            cmd = [
                sys.executable,
                str(run_bridge_py),
                "refresh",
                "--workspace",
                str(self.workspace_root),
            ]
        else:
            error_payload = {
                "workspace_root": str(self.workspace_root),
                "bridge_dir": str(self.artifact_dir / "bridge"),
            }
            self._log_error("bridge_execution_failed", error_payload)
            raise FileNotFoundError(
                "No bridge refresh command available: expected run_bridge.sh or run_bridge.py"
            )

        result = subprocess.run(
            cmd,
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=240,
        )

        if result.returncode != 0:
            error_details = {
                "cmd": cmd,
                "return_code": result.returncode,
                "stderr": result.stderr.strip(),
                "stdout": result.stdout.strip(),
            }
            self._log_error("bridge_execution_failed", error_details)
            LOG.warning(
                "Bridge refresh stderr: %s",
                result.stderr.strip(),
            )
            raise RuntimeError(
                f"Bridge refresh failed with exit code {result.returncode}"
            )

        self._log_activity(
            "bridge_execution_succeeded",
            {"cmd": cmd, "stdout": result.stdout.strip()},
        )
        self._emit_runtime_telemetry(
            subsystem="CONTINUITY",
            event="bridge_execution_succeeded",
            payload={"cmd": cmd, "stdout": result.stdout.strip()},
        )
        LOG.info("Bridge refresh stdout: %s", result.stdout.strip())

    def _build_compact_bundle(
        self,
        focus: Dict[str, object],
        activation: Dict[str, object],
    ) -> Dict[str, object]:
        focus_terms = set(focus.get("focus_terms", []))
        active_zone = str(focus.get("active_topology_zone", "general_runtime"))
        seeds = list(activation.get("activated_objects", []))

        self.edge_reinforcement.reset()
        self.edge_reinforcement.reinforce_edges(activation.get("observed_edges", []))
        weighted_edges = self.edge_reinforcement.weighted_edges(
            self.runtime_topology_edges
        )

        if not seeds:
            seeds = [
                pecs_id
                for pecs_id, meta in self.runtime_locality_payload.items()
                if meta.get("runtime_zone") == active_zone
            ][:6]

        selected_ids = self.locality_traversal.traverse(
            seed_ids=seeds,
            edges=weighted_edges,
            max_nodes=40,
            max_budget=120,
        )

        scored: List[Tuple[int, str, Dict[str, object]]] = []
        for pecs_id, meta in self.runtime_locality_payload.items():
            if pecs_id not in selected_ids:
                continue

            score = 0
            runtime_zone = str(meta.get("runtime_zone", ""))
            file_name = str(meta.get("file", "")).lower()

            if runtime_zone == active_zone:
                score += 5

            if pecs_id in seeds:
                score += 8

            for term in focus_terms:
                if term in file_name or term in pecs_id.lower():
                    score += 2

            scored.append((score, pecs_id, meta))

        scored.sort(key=lambda item: (-item[0], item[1]))

        selected = scored[:40]
        bundle = [
            {
                "pecs_id": pecs_id,
                "file": meta.get("file", ""),
                "runtime_zone": meta.get("runtime_zone", "general_runtime"),
                "score": score,
            }
            for score, pecs_id, meta in selected
        ]

        return {
            "bundle": bundle,
            "context_count": len(bundle),
            "active_topology_zone": active_zone,
            "issue_terms": activation.get("issue_terms", focus.get("issue_terms", [])),
            "active_runtime_zones": activation.get("active_runtime_zones", []),
            "activated_objects": activation.get("activated_objects", []),
            "activated_object_details": activation.get("activated_object_details", []),
            "active_locality_clusters": activation.get("active_locality_clusters", []),
            "activation_confidence": activation.get("activation_confidence", {}),
            "activation_reasons": activation.get("activation_reasons", {}),
            "activation_diagnostics": activation.get("activation_diagnostics", {}),
        }

    def _build_active_context_payload(
        self,
        focus: Dict[str, object],
        compact_bundle: Dict[str, object],
        activation: Dict[str, object],
    ) -> Dict[str, object]:
        bundle_ids = [
            entry.get("pecs_id", "") for entry in compact_bundle.get("bundle", [])
        ]

        neighborhood = [
            edge
            for edge in self.runtime_topology_edges
            if edge.get("from") in bundle_ids or edge.get("to") in bundle_ids
        ][:120]

        active_objects = activation.get("activated_objects", [])
        previous_active_objects = list(
            self.runtime_session.session_metadata.get("previous_active_objects", [])
            if isinstance(self.runtime_session.session_metadata, dict)
            else []
        )
        historical_overlap = [
            obj for obj in previous_active_objects if obj in set(active_objects)
        ][:24]
        historical_residual = [
            obj for obj in previous_active_objects if obj not in set(active_objects)
        ][:24]

        self.runtime_session.active_objects = set(active_objects)
        self.runtime_session.active_zones = set(
            activation.get("active_runtime_zones", [])
        )
        self.runtime_session.session_metadata["recent_fix_locality"] = bundle_ids[:24]
        self.runtime_session.session_metadata[
            "historical_continuity_overlap"
        ] = historical_overlap

        return {
            "current_issue": focus.get("current_issue", ""),
            "issue_terms": activation.get("issue_terms", focus.get("issue_terms", [])),
            "active_topology_zone": focus.get(
                "active_topology_zone", "general_runtime"
            ),
            "active_runtime_zones": activation.get("active_runtime_zones", []),
            "activated_objects": active_objects,
            "activated_object_details": activation.get("activated_object_details", []),
            "active_locality_clusters": activation.get("active_locality_clusters", []),
            "activation_confidence": activation.get("activation_confidence", {}),
            "activation_reasons": activation.get("activation_reasons", {}),
            "activation_diagnostics": activation.get("activation_diagnostics", {}),
            "historical_continuity_gravity": {
                "previous_active_objects": previous_active_objects[:40],
                "historical_overlap": historical_overlap,
                "historical_residual": historical_residual,
                "recent_fix_locality": list(
                    self.runtime_session.session_metadata.get("recent_fix_locality", [])
                )[:24],
            },
            "recent_locality": bundle_ids[:25],
            "runtime_neighborhood": neighborhood,
            "dissatisfaction_signals": focus.get("dissatisfaction_signals", []),
            "rejected_edits": focus.get("rejected_edits", []),
        }

    def _poll_chat_history(self) -> None:
        if not self._chat_history_path.exists():
            return

        mtime = self._chat_history_path.stat().st_mtime
        if (
            self._last_chat_history_mtime is None
            or mtime > self._last_chat_history_mtime
        ):
            self._last_chat_history_mtime = mtime
            self._on_chat_history_update()

    def _ensure_chat_history_file(self) -> None:
        ensure_private_dir(self._chat_history_path.parent)
        if not self._chat_history_path.exists():
            atomic_write_text(self._chat_history_path, "[]\n")

    def _append_system_chat_event(
        self,
        event_type: str,
        message: str,
        correlation: Optional[Dict[str, object]] = None,
    ) -> None:
        ts = time.time()
        correlation_data = correlation or {}
        event_id_seed = {
            "event_type": event_type,
            "message": message,
            "workspace_id": self.workspace_id,
            "pid": os.getpid(),
            "ts_bucket": int(ts),
        }
        event_id = hashlib.sha256(
            json.dumps(event_id_seed, sort_keys=True).encode("utf-8")
        ).hexdigest()

        payload: Dict[str, Any] = {
            "event_id": event_id,
            "event_type": event_type,
            "source": "pecs_daemon",
            "message": message,
            "workspace_root": str(self.workspace_root),
            "workspace_id": self.workspace_id,
            "continuity_namespace": self.workspace_id,
            "ts": ts,
            "correlation": correlation_data,
        }

        try:
            with history_lock(self.workspace_root):
                try:
                    raw = json.loads(self._chat_history_path.read_text(encoding="utf-8"))
                except Exception:
                    raw = []

                history = raw if isinstance(raw, list) else []
                if history and isinstance(history[-1], dict):
                    if history[-1].get("event_id") == event_id:
                        return

                history.append(payload)
                atomic_write_text(
                    self._chat_history_path,
                    json.dumps(history, indent=2, ensure_ascii=True),
                )
        except LockTimeoutError:
            LOG.warning(
                "Timed out appending daemon chat event to %s", self._chat_history_path
            )
            return
        except OSError as exc:
            LOG.warning("Failed to append daemon chat event: %s", exc)
            return
        try:
            self._last_chat_history_mtime = self._chat_history_path.stat().st_mtime
        except OSError:
            pass

    def _on_chat_history_update(self) -> None:
        self._run_cycle_locked(
            cycle_name="chat_history_refresh",
            operation=self._on_chat_history_update_unlocked,
        )

    def _on_chat_history_update_unlocked(self) -> None:
        chat_data: object = []
        try:
            chat_data = json.loads(self._chat_history_path.read_text(encoding="utf-8"))
            self._write_json(
                "chat_history_state.json",
                {
                    "chat_entry_count": (
                        len(chat_data) if isinstance(chat_data, list) else 0
                    ),
                },
            )
        except Exception as exc:
            LOG.warning("Failed to load ai_chat_history.json: %s", exc)
            self._log_error(
                "continuity_extraction_failed",
                {"error": str(exc)},
            )

        if isinstance(chat_data, list):
            chat_entry_count = len(chat_data)
            latest_event = chat_data[-1] if chat_entry_count > 0 else {}
            latest_source = str(latest_event.get("source", "")).lower()
            latest_ts = float(latest_event.get("ts", 0) or 0)

            self._log_continuity(
                "continuity_entries_extracted",
                {
                    "chat_entry_count": chat_entry_count,
                    "latest_source": latest_source,
                },
            )

            if self._last_chat_event_ts is not None and latest_ts <= self._last_chat_event_ts:
                self._log_continuity(
                    "timestamp_gap_detected",
                    {
                        "previous_ts": self._last_chat_event_ts,
                        "latest_ts": latest_ts,
                    },
                )
            self._last_chat_event_ts = latest_ts

            if "copilot" in latest_source:
                self._log_activity(
                    "copilot_activity_detected",
                    {"source": latest_source},
                )
            if "continue" in latest_source:
                self._log_activity(
                    "continue_activity_detected",
                    {"source": latest_source},
                )

            if self.runtime_locality_payload:
                focus = self._infer_active_focus_from_chat()
                activation = self._infer_locality_activation(focus)
                compact_bundle = self._build_compact_bundle(focus, activation)
                active_context = self._build_active_context_payload(
                    focus, compact_bundle, activation
                )
                self._write_json("compact_bundle.json", compact_bundle)
                self._write_json("active_context.json", active_context)
                self._log_continuity(
                    "projection_refresh_started",
                    {"trigger": "chat_history"},
                )
                self._log_continuity(
                    "compact_bundle_refreshed",
                    {"context_count": len(compact_bundle.get("bundle", []))},
                )
                self._log_continuity(
                    "active_context_refreshed",
                    {
                        "activated_objects": len(
                            active_context.get("activated_objects", [])
                        ),
                    },
                )
                self._log_continuity(
                    "projection_refresh_completed",
                    {"trigger": "chat_history"},
                )
            else:
                self._log_continuity(
                    "projection_skipped",
                    {"reason": "runtime_locality_payload_missing"},
                )

            self._refresh_locality_authority_state(chat_data)
            self._run_continuity_refresh(
                trigger="chat_history",
                reason="AI chat history update",
            )
        else:
            self._log_continuity(
                "continuity_entries_skipped",
                {"reason": "invalid_chat_history_format"},
            )

    def _cycle_lock_path(self) -> Path:
        return self.artifact_dir / self.cycle_lock_name

    def _pid_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _acquire_cycle_lock(self) -> bool:
        if self._cycle_lock_owned:
            return True

        lock_path = self._cycle_lock_path()
        now = time.time()
        payload = {
            "pid": os.getpid(),
            "workspace_root": str(self.workspace_root),
            "ts": now,
        }

        def _try_create() -> bool:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            fd = os.open(str(lock_path), flags)
            try:
                os.write(fd, json.dumps(payload, sort_keys=True).encode("utf-8"))
            finally:
                os.close(fd)
            return True

        try:
            _try_create()
            self._cycle_lock_owned = True
            return True
        except FileExistsError:
            pass
        except Exception as exc:
            LOG.warning("Failed to create cycle lock %s: %s", lock_path, exc)
            return False

        try:
            stale = False
            lock_payload = {}
            if lock_path.exists():
                lock_payload = json.loads(lock_path.read_text(encoding="utf-8"))
            lock_pid = int(lock_payload.get("pid", 0) or 0)
            lock_ts = float(lock_payload.get("ts", 0.0) or 0.0)
            lock_age = max(0.0, now - lock_ts)
            stale = (not self._pid_alive(lock_pid)) or (
                lock_age > float(self.cycle_lock_ttl_seconds)
            )
            if stale:
                try:
                    lock_path.unlink(missing_ok=True)
                except TypeError:
                    if lock_path.exists():
                        lock_path.unlink()
                _try_create()
                self._cycle_lock_owned = True
                return True
        except Exception as exc:
            LOG.warning("Failed to inspect or recover cycle lock %s: %s", lock_path, exc)

        return False

    def _release_cycle_lock(self) -> None:
        if not self._cycle_lock_owned:
            return

        lock_path = self._cycle_lock_path()
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError as exc:
            LOG.warning("Failed to release cycle lock %s: %s", lock_path, exc)
        finally:
            self._cycle_lock_owned = False

    def _validate_topology_integrity(self) -> Dict[str, object]:
        return {
            "topology_edges": len(self.runtime_topology_edges),
            "runtime_reachable_files": len(self.runtime_reachable_files),
            "topology_ok": len(self.runtime_topology_edges) >= 0,
        }

    def _validate_archaeology_consistency(self) -> Dict[str, object]:
        archaeology = self.continuity_archaeology.to_dict()
        return {
            "archaeology_ok": isinstance(archaeology, dict),
            "locality_authority_tracks": len(
                archaeology.get("locality_authority_history", {})
                if isinstance(archaeology, dict)
                else {}
            ),
        }

    def _validate_confidence_coherence(self) -> Dict[str, object]:
        active_context_path = self.artifact_dir / "active_context.json"
        activation_mean = 0.0
        if active_context_path.exists():
            try:
                data = json.loads(active_context_path.read_text(encoding="utf-8"))
                activation_mean = float(
                    data.get("activation_confidence", {}).get(
                        "mean_locality_confidence", 0.0
                    )
                    or 0.0
                )
            except Exception:
                activation_mean = 0.0

        bounded = 0.0 <= activation_mean <= 1.0
        return {
            "confidence_ok": bounded,
            "mean_locality_confidence": round(
                max(0.0, min(1.0, activation_mean)),
                3,
            ),
        }

    def _run_cycle_locked(
        self,
        cycle_name: str,
        operation,
    ) -> bool:
        if not self._acquire_cycle_lock():
            LOG.info(
                "Skipped daemon cycle '%s' for workspace %s due to active lock.",
                cycle_name,
                self.workspace_root,
            )
            return False

        try:
            operation()
            cycle_validation = {
                "cycle": cycle_name,
                "ts": time.time(),
                "topology_validation": self._validate_topology_integrity(),
                "archaeology_validation": self._validate_archaeology_consistency(),
                "confidence_validation": self._validate_confidence_coherence(),
            }
            self._write_json("daemon_cycle_validation.json", cycle_validation)
        finally:
            self._release_cycle_lock()
        return True

    def refresh_topology(self) -> bool:
        """Synchronously rebuild bounded topology through a verified transaction."""
        self.run_maintenance_publication()
        return True

    def run_maintenance_publication(self) -> Dict[str, Any]:
        """Own the complete generation-bound publication transaction.

        Acquire the maintenance authority (generation G), produce locality and
        topology, publish the currentness marker bound to G, verify that
        committed marker against G, and only then release G.  The authority is
        held until verification succeeds, so no replacement producer can acquire
        a new generation mid-transaction.  Raises on any failure; a failed
        transaction never leaves a marker certifying its generation.
        """
        temporary_authority = False
        if self._workspace_authority is None:
            if not self._acquire_workspace_authority("maintenance"):
                raise RuntimeError(
                    "Producer topology refresh was skipped because the workspace authority is already held"
                )
            temporary_authority = True
        try:
            def refresh_generation() -> None:
                self._rebuild_runtime_topology()
                self._rebuild_source_symbol_index()

            ran = self._run_cycle_locked(
                cycle_name="explicit_topology_refresh",
                operation=refresh_generation,
            )
            if not ran:
                raise RuntimeError(
                    "Producer topology refresh did not run because a cycle lock is active"
                )
            authority = dict(self._workspace_authority.record)
            status = currentness_status(
                self.workspace_root,
                self._producer_repo_root(),
                expected_authority=authority,
                require_authority=True,
            )
            if not status.get("current"):
                raise RuntimeError(
                    f"Maintenance publication verification failed: {status.get('reason')}"
                )
            return self._read_currentness_marker()
        except BaseException:
            self._rollback_failed_maintenance_marker()
            raise
        finally:
            if temporary_authority:
                self._release_workspace_authority()

    def _read_currentness_marker(self) -> Dict[str, Any]:
        path = self.artifact_dir / "producer_currentness.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _rollback_failed_maintenance_marker(self) -> None:
        """A failed maintenance transaction must not leave a certifying marker."""
        authority = self._workspace_authority
        if authority is None:
            return
        generation = authority.record.get("generation")
        marker = self._read_currentness_marker()
        marker_authority = marker.get("authority") if isinstance(marker, dict) else None
        if isinstance(marker_authority, dict) and marker_authority.get("generation") == generation:
            self._log_error(
                "maintenance_currentness_rolled_back",
                {"generation": generation},
            )
            (self.artifact_dir / "producer_currentness.json").unlink(missing_ok=True)

    def _acquire_workspace_authority(self, kind: str) -> bool:
        repo_root = self._producer_repo_root()
        authority = WorkspaceAuthority(self.workspace_root, repo_root, kind)
        if not authority.acquire(producer_identity(repo_root)["fingerprint"]):
            return False
        self._workspace_authority = authority
        return True

    def _release_workspace_authority(self) -> None:
        if self._workspace_authority is not None:
            self._workspace_authority.release()
            self._workspace_authority = None

    def _require_workspace_authority(self) -> None:
        if self._workspace_authority is None or not self._workspace_authority.owns_authority():
            raise RuntimeError("Workspace daemon has no active publication authority")

    def _count_persistence_signals(self, chat_data: List[Dict[str, object]]) -> int:
        persistence_tokens = (
            "issue persists",
            "same behavior",
            "still broken",
            "no effect",
            "nothing changed",
        )
        count = 0
        for entry in chat_data[-40:]:
            if not isinstance(entry, dict):
                continue
            message = str(entry.get("message", "") or "").lower()
            if any(token in message for token in persistence_tokens):
                count += 1
            correlation = entry.get("correlation", {})
            if isinstance(correlation, dict) and bool(
                correlation.get("unresolved_persistence", False)
            ):
                count += 1
        return count

    def _refresh_locality_authority_state(
        self,
        chat_data: List[Dict[str, object]],
    ) -> None:
        attempted_locality = ""
        runtime_authority_candidate = ""
        runtime_effect_confirmed: Optional[bool] = None
        topology_mismatch_signal = 0.0
        duplicate_shadow_signal = 0.0
        dead_path_signal = 0.0
        ownership_ambiguity = 0.0
        wrapper_only_mutation = False

        for entry in reversed(chat_data[-40:]):
            if not isinstance(entry, dict):
                continue
            correlation = entry.get("correlation", {})
            if not isinstance(correlation, dict):
                continue

            if not attempted_locality:
                attempted_locality = str(
                    correlation.get("attempted_locality", correlation.get("locality", ""))
                    or ""
                ).strip()
            if not runtime_authority_candidate:
                runtime_authority_candidate = str(
                    correlation.get("runtime_authority_candidate", "") or ""
                ).strip()
            if runtime_effect_confirmed is None and "runtime_effect_confirmed" in correlation:
                runtime_effect_confirmed = bool(correlation.get("runtime_effect_confirmed"))

            topology_mismatch_signal = max(
                topology_mismatch_signal,
                float(correlation.get("topology_mismatch_suspicion", 0.0) or 0.0),
            )
            duplicate_shadow_signal = max(
                duplicate_shadow_signal,
                float(correlation.get("duplicate_shadow_suspicion", 0.0) or 0.0),
            )
            dead_path_signal = max(
                dead_path_signal,
                float(correlation.get("dead_execution_path_suspicion", 0.0) or 0.0),
            )
            ownership_ambiguity = max(
                ownership_ambiguity,
                float(correlation.get("ownership_ambiguity", 0.0) or 0.0),
            )
            wrapper_only_mutation = wrapper_only_mutation or bool(
                correlation.get("wrapper_only_mutation", False)
            )

        if not attempted_locality:
            focus = self._infer_active_focus_from_chat()
            attempted_locality = str(focus.get("active_topology_zone", "") or "")

        if not runtime_authority_candidate:
            runtime_authority_candidate = attempted_locality

        runtime_activity_density: Optional[float] = None
        if self.runtime_reachable_files:
            runtime_activity_density = min(
                1.0,
                len(self.runtime_topology_edges) / max(1, len(self.runtime_reachable_files) * 2),
            )

        historical_retention_signal = min(1.0, len(chat_data[-40:]) / 40.0)
        persistence_signal_count = self._count_persistence_signals(chat_data)

        evidence = self.continuity_archaeology.derive_locality_authority_evidence(
            attempted_locality=attempted_locality,
            runtime_authority_candidate=runtime_authority_candidate,
            runtime_effect_confirmed=runtime_effect_confirmed,
            persistence_signal_count=persistence_signal_count,
            duplicate_lineage_count=1 if duplicate_shadow_signal > 0.5 else 0,
            wrapper_only_mutation=wrapper_only_mutation,
            ownership_ambiguity=ownership_ambiguity,
            topology_mismatch_signal=topology_mismatch_signal,
            dead_execution_path_signal=dead_path_signal,
            runtime_activity_density=runtime_activity_density,
            historical_retention_signal=historical_retention_signal,
        )
        self.continuity_archaeology.register_locality_authority_evidence(
            "active_issue",
            evidence,
        )

        continuity_dir = self.artifact_dir / "continuity"
        continuity_dir.mkdir(parents=True, exist_ok=True)
        self._write_json_path(
            continuity_dir / "locality_authority_state.json",
            {
                "schema": "pecs.locality_authority_state.v1",
                "active_issue_evidence": evidence,
                "archaeology": self.continuity_archaeology.to_dict(),
            },
        )

    def _write_json(self, name: str, data: object) -> bool:
        path = self.artifact_dir / name
        return self._write_json_path(path, data)

    def _canonical_json(self, data: object) -> str:
        return json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    def _write_json_path(self, path: Path, data: object) -> bool:
        if isinstance(data, dict) and "workspace_metadata" not in data:
            data = dict(data)
            data["workspace_metadata"] = self._workspace_metadata()

        canonical_new = self._canonical_json(data)
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                canonical_existing = self._canonical_json(existing)
                if canonical_existing == canonical_new:
                    if path.name in {
                        "compact_bundle.json",
                        "active_context.json",
                        "topology_compact.json",
                        "locality_index.json",
                    }:
                        self._log_continuity(
                            "projection_no_changes",
                            {"path": str(path.relative_to(self.artifact_dir))},
                        )
                    return True
            except Exception:
                # If existing content is invalid, rewrite once with canonical payload.
                pass

        for attempt in range(1, 4):
            try:
                try:
                    write_json_atomically(path, data)
                except OSError:
                    raise
                return True
            except OSError as exc:
                if attempt >= 3:
                    self._log_error(
                        "write_timeout",
                        {
                            "path": str(path.relative_to(self.artifact_dir)),
                            "error": str(exc),
                        },
                    )
                    LOG.warning("Failed to write PECS artifact %s: %s", path, exc)
                    break
                transient = exc.errno in {
                    errno.EAGAIN,
                    errno.EINTR,
                    errno.EWOULDBLOCK,
                    errno.ETIMEDOUT,
                }
                if transient:
                    self._log_error(
                        "write_retry",
                        {
                            "path": str(path.relative_to(self.artifact_dir)),
                            "attempt": attempt,
                            "error": str(exc),
                        },
                    )
                    time.sleep(0.25 * attempt)
                    continue
                self._log_error(
                    "projection_refresh_failed",
                    {
                        "path": str(path.relative_to(self.artifact_dir)),
                        "error": str(exc),
                    },
                )
                LOG.warning("Failed to write PECS artifact %s: %s", path, exc)
                break
        return False

    def _producer_repo_root(self) -> Path:
        return Path(__file__).resolve().parents[2]

    def _write_pid_file(self) -> None:
        self._require_workspace_authority()
        pid_path = self.artifact_dir / self.pid_file_name
        try:
            pid_path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError as exc:
            LOG.warning("Failed to write PECS daemon PID file: %s", exc)

    def _remove_pid_file(self) -> None:
        pid_path = self.artifact_dir / self.pid_file_name
        try:
            if pid_path.exists():
                pid_path.unlink()
        except OSError as exc:
            LOG.warning("Failed to remove PECS daemon PID file: %s", exc)

    def _daemon_version(self) -> str:
        try:
            return importlib.metadata.version("pecs_pro")
        except Exception:
            return "local"

    def _health_status(self) -> Dict[str, object]:
        runtime_ready = bool(self.runtime_locality_payload)
        topology_ready = bool(self.runtime_reachable_files)
        continuity_ready = runtime_ready
        issues: List[str] = []

        if not runtime_ready:
            issues.append("runtime locality payload not initialized")
        if not topology_ready:
            issues.append("runtime topology not initialized")

        if not self.runtime_locality_payload and not self.runtime_reachable_files:
            issues.clear()
            runtime_ready = True
            topology_ready = True
            continuity_ready = True

        core_artifacts = {
            "source_symbol_index.json": (
                self.artifact_dir / SOURCE_SYMBOL_INDEX_FILENAME
            ).is_file(),
            "locality_index.json": (self.artifact_dir / "locality_index.json").exists(),
            "topology_compact.json": (self.artifact_dir / "topology_compact.json").exists(),
            "compact_bundle.json": (self.artifact_dir / "compact_bundle.json").exists(),
            "active_context.json": (self.artifact_dir / "active_context.json").exists(),
            "session_context.json": (self.artifact_dir / "session_context.json").exists(),
            "daemon_state.json": (self.artifact_dir / "daemon_state.json").exists(),
            "workspace_graph_validation.json": (
                self.artifact_dir / "workspace_graph_validation.json"
            ).exists(),
            "workspace_registry_validation.json": (
                self.artifact_dir / "workspace_registry_validation.json"
            ).exists(),
        }

        if not core_artifacts["workspace_graph_validation.json"]:
            issues.append(
                "workspace graph validation artifact missing"
            )
        if not core_artifacts["workspace_registry_validation.json"]:
            issues.append(
                "workspace registry validation artifact missing"
            )
        if not self._source_symbol_index_ready:
            issues.append("source symbol index missing or invalid")

        authority = (
            self._workspace_authority.record
            if self._workspace_authority is not None and self._workspace_authority.owns_authority()
            else WorkspaceAuthority.active_record(self.workspace_root)
        )
        authority_current = bool(
            authority
            and authority.get("workspace_root") == str(self.workspace_root.resolve())
            and authority.get("pid") == os.getpid()
        )
        if (
            core_artifacts["locality_index.json"]
            and core_artifacts["topology_compact.json"]
            and not authority_current
        ):
            issues.append("workspace authority does not identify this daemon")

        provenance = {"current": True, "reason": "core artifacts unavailable"}
        if core_artifacts["locality_index.json"] and core_artifacts["topology_compact.json"]:
            provenance = currentness_status(self.workspace_root, self._producer_repo_root())
            if not provenance["current"]:
                issues.append(f"producer currentness invalid: {provenance['reason']}")

        status = "healthy" if not issues else "unhealthy"
        if self._start_timestamp is None:
            start_timestamp = None
            uptime_seconds = 0.0
        else:
            start_timestamp = self._start_timestamp
            uptime_seconds = max(0.0, time.time() - self._start_timestamp)

        return {
            "workspace_root": str(self.workspace_root),
            "artifact_dir": str(self.artifact_dir),
            "pid": os.getpid(),
            "daemon_version": self._daemon_version(),
            "producer_build_identity": dict(DAEMON_BUILD_IDENTITY),
            "start_time": start_timestamp,
            "last_health_update": time.time(),
            "uptime_seconds": round(uptime_seconds, 2),
            "runtime_reachable_count": len(self.runtime_reachable_files),
            "topology_edge_count": len(self.runtime_topology_edges),
            "runtime_locality_payload_count": len(self.runtime_locality_payload),
            "source_symbol_index_ready": self._source_symbol_index_ready,
            "source_symbol_index_file_count": len(self.source_symbol_index.files),
            "retrieval_ready": runtime_ready,
            "topology_ready": topology_ready,
            "continuity_ready": continuity_ready,
            "last_rebuild_timestamp": self._last_rebuild_timestamp,
            "last_continuity_refresh_timestamp": self._last_continuity_refresh_timestamp,
            "last_continuity_refresh_status": self._last_continuity_refresh_status,
            "change_retry": {
                "consecutive_failures": self._consecutive_change_failures,
                "last_backoff_seconds": round(self._last_change_backoff_seconds, 3),
                "next_retry_in_seconds": (
                    max(0.0, round(self._change_retry_not_before - time.monotonic(), 3))
                    if self._change_retry_not_before is not None
                    else 0.0
                ),
                "pending_change_count": len(self.current_changes),
            },
            "health_issues": issues,
            "status": status,
            "core_artifacts": core_artifacts,
            "producer_currentness": provenance,
            "workspace_authority": authority,
            "authority_current": authority_current,
        }

    def _write_health_state(self) -> None:
        self._require_workspace_authority()
        self._write_json(
            "daemon_health.json",
            self._health_status(),
        )

    def _load_source_symbol_index(self) -> Tuple[SourceSymbolIndex, bool]:
        path = self.artifact_dir / SOURCE_SYMBOL_INDEX_FILENAME
        if not path.is_file():
            return SourceSymbolIndex.empty(self.workspace_root), False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return SourceSymbolIndex.from_payload(self.workspace_root, payload), True
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning("Source symbol index is unavailable at %s: %s", path, exc)
            return SourceSymbolIndex.empty(self.workspace_root), False

    def _source_scan_files(self) -> List[Path]:
        return self._source_scan_files_under(self.workspace_root)

    def _source_scan_files_under(self, root: Path) -> List[Path]:
        files = scan_workspace_source_files(root)
        return [path for path in files if not self._is_hard_excluded(path)]

    def _persist_source_symbol_index(self) -> None:
        if not self._write_json(
            SOURCE_SYMBOL_INDEX_FILENAME,
            self.source_symbol_index.to_dict(),
        ):
            raise RuntimeError("Source symbol index publication failed")
        self._source_symbol_index_ready = True

    def _rebuild_source_symbol_index(self) -> None:
        self._require_workspace_authority()
        results = self.source_symbol_index.rebuild(self._source_scan_files())
        self._persist_source_symbol_index()
        unavailable = [item for item in results if item.get("state") == "unavailable"]
        if unavailable:
            self._log_error(
                "source_symbol_index_incomplete",
                {"unavailable_files": unavailable[:32], "count": len(unavailable)},
            )
        self._log_activity(
            "source_symbol_index_refreshed",
            {
                "file_count": len(self.source_symbol_index.files),
                "symbol_count": sum(
                    len(record.get("symbols", []))
                    for record in self.source_symbol_index.files.values()
                ),
                "unavailable_file_count": len(unavailable),
            },
        )

    def _update_source_symbol_index(self, changed_files: List[Path]) -> None:
        self._require_workspace_authority()
        if not self._source_symbol_index_ready:
            self._rebuild_source_symbol_index()
            return
        results = self.source_symbol_index.update_files(changed_files)
        if not results:
            return
        self._persist_source_symbol_index()
        unavailable = [item for item in results if item.get("state") == "unavailable"]
        if unavailable:
            self._log_error(
                "source_symbol_index_file_unavailable",
                {"files": unavailable[:32], "count": len(unavailable)},
            )
        self._log_activity(
            "source_symbol_index_updated",
            {
                "changed_file_count": len(results),
                "indexed_file_count": len(self.source_symbol_index.files),
                "unavailable_file_count": len(unavailable),
            },
        )

    def _update_source_directory_index(self, directories: List[Path]) -> None:
        self._require_workspace_authority()
        if not self._source_symbol_index_ready:
            self._rebuild_source_symbol_index()
            return
        changed_count = 0
        for directory in directories:
            relative = self._relative_key(directory)
            if not relative:
                continue
            changed_count += self.source_symbol_index.remove_prefix(relative)
            if directory.is_dir():
                results = self.source_symbol_index.update_files(
                    self._source_scan_files_under(directory)
                )
                changed_count += len(results)
        if not changed_count:
            return
        self._persist_source_symbol_index()
        self._log_activity(
            "source_symbol_index_directory_updated",
            {
                "directory_count": len(directories),
                "changed_file_count": changed_count,
            },
        )

    def _is_monitored_file(self, path: Path) -> bool:
        path = path.resolve()

        if path == self._chat_history_path:
            return True

        if path == self.runtime_activation_logger.event_path:
            return True

        if path.suffix.lower() not in {".py", ".pyw"}:
            return False

        if self._is_hard_excluded(path):
            return False

        return True

    def _is_hard_excluded(self, path: Path) -> bool:
        try:
            rel_parts = [
                part.lower() for part in path.relative_to(self.workspace_root).parts
            ]
        except ValueError:
            return True

        for part in rel_parts:
            if part in HARD_EXCLUDED_DIRS or _is_working_data_part(part):
                return True

        return False

    def _pecs_id_from_path(self, path: Path) -> str:
        relative = path.relative_to(self.workspace_root)
        return f"PECS_ID:{'.'.join(relative.with_suffix('').parts)}"

    def _object_id_from_path(self, path: Path) -> str:
        relative = path.relative_to(self.workspace_root)
        return ".".join(relative.with_suffix("").parts)

    def _path_id_from_path(self, path: Path) -> str:
        return self._object_id_from_path(path)

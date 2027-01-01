"""Workspace-scoped daemon authority and conservative legacy discovery.

The lock is deliberately held for the lifetime of a daemon or maintenance
operation.  The adjacent JSON document is identity metadata, not the mutex.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from pecs_pro.secure_fs import (
    ManagedArtifactReadError,
    managed_artifact_max_bytes,
    open_workspace_artifact,
    read_workspace_artifact,
)


def canonical_workspace(workspace_root: Path) -> Path:
    return workspace_root.expanduser().resolve()


def process_start_identity(pid: int) -> Optional[str]:
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            handle = ctypes.windll.kernel32.OpenProcess(0x0400, False, pid)
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_time = wintypes.FILETIME()
                kernel = wintypes.FILETIME()
                user = wintypes.FILETIME()
                if not ctypes.windll.kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel), ctypes.byref(user)):
                    return None
                return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], text=True, capture_output=True, check=False)
        value = result.stdout.strip()
        if value:
            return value
        return f"self:{pid}" if pid == os.getpid() else None
    except Exception:
        return f"self:{pid}" if pid == os.getpid() else None


def process_is_same(pid: int, start_identity: Optional[str]) -> bool:
    return bool(start_identity and process_start_identity(pid) == start_identity)


def authority_lock_is_held(workspace_root: Path) -> bool:
    """Probe the authority lock without creating or writing workspace files.

    On POSIX, an existing lock can be probed through a read-only descriptor. On
    Windows the legacy byte-range lock API may require write access, so defer to
    the caller's process-start identity check instead of opening the lock for
    mutation.
    """
    workspace = canonical_workspace(workspace_root)
    if os.name == "nt":
        # The Windows liveness path uses the matching process-start identity;
        # do not open the byte-range lock with write access for a read-only probe.
        return False
    try:
        with open_workspace_artifact(
            workspace, ".pecs/daemon.authority.lock"
        ) as (handle, _metadata):
            try:
                WorkspaceAuthority._lock_nonblocking(handle)
            except BlockingIOError:
                return True
            except OSError:
                return False
            else:
                WorkspaceAuthority._unlock(handle)
                return False
    except ManagedArtifactReadError:
        # An unavailable probe is not evidence that the authority is held.
        # authoritative_daemon_status falls back to the process-start identity.
        return False


def authoritative_daemon_status(workspace_root: Path, health: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate the one authoritative daemon identity for public status.

    The PID file is intentionally not considered here.  It is a legacy launch
    compatibility record and cannot override a live lease whose process and
    health publication identify the same generation.
    """
    workspace = canonical_workspace(workspace_root)
    authority = WorkspaceAuthority.active_record(workspace)
    if not authority:
        return {"authority_present": False, "running": False, "reason": "no workspace authority lease"}

    pid = authority.get("pid")
    start = authority.get("process_start_identity")
    if not isinstance(pid, int):
        return {"authority_present": True, "running": False, "authority": authority,
                "reason": "authority process identity is not live"}
    if authority.get("workspace_root") != str(workspace):
        return {"authority_present": True, "running": False, "authority": authority,
                "reason": "authority belongs to a different workspace"}
    lock_held = authority.get("kind") == "daemon" and authority_lock_is_held(workspace)
    if lock_held:
        running = True
    else:
        running = process_is_same(pid, start)
    if not running:
        return {"authority_present": True, "running": False, "authority": authority,
                "reason": "authority process identity is not live"}

    health = health if isinstance(health, dict) else {}
    health_authority = health.get("workspace_authority")
    health_time = health.get("last_health_update")
    acquired_ns = authority.get("acquired_at_ns")
    health_current = bool(
        health.get("status") == "healthy"
        and health.get("workspace_root") == str(workspace)
        and health.get("pid") == pid
        and health.get("authority_current") is True
        and isinstance(health_authority, dict)
        and all(health_authority.get(key) == authority.get(key)
                for key in ("lease_id", "generation", "workspace_root", "pid", "process_start_identity"))
        and health.get("producer_currentness", {}).get("current") is True
        and isinstance(health_time, (int, float))
        and isinstance(acquired_ns, int)
        and int(health_time * 1_000_000_000) >= acquired_ns
    )
    if not health_current:
        return {"authority_present": True, "running": False, "authority": authority,
                "reason": "health does not certify the active authority generation"}
    return {"authority_present": True, "running": True, "authority": authority,
            "pid": pid,
            "reason": (
                "verified authority lock and matching health generation"
                if lock_held else
                "verified authority, process identity, and health generation"
            )}


@dataclass(frozen=True)
class WorkspaceProcess:
    pid: int
    start_identity: str
    command: str


def discover_workspace_daemons(workspace_root: Path) -> List[WorkspaceProcess]:
    """Find only positively identified PECS daemon commands for this workspace."""
    workspace = canonical_workspace(workspace_root)
    if os.name == "nt":
        return _discover_windows(workspace)
    try:
        result = subprocess.run(["ps", "-ax", "-o", "pid=,command="], text=True, capture_output=True, check=False)
    except Exception:
        return []
    found: List[WorkspaceProcess] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw_pid, command = line.split(None, 1)
            pid = int(raw_pid)
        except (ValueError, IndexError):
            continue
        if pid == os.getpid() or not _is_daemon_command_for_workspace(command, workspace):
            continue
        start = process_start_identity(pid)
        if start:
            found.append(WorkspaceProcess(pid, start, command))
    return found


def _discover_windows(workspace: Path) -> List[WorkspaceProcess]:
    # CIM is available on supported Windows PowerShell versions.  Errors are
    # fail-closed: an upgrade will not claim an empty inventory on ambiguity.
    command = "Get-CimInstance Win32_Process | Select-Object ProcessId,CreationDate,CommandLine | ConvertTo-Json -Compress"
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-Command", command], text=True, capture_output=True, check=False)
        payload = json.loads(result.stdout or "[]")
    except Exception:
        return []
    rows = payload if isinstance(payload, list) else [payload]
    found: List[WorkspaceProcess] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = int(row.get("ProcessId", 0) or 0)
        command_line = str(row.get("CommandLine", "") or "")
        if pid and _is_daemon_command_for_workspace(command_line, workspace):
            start = process_start_identity(pid)
            if start:
                found.append(WorkspaceProcess(pid, start, command_line))
    return found


def _is_daemon_command_for_workspace(command: str, workspace: Path) -> bool:
    """True only when *command* is a PECS daemon **for** *workspace*.

    Workspace identity comes from the daemon's workspace argument, never from an
    arbitrary substring of the command line.  The executable/install path is not
    the workspace: a daemon for workspace A must not match workspace B merely
    because the PECS executable itself resides under B.  Every supported launcher
    (``pecs-pro-daemon <ws>``, ``python -m run_pecs_daemon <ws>``,
    ``run_pecs_daemon.sh <ws>``, the PowerShell/cmd wrappers) passes the workspace
    as the sole trailing positional argument.
    """
    if "pecs-pro-daemon" not in command and "run_pecs_daemon" not in command:
        return False

    workspace_str = str(workspace)
    command = command.strip()
    if not command:
        return False

    try:
        tokens = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        tokens = command.split()

    # Exact argument identity, never argv[0] (the interpreter/launcher/executable).
    for token in tokens[1:]:
        if token.startswith("-"):
            continue
        try:
            if Path(token.strip("\"'")).expanduser().resolve() == workspace:
                return True
        except OSError:
            continue

    # `ps` renders an unquoted command line, so a workspace path containing
    # spaces is split across tokens.  The workspace is the trailing argument for
    # every supported launcher; require a token boundary so prefix/suffix names
    # cannot cross-match.
    if command == workspace_str:
        return True
    for separator in (" ", "\t"):
        if command.endswith(separator + workspace_str):
            return True
    if command.endswith(f'"{workspace_str}"') or command.endswith(f"'{workspace_str}'"):
        return True
    return False


class WorkspaceAuthority:
    """Held OS lock and its identity record for one canonical workspace."""

    def __init__(self, workspace_root: Path, install_root: Path, kind: str) -> None:
        self.workspace_root = canonical_workspace(workspace_root)
        self.install_root = install_root.resolve()
        self.kind = kind
        self.artifact_dir = self.workspace_root / ".pecs"
        self.lock_path = self.artifact_dir / "daemon.authority.lock"
        self.record_path = self.artifact_dir / "daemon_authority.json"
        self._handle = None
        self.record: Dict[str, Any] = {}

    def acquire(self, producer_fingerprint: str = "") -> bool:
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        handle = self.lock_path.open("a+b", buffering=0)
        try:
            self._lock_nonblocking(handle)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        self.record = {
            "schema": "pecs.workspace_authority.v1",
            "lease_id": secrets.token_hex(16),
            "generation": time.time_ns(),
            "kind": self.kind,
            "workspace_root": str(self.workspace_root),
            "pid": os.getpid(),
            "process_start_identity": process_start_identity(os.getpid()),
            "install_root": str(self.install_root),
            "producer_fingerprint": producer_fingerprint,
            "acquired_at_ns": time.time_ns(),
        }
        _atomic_json(self.record_path, self.record)
        return True

    def owns_authority(self) -> bool:
        return bool(self._handle and process_is_same(os.getpid(), self.record.get("process_start_identity")))

    def release(self) -> None:
        if not self._handle:
            return
        try:
            current = _read_workspace_json(self.workspace_root, ".pecs/daemon_authority.json")
            if current.get("lease_id") == self.record.get("lease_id"):
                self.record_path.unlink(missing_ok=True)
            self._unlock(self._handle)
        finally:
            self._handle.close()
            self._handle = None

    @staticmethod
    def active_record(workspace_root: Path) -> Dict[str, Any]:
        return _read_workspace_json(canonical_workspace(workspace_root), ".pecs/daemon_authority.json")

    @staticmethod
    def _lock_nonblocking(handle) -> None:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(b"0")
            # The initial read advances even when the lock file already exists.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(handle) -> None:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def terminate_workspace_daemons(workspace_root: Path, timeout_seconds: float = 10.0) -> List[WorkspaceProcess]:
    """Terminate only positively identified same-workspace PECS daemons."""
    targets = discover_workspace_daemons(workspace_root)
    for target in targets:
        if process_is_same(target.pid, target.start_identity):
            try:
                os.kill(target.pid, signal.SIGTERM)
            except OSError:
                pass
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        remaining = [item for item in targets if process_is_same(item.pid, item.start_identity)]
        if not remaining:
            return targets
        time.sleep(0.1)
    remaining = [item for item in targets if process_is_same(item.pid, item.start_identity)]
    if remaining:
        raise RuntimeError("Confirmed workspace daemon(s) did not terminate: " + ", ".join(str(item.pid) for item in remaining))
    return targets


def _read_workspace_json(workspace_root: Path, relative_path: str) -> Dict[str, Any]:
    try:
        raw, _metadata = read_workspace_artifact(
            workspace_root, relative_path,
            max_bytes=managed_artifact_max_bytes(relative_path),
        )
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else {}
    except (ManagedArtifactReadError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _atomic_json(path: Path, payload: Dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)

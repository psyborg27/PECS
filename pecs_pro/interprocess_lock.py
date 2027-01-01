"""Bounded advisory inter-process lock for PECS read-modify-write stores.

The mechanism mirrors the advisory lock already used by the forensic
consultation logger (``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows),
but bounds the wait so a stuck writer cannot block a consultation or history
append indefinitely. The lock is released by the operating system when the
process exits, so an interrupted writer cannot leave a permanent lock.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

from pecs_pro.secure_fs import ensure_private_dir, private_open

DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0
_POLL_INTERVAL_SECONDS = 0.05


class LockTimeoutError(TimeoutError):
    """Raised when an advisory lock could not be acquired within the bound."""


class AdvisoryFileLock:
    """Inter-process advisory lock guarding one read-modify-write store."""

    def __init__(
        self,
        path: Path,
        timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self._lock_path = Path(path)
        self._timeout = float(timeout)
        self._handle: Optional[object] = None

    def __enter__(self) -> "AdvisoryFileLock":
        ensure_private_dir(self._lock_path.parent)
        deadline = time.monotonic() + self._timeout
        handle = private_open(self._lock_path, "a") if os.name != "nt" else self._lock_path.open("a+")
        while True:
            try:
                self._try_lock(handle)
                self._handle = handle
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise LockTimeoutError(
                        f"Timed out acquiring PECS lock: {self._lock_path}"
                    )
                time.sleep(_POLL_INTERVAL_SECONDS)

    def __exit__(self, *exc_info: object) -> None:
        handle = self._handle
        if handle is None:
            return
        try:
            self._unlock(handle)
        except Exception:
            pass
        finally:
            try:
                handle.close()
            except OSError:
                pass
            self._handle = None

    @staticmethod
    def _try_lock(handle: object) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(handle: object) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def history_lock(workspace_root: Path, timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS) -> AdvisoryFileLock:
    """Return the shared lock for a workspace conversation-history store."""
    path = Path(workspace_root).resolve() / ".pecs" / "ai_chat_history.json.lock"
    return AdvisoryFileLock(path, timeout=timeout)

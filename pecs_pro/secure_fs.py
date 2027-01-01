"""Creation-time permissions for sensitive PECS-managed files and directories.

PECS stores confidential engineering context (conversation history, continuity
state, forensic diagnostics, telemetry) under the workspace. Those stores must
not inherit a permissive process umask.

These helpers apply a restrictive mode *at creation*. They never migrate the
permissions of an existing file or directory: production artifacts created by an
earlier revision are left exactly as they are.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import IO, Optional

SENSITIVE_DIR_MODE = 0o700
SENSITIVE_FILE_MODE = 0o600


def ensure_private_dir(path: Path) -> Path:
    """Create *path* (and missing parents) as 0700 when it does not exist.

    An existing directory keeps its current mode; only new directories receive
    the restrictive baseline.
    """
    path = Path(path)
    path.mkdir(mode=SENSITIVE_DIR_MODE, parents=True, exist_ok=True)
    return path


def private_open(
    path: Path,
    mode: str = "a",
    encoding: Optional[str] = "utf-8",
) -> IO:
    """Open a sensitive file, creating it 0600 without a permissive window.

    The descriptor is created with ``O_CREAT`` and mode 0600 so the file is
    never briefly world-readable before a later ``chmod``. An existing file
    keeps its current mode.
    """
    path = Path(path)
    if mode not in {"a", "w", "a+"}:
        raise ValueError("private_open supports 'a', 'a+' or 'w'")
    access = os.O_RDWR if mode == "a+" else os.O_WRONLY
    flags = access | os.O_CREAT
    if mode in {"a", "a+"}:
        flags |= os.O_APPEND
    else:
        flags |= os.O_TRUNC
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    descriptor = os.open(path, flags, SENSITIVE_FILE_MODE)
    return os.fdopen(descriptor, mode, encoding=encoding)


def restrict_new_file(path: Path) -> None:
    """Apply the sensitive file baseline to a file PECS has just created."""
    try:
        os.chmod(Path(path), SENSITIVE_FILE_MODE)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Durably replace a text file, preserving an existing file's mode.

    New files are created 0600 by ``mkstemp``; an existing destination keeps its
    current mode so a rewrite never silently changes permissions.
    """
    path = Path(path)
    ensure_private_dir(path.parent)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class ManagedArtifactReadError(OSError):
    """A workspace artifact could not be read within its pinned safe boundary."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _artifact_parts(relative_path: str) -> tuple[str, ...]:
    """Validate a fixed, workspace-relative `.pecs` artifact path."""
    from pathlib import PurePosixPath

    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise ManagedArtifactReadError("invalid_relative_path")
    value = relative_path.replace("\\", "/")
    parsed = PurePosixPath(value)
    parts = parsed.parts
    if (
        parsed.is_absolute()
        or not parts
        or parts[0] != ".pecs"
        or any(part in {"", ".", ".."} or ":" in part for part in parts)
    ):
        raise ManagedArtifactReadError("invalid_relative_path")
    return tuple(parts)


def _open_posix_artifact(root: Path, parts: tuple[str, ...]):
    import stat

    if not hasattr(os, "O_NOFOLLOW") or not os.supports_dir_fd or os.open not in os.supports_dir_fd:
        raise ManagedArtifactReadError("no_follow_open_unavailable")
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    if not directory_flag:
        raise ManagedArtifactReadError("directory_open_unavailable")
    flags_base = getattr(os, "O_CLOEXEC", 0)
    handles = []
    try:
        current = os.open(root, os.O_RDONLY | directory_flag | os.O_NOFOLLOW | flags_base)
        handles.append(current)
        root_stat = os.fstat(current)
        if not stat.S_ISDIR(root_stat.st_mode):
            raise ManagedArtifactReadError("workspace_root_not_directory")
        for component in parts[:-1]:
            current = os.open(
                component,
                os.O_RDONLY | directory_flag | os.O_NOFOLLOW | flags_base,
                dir_fd=current,
            )
            handles.append(current)
            if not stat.S_ISDIR(os.fstat(current).st_mode):
                raise ManagedArtifactReadError("artifact_parent_not_directory")
        leaf = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | flags_base,
            dir_fd=current,
        )
        handles.append(leaf)
        before = os.fstat(leaf)
        if not stat.S_ISREG(before.st_mode):
            raise ManagedArtifactReadError("artifact_not_regular_file")
        if before.st_nlink != 1:
            raise ManagedArtifactReadError("artifact_has_multiple_links")
        return leaf, handles, before
    except ManagedArtifactReadError:
        for handle in reversed(handles):
            try:
                os.close(handle)
            except OSError:
                pass
        raise
    except FileNotFoundError as exc:
        for handle in reversed(handles):
            try:
                os.close(handle)
            except OSError:
                pass
        raise ManagedArtifactReadError("artifact_missing") from exc
    except OSError as exc:
        for handle in reversed(handles):
            try:
                os.close(handle)
            except OSError:
                pass
        raise ManagedArtifactReadError("artifact_unavailable_or_unsafe") from exc


def _close_posix_handles(handles) -> None:
    for handle in reversed(handles):
        try:
            os.close(handle)
        except OSError:
            pass


def _read_posix_artifact(root: Path, parts: tuple[str, ...], max_bytes: int):
    leaf, handles, before = _open_posix_artifact(root, parts)
    try:
        if before.st_size > max_bytes:
            raise ManagedArtifactReadError("artifact_too_large")
        chunks = []
        total = 0
        while total <= max_bytes:
            block = os.read(leaf, min(1024 * 1024, max_bytes + 1 - total))
            if not block:
                break
            chunks.append(block)
            total += len(block)
        if total > max_bytes:
            raise ManagedArtifactReadError("artifact_too_large")
        after = os.fstat(leaf)
        identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_nlink)
        identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink)
        if identity_before != identity_after:
            raise ManagedArtifactReadError("artifact_changed_during_read")
        return b"".join(chunks), after
    finally:
        _close_posix_handles(handles)


from contextlib import contextmanager


@contextmanager
def open_workspace_artifact(workspace_root: Path, relative_path: str):
    """Yield a no-follow POSIX binary stream and metadata for lock probes.

    This narrow context-manager API exists for callers that must operate on the
    validated descriptor itself (for example, a read-only advisory-lock probe).
    Windows callers should use `read_workspace_artifact`; no lock probe there
    requires opening this artifact for mutation.
    """
    if os.name == "nt":
        raise ManagedArtifactReadError("descriptor_stream_unavailable")
    parts = _artifact_parts(relative_path)
    try:
        root = Path(workspace_root).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ManagedArtifactReadError("workspace_root_unavailable") from exc
    descriptor, handles, metadata = _open_posix_artifact(root, parts)
    stream = os.fdopen(descriptor, "rb", closefd=False)
    try:
        yield stream, metadata
    finally:
        stream.close()
        _close_posix_handles(handles)


def _read_windows_artifact(root: Path, parts: tuple[str, ...], max_bytes: int):
    """Read through pinned Win32 handles and reject every reparse component."""
    import ctypes
    import msvcrt
    import ntpath
    from ctypes import wintypes
    import stat

    GENERIC_READ = 0x80000000
    FILE_READ_ATTRIBUTES = 0x0080
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    FILE_NAME_NORMALIZED = 0x0
    VOLUME_NAME_DOS = 0x0
    FileStandardInfo = 1
    FileAttributeTagInfo = 9

    class _StandardInfo(ctypes.Structure):
        _fields_ = [
            ("AllocationSize", ctypes.c_longlong),
            ("EndOfFile", ctypes.c_longlong),
            ("NumberOfLinks", wintypes.DWORD),
            ("DeletePending", wintypes.BOOLEAN),
            ("Directory", wintypes.BOOLEAN),
        ]

    class _AttributeTagInfo(ctypes.Structure):
        _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
    ]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    invalid = ctypes.c_void_p(-1).value
    handles = []

    def open_component(path: Path, is_directory: bool):
        flags = FILE_FLAG_OPEN_REPARSE_POINT
        if is_directory:
            flags |= FILE_FLAG_BACKUP_SEMANTICS
        access = FILE_READ_ATTRIBUTES if is_directory else (GENERIC_READ | FILE_READ_ATTRIBUTES)
        handle = kernel.CreateFileW(
            str(path), access, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
            OPEN_EXISTING, flags, None,
        )
        raw = handle if isinstance(handle, int) else handle.value
        if raw in (None, invalid):
            raise ManagedArtifactReadError("artifact_unavailable_or_unsafe")
        handles.append(handle)
        attrs = _AttributeTagInfo()
        if not kernel.GetFileInformationByHandleEx(
            handle, FileAttributeTagInfo, ctypes.byref(attrs), ctypes.sizeof(attrs)
        ):
            raise ManagedArtifactReadError("artifact_metadata_unavailable")
        if attrs.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise ManagedArtifactReadError("artifact_reparse_point")
        is_dir = bool(attrs.FileAttributes & FILE_ATTRIBUTE_DIRECTORY)
        if is_dir != is_directory:
            raise ManagedArtifactReadError("artifact_component_type_mismatch")
        return handle

    def final_handle_path(handle):
        needed = kernel.GetFinalPathNameByHandleW(handle, None, 0, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS)
        if not needed:
            raise ManagedArtifactReadError("artifact_path_unavailable")
        buffer = ctypes.create_unicode_buffer(needed + 1)
        written = kernel.GetFinalPathNameByHandleW(
            handle, buffer, len(buffer), FILE_NAME_NORMALIZED | VOLUME_NAME_DOS
        )
        if not written or written >= len(buffer):
            raise ManagedArtifactReadError("artifact_path_unavailable")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return ntpath.normcase(ntpath.normpath(value))

    try:
        expected_root = ntpath.normcase(ntpath.normpath(str(root)))
        current = root
        root_handle = open_component(current, True)
        if final_handle_path(root_handle) != expected_root:
            raise ManagedArtifactReadError("workspace_root_handle_mismatch")
        for component in parts[:-1]:
            current = current / component
            open_component(current, True)
        current = current / parts[-1]
        leaf = open_component(current, False)
        actual_path = final_handle_path(leaf)
        try:
            if ntpath.commonpath((expected_root, actual_path)) != expected_root or actual_path == expected_root:
                raise ManagedArtifactReadError("artifact_outside_workspace")
        except ValueError as exc:
            raise ManagedArtifactReadError("artifact_outside_workspace") from exc
        info = _StandardInfo()
        if not kernel.GetFileInformationByHandleEx(
            leaf, FileStandardInfo, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise ManagedArtifactReadError("artifact_metadata_unavailable")
        if info.Directory or info.NumberOfLinks != 1:
            raise ManagedArtifactReadError("artifact_not_single_link_regular_file")
        if info.EndOfFile > max_bytes:
            raise ManagedArtifactReadError("artifact_too_large")
        raw = leaf if isinstance(leaf, int) else leaf.value
        descriptor = msvcrt.open_osfhandle(raw, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        handles.remove(leaf)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            data = stream.read(max_bytes + 1)
            after = os.fstat(stream.fileno())
        if len(data) > max_bytes:
            raise ManagedArtifactReadError("artifact_too_large")
        if not stat.S_ISREG(after.st_mode) or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise ManagedArtifactReadError("artifact_changed_during_read")
        return data, after
    except ManagedArtifactReadError:
        raise
    except OSError as exc:
        raise ManagedArtifactReadError("artifact_unavailable_or_unsafe") from exc
    finally:
        for handle in reversed(handles):
            try:
                kernel.CloseHandle(handle)
            except Exception:
                pass


def read_workspace_artifact(
    workspace_root: Path,
    relative_path: str,
    *,
    max_bytes: int,
):
    """Read a bounded regular file under `.pecs` without following links.

    Returns the bytes and metadata obtained from the same descriptor. The
    workspace root is the caller-pinned authority; the relative artifact path
    must be a fixed `.pecs/...` path.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    parts = _artifact_parts(relative_path)
    try:
        root = Path(workspace_root).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ManagedArtifactReadError("workspace_root_unavailable") from exc
    if os.name == "nt":
        return _read_windows_artifact(root, parts, max_bytes)
    return _read_posix_artifact(root, parts, max_bytes)


def managed_artifact_max_bytes(relative_path: str) -> int:
    """Return an artifact-specific read ceiling, in bytes."""
    parts = _artifact_parts(relative_path)
    name = parts[-1].casefold()
    if name in {"ai_chat_history.json", "conversation_history_index.json"}:
        return 128 * 1024 * 1024
    if name in {
        "source_symbol_index.json", "workspace_graph.json", "topology_compact.json",
        "locality_index.json", "workspace_registry.json",
    }:
        return 256 * 1024 * 1024
    if name == "edit_journal.jsonl":
        return 128 * 1024 * 1024
    return 16 * 1024 * 1024

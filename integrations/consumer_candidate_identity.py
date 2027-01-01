"""Exact alias matching between compact display candidates and retained selectors."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

_HASH = re.compile(r"^[0-9a-fA-F]{64}$")


def _line_range(value: Any) -> Optional[tuple[int, int]]:
    if not isinstance(value, dict):
        return None
    start, end = value.get("start"), value.get("end")
    if (isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, int) or not isinstance(end, int)
            or start < 1 or end < start):
        return None
    return start, end


def _relative_path(path: Any, root: Any) -> Optional[str]:
    if not isinstance(path, str) or not path or not isinstance(root, (str, Path)) or not root:
        return None
    try:
        root_path = Path(root).expanduser().resolve(strict=True)
        path_obj = Path(path).expanduser()
        resolved = path_obj.resolve(strict=True) if path_obj.is_absolute() else (root_path / path_obj).resolve(strict=True)
        relative = resolved.relative_to(root_path).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    if relative in {"", "."} or relative.startswith("../"):
        return None
    return relative


def _manifest_identity(row: Any, root: Any) -> Optional[tuple]:
    if not isinstance(row, dict):
        return None
    workspace = row.get("workspace_root")
    try:
        workspace = str(Path(workspace).expanduser().resolve(strict=True))
        expected_root = str(Path(root).expanduser().resolve(strict=True))
    except (TypeError, OSError, RuntimeError, ValueError):
        return None
    if workspace != expected_root:
        return None
    relative = _relative_path(row.get("file"), root)
    digest = row.get("source_sha256")
    lines = _line_range(row.get("line_range"))
    probable_class = row.get("probable_class") or ""
    probable_method = row.get("probable_method") or ""
    if (relative is None or not isinstance(digest, str) or not _HASH.fullmatch(digest)
            or lines is None or not isinstance(probable_class, str)
            or not isinstance(probable_method, str) or not probable_method):
        return None
    return workspace, relative, digest.lower(), lines, probable_class, probable_method


def exact_candidate_selectors(display_row: Any, manifest: Iterable[Any], workspace_root: Any) -> Dict[str, Any]:
    """Return retained selectors only when every displayed identity axis matches."""
    unavailable = {"state": "unavailable", "reason": "no_exact_retained_candidate_identity"}
    if not isinstance(display_row, dict):
        return unavailable
    source = display_row.get("source")
    if not isinstance(source, dict):
        return unavailable
    relative = _relative_path(source.get("absolute_path"), workspace_root)
    digest = source.get("sha256")
    lines = _line_range(source.get("range"))
    symbol = display_row.get("symbol")
    if (relative is None or not isinstance(digest, str) or not _HASH.fullmatch(digest)
            or lines is None or not isinstance(symbol, str) or not symbol):
        return unavailable
    try:
        root = str(Path(workspace_root).expanduser().resolve(strict=True))
    except (TypeError, OSError, RuntimeError, ValueError):
        return unavailable
    matches = []
    visible_id = display_row.get("candidate_id")
    rows = manifest if isinstance(manifest, (list, tuple)) else ()
    for row in rows:
        identity = _manifest_identity(row, root)
        if identity is None:
            continue
        _workspace, row_path, row_hash, row_lines, probable_class, probable_method = identity
        qualified = f"{probable_class}.{probable_method}" if probable_class else probable_method
        row_aliases = row.get("candidate_aliases", []) if isinstance(row, dict) else []
        exact_graph_alias = (
            isinstance(visible_id, str) and visible_id
            and isinstance(row_aliases, list) and visible_id in row_aliases
        )
        if (row_path == relative and row_hash == digest.lower() and row_lines == lines
                and (qualified == symbol or exact_graph_alias)):
            selector = row.get("candidate_id") if isinstance(row, dict) else None
            if isinstance(selector, str) and selector:
                matches.append(selector)
    aliases = sorted(set(matches))
    if not aliases:
        return unavailable
    selector_id = visible_id if isinstance(visible_id, str) and visible_id in aliases else aliases[0]
    return {"state": "available_exact", "selector_id": selector_id, "aliases": aliases}

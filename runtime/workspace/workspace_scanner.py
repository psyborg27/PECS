from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Set


SUPPORTED_SOURCE_SUFFIXES = {
    ".py",
    ".pyw",
}

SOURCE_SCAN_EXCLUDED_DIRS = frozenset({
    ".pecs", "backup scripts", "backups", "archive", "archived", "old",
    "tmp", ".tmp", "temp", "__pycache__", ".git", "venv", "env", "node_modules",
    "dist", "build", ".commandcode", ".continue", ".codex", ".cursor",
    ".kimi", ".vscode", ".venv", ".idea", ".mypy_cache",
    ".pytest_cache", ".ruff_cache",
})
SOURCE_SCAN_EXCLUDED_PREFIXES = frozenset({".tmp_", ".tmp-"})


def scan_workspace_source_files(workspace_root: Path) -> List[Path]:
    """Return contained Python sources using the daemon's source-scan exclusions."""
    return WorkspaceScanner(workspace_root).scan(
        excluded_directory_names=set(SOURCE_SCAN_EXCLUDED_DIRS),
        excluded_directory_prefixes=set(SOURCE_SCAN_EXCLUDED_PREFIXES),
    )


@dataclass
class WorkspaceScanner:
    """
    Deterministic workspace topology scanner.

    Performs stable source discovery for runtime-topology
    reconstruction.
    """

    workspace_root: Path

    discovered_files: List[Path] = field(default_factory=list)

    def scan(
        self,
        excluded_directory_names: Optional[Set[str]] = None,
        excluded_directory_prefixes: Optional[Set[str]] = None,
    ) -> List[Path]:
        """Discover workspace Python sources without following symlinks out.

        A symlinked file or directory inside the workspace must never cause a
        read outside the authorized root. In-workspace symlinks remain valid,
        but aliases of the same real file are indexed once.
        """
        self.discovered_files.clear()
        root = self.workspace_root.resolve()
        excluded = {str(name).lower() for name in (excluded_directory_names or set())}
        excluded_prefixes = {
            str(prefix).lower()
            for prefix in (excluded_directory_prefixes or set())
            if str(prefix)
        }
        # Map each real file to one representative path, preferring the real
        # (non-symlink) spelling so aliases never duplicate a source.
        chosen: dict = {}

        for directory, directory_names, file_names in os.walk(
            root, topdown=True, followlinks=False
        ):
            if "pyvenv.cfg" in file_names:
                directory_names[:] = []
                continue
            directory_names[:] = sorted(
                name for name in directory_names
                # macOS application bundles are generated deployment copies.
                if name.lower() not in excluded
                and not name.lower().endswith(".app")
                and not any(name.lower().startswith(prefix) for prefix in excluded_prefixes)
            )
            for name in sorted(file_names):
                path = Path(directory) / name
                if path.suffix.lower() not in SUPPORTED_SOURCE_SUFFIXES:
                    continue
                if not path.is_file():
                    continue

                try:
                    resolved = path.resolve()
                    resolved.relative_to(root)
                except (OSError, RuntimeError, ValueError):
                    continue

                current = chosen.get(resolved)
                if current is None or (current.is_symlink() and not path.is_symlink()):
                    chosen[resolved] = path

        self.discovered_files = sorted(chosen.values())

        return list(self.discovered_files)

    def iter_files(self) -> Iterable[Path]:
        yield from self.discovered_files

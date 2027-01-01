"""Non-destructive project configuration for PECS's common stdio MCP server."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Dict, Iterable, Optional
import uuid

from pecs_pro.secure_fs import ensure_private_dir, restrict_new_file

CLIENTS = ("codex", "claude", "vscode", "cursor", "continue", "commandcode")

# A client is only "applicable" in a workspace if its integration marker exists.
CLIENT_MARKERS = {
    "commandcode": ".commandcode",
    "claude": ".mcp.json",
    "codex": ".codex",
    "cursor": ".cursor",
    "vscode": ".vscode",
    "continue": ".continue",
}

# Explicit, non-fatal registration outcomes.  FAILED (the PECS MCP server /
# interpreter / registration could not be resolved) must never be silently hidden
# or downgraded to SKIPPED.
STATUS_CONFIGURED = "CONFIGURED"
STATUS_SKIPPED = "SKIPPED"
STATUS_CONFLICT_PRESERVED = "CONFLICT_PRESERVED"
STATUS_FAILED = "FAILED"


def configurations(
    workspace: Path,
    python: str,
    clients: Iterable[str] = CLIENTS,
    service_root: Optional[Path] = None,
) -> Dict[str, str]:
    """Render documented client formats; never embed shell-quoted command strings."""
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise ValueError("workspace must be an existing directory")
    service = Path(service_root).expanduser().resolve() if service_root is not None else workspace
    if not service.is_dir():
        raise ValueError("MCP service root must be an existing directory")
    try:
        workspace.relative_to(service)
    except ValueError as exc:
        raise ValueError("MCP service root must be the workspace or an ancestor") from exc
    # Do not resolve the interpreter symlink: that loses virtualenv identity.
    executable = os.path.abspath(os.path.expanduser(python))
    if not Path(executable).is_file():
        raise ValueError("python must name an existing interpreter")
    args = ["-B", "-m", "integrations.pecs_mcp_server", str(service)]
    server = {"type": "stdio", "command": executable, "args": args}
    paths = {"claude": ".mcp.json", "commandcode": ".mcp.json", "vscode": ".vscode/mcp.json",
             "cursor": ".cursor/mcp.json", "continue": ".continue/mcpServers/pecs.json"}
    result = {}
    for client in clients:
        if client not in CLIENTS:
            raise ValueError(f"Unknown client: {client}")
        if client == "codex":
            result[".codex/config.toml"] = (
                '# BEGIN PECS MCP\n[mcp_servers.pecs]\ncommand = ' + json.dumps(executable, ensure_ascii=False)
                + '\nargs = ' + json.dumps(args, ensure_ascii=False) + '\n# END PECS MCP\n'
            )
        else:
            key = "servers" if client == "vscode" else "mcpServers"
            result[paths[client]] = json.dumps({key: {"pecs": server}}, indent=2, ensure_ascii=False) + '\n'
    return result


def prepare_updates(
    workspace: Path,
    configs: Dict[str, str],
    allow_service_root_change: bool = False,
) -> Dict[Path, tuple]:
    """Validate the entire merge before writing anything; conflicts are explicit."""
    root = workspace.resolve()
    changes = {}
    for relative, incoming in configs.items():
        path = root / relative
        try:
            path.resolve().relative_to(root)
        except ValueError:
            raise ValueError(f"Configuration path escapes workspace: {relative}")
        if path.is_symlink():
            raise ValueError(f"Refusing to replace symlink: {relative}")
        previous = path.read_bytes() if path.exists() else None
        merged = incoming
        if previous is not None:
            text = previous.decode("utf-8")
            if relative.endswith('.toml'):
                # Conservative on Python 3.9 without a TOML runtime dependency.
                # Never silently rewrite/guess existing MCP tables or inline maps.
                if incoming.strip() == text.strip() or ('# BEGIN PECS MCP' in text and text.count('# BEGIN PECS MCP') == 1 and incoming.strip() in text):
                    continue
                begin, end = '# BEGIN PECS MCP', '# END PECS MCP'
                if allow_service_root_change and text.count(begin) == 1 and text.count(end) == 1:
                    begin_idx, end_idx = text.find(begin), text.find(end)
                    if not 0 <= begin_idx < end_idx:
                        raise ValueError(f"Malformed PECS MCP block: {relative}")
                    end_idx += len(end)
                    replacement = incoming.strip()
                    if text[begin_idx:end_idx].strip() == replacement:
                        continue
                    merged = text[:begin_idx] + replacement + text[end_idx:]
                elif 'mcp_servers' in text:
                    # Never silently rewrite/guess TOML tables or inline maps.
                    raise ValueError(f"Existing TOML MCP configuration requires manual merge: {relative}")
                else:
                    merged = text.rstrip() + '\n\n' + incoming
            else:
                existing = json.loads(text)
                proposed = json.loads(incoming)
                key = next(iter(proposed))
                if not isinstance(existing, dict) or not isinstance(existing.get(key, {}), dict):
                    raise ValueError(f"Invalid server map: {relative}")
                entries = existing.setdefault(key, {})
                desired = proposed[key]['pecs']
                if ('pecs' in entries and entries['pecs'] != desired
                        and not allow_service_root_change):
                    raise ValueError(f"Existing pecs server conflicts: {relative}")
                if entries.get('pecs') == desired:
                    continue
                entries['pecs'] = desired
                merged = json.dumps(existing, indent=2, ensure_ascii=False) + '\n'
        updated = merged.encode('utf-8')
        if updated != previous:
            changes[path] = (previous, updated)
    return changes


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.pecs-mcp-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        if path.exists():
            shutil.copymode(path, temporary)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def apply_configurations(
    workspace: Path,
    configs: Dict[str, str],
    backup_dir: Optional[Path] = None,
    allow_service_root_change: bool = False,
) -> dict:
    """Apply preflighted merges with full backups and rollback on write failure."""
    root = workspace.resolve()
    changes = prepare_updates(root, configs, allow_service_root_change)
    if not changes:
        return {'changed': [], 'backup': None}
    # Keep backups in PECS-managed, gitignored storage instead of a workspace
    # ``backups/`` directory that could be committed and published.
    backup = (backup_dir or root / '.pecs' / 'backups' / ('pecs-mcp-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:8])).resolve()
    try:
        backup.relative_to(root)
    except ValueError as exc:
        raise ValueError("Backup directory escapes workspace") from exc
    ensure_private_dir(backup)
    manifest = {}
    for path, (before, after) in changes.items():
        relative = path.relative_to(root).as_posix()
        if before is not None:
            saved = backup / relative
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(before)
            restrict_new_file(saved)
            if saved.read_bytes() != before:
                raise OSError('Backup verification failed: ' + relative)
        manifest[relative] = {'existed': before is not None,
                              'before_sha256': hashlib.sha256(before).hexdigest() if before is not None else None,
                              'after_sha256': hashlib.sha256(after).hexdigest()}
    manifest_path = backup / 'manifest.json'
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    restrict_new_file(manifest_path)
    applied = []
    try:
        for path, (before, after) in changes.items():
            current = path.read_bytes() if path.exists() else None
            if current != before:
                raise RuntimeError(f'Configuration changed during merge: {path}')
            _atomic_write(path, after)
            applied.append(path)
    except Exception:
        for path in reversed(applied):
            before, after = changes[path]
            if path.read_bytes() != after:
                continue  # Never clobber a concurrent user edit during rollback.
            if before is None:
                path.unlink()
            else:
                _atomic_write(path, before)
        raise
    return {'changed': [str(p) for p in applied], 'backup': str(backup)}


def _mcp_server_resolvable() -> bool:
    return (Path(__file__).resolve().parent / "pecs_mcp_server.py").is_file()


def registration_status(
    workspace: Path,
    python: Optional[str] = None,
    clients: Iterable[str] = CLIENTS,
    service_root: Optional[Path] = None,
) -> dict:
    """Best-effort, non-destructive MCP registration with an explicit per-client status.

    Outcomes (never fatal, never silently hidden):
      CONFIGURED          registration generated/applied for an applicable client;
      SKIPPED             optional client not present/not applicable;
      CONFLICT_PRESERVED  existing user-authored/conflicting config was preserved;
      FAILED              the PECS MCP server/interpreter/registration could not be
                          resolved or configured (reported explicitly, not skipped).
    """
    python = python or sys.executable
    workspace = Path(workspace).resolve()
    clients = list(clients or CLIENTS)

    try:
        executable = os.path.abspath(os.path.expanduser(str(python)))
        interpreter_ok = Path(executable).is_file()
    except (OSError, ValueError, TypeError):
        executable = str(python)
        interpreter_ok = False
    server_ok = _mcp_server_resolvable()

    clients_report: Dict[str, dict] = {}
    for client in clients:
        marker = CLIENT_MARKERS.get(client)
        if not marker or not (workspace / marker).exists():
            clients_report[client] = {
                "status": STATUS_SKIPPED,
                "reason": "client not present in workspace",
                "changed": [],
            }
            continue
        if not interpreter_ok:
            clients_report[client] = {
                "status": STATUS_FAILED,
                "reason": "PECS interpreter not resolvable: " + executable,
                "changed": [],
            }
            continue
        if not server_ok:
            clients_report[client] = {
                "status": STATUS_FAILED,
                "reason": "PECS MCP server module not resolvable",
                "changed": [],
            }
            continue
        try:
            configs = configurations(workspace, executable, [client], service_root)
            result = apply_configurations(
                workspace, configs, allow_service_root_change=service_root is not None
            )
            clients_report[client] = {
                "status": STATUS_CONFIGURED,
                "reason": "registration applied",
                "changed": result.get("changed", []),
            }
        except ValueError as exc:
            clients_report[client] = {
                "status": STATUS_CONFLICT_PRESERVED,
                "reason": str(exc),
                "changed": [],
            }
        except Exception as exc:  # resolution/application failure — never hidden
            clients_report[client] = {
                "status": STATUS_FAILED,
                "reason": str(exc),
                "changed": [],
            }

    statuses = [entry["status"] for entry in clients_report.values()]
    if STATUS_FAILED in statuses:
        overall = STATUS_FAILED
    elif STATUS_CONFLICT_PRESERVED in statuses:
        overall = STATUS_CONFLICT_PRESERVED
    elif STATUS_CONFIGURED in statuses:
        overall = STATUS_CONFIGURED
    else:
        overall = STATUS_SKIPPED
    return {"status": overall, "clients": clients_report}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workspace', type=Path)
    parser.add_argument('--client', action='append', choices=CLIENTS)
    parser.add_argument('--python', default=sys.executable)
    parser.add_argument(
        '--service-root', type=Path, default=None,
        help='Use an ancestor workspace as the pinned PECS MCP service root',
    )
    parser.add_argument('--apply', action='store_true', help='Merge project configs after full-file backups; default only previews')
    args = parser.parse_args()
    try:
        configs = configurations(
            args.workspace, args.python, args.client or CLIENTS, args.service_root
        )
        if args.apply:
            print(json.dumps(apply_configurations(
                args.workspace, configs,
                allow_service_root_change=args.service_root is not None,
            ), indent=2))
        else:
            print(json.dumps(configs, indent=2))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + '\n')


if __name__ == '__main__':
    main()

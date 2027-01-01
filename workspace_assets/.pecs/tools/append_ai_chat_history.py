from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List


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


def _safe_json_object(raw: str) -> Dict[str, Any]:
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON payload must decode to an object")
    return parsed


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
            correlation[key] = bool(correlation[key])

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

    payload["event_id"] = _event_id(payload)
    return payload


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


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        resolved_path = Path(path).resolve(strict=True)
        resolved_root = Path(root).resolve(strict=True)
        return os.path.commonpath(
            [os.path.normcase(str(resolved_path)),
             os.path.normcase(str(resolved_root))]
        ) == os.path.normcase(str(resolved_root))
    except (OSError, ValueError):
        return False


def _resolve_canonical_importer(workspace_root: Path) -> tuple[str, Path]:
    """Resolve only the installed PECS runtime recorded by the installer."""
    config_path = workspace_root / ".pecs" / "config" / "install_root.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(
            "Transcript import unavailable: PECS install_root.json is missing or invalid"
        ) from exc
    if not isinstance(config, dict):
        raise RuntimeError("Transcript import unavailable: install config is not an object")

    raw_root = config.get("install_root")
    raw_python = config.get("python_path")
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise RuntimeError("Transcript import unavailable: install root is not configured")
    if not isinstance(raw_python, str) or not raw_python.strip():
        raise RuntimeError("Transcript import unavailable: PECS Python is not configured")

    root_path = Path(raw_root)
    python_path = Path(raw_python)
    if not root_path.is_absolute() or not python_path.is_absolute():
        raise RuntimeError("Transcript import unavailable: runtime paths must be absolute")
    try:
        root_path = root_path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("Transcript import unavailable: PECS install root is unavailable") from exc

    importer = root_path / "append_ai_chat_history.py"
    try:
        resolved_importer = importer.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("Transcript import unavailable: canonical importer is missing") from exc
    if not resolved_importer.is_file() or not _path_is_within(resolved_importer, root_path):
        raise RuntimeError("Transcript import unavailable: canonical importer is missing or outside install root")
    try:
        resolved_python = python_path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("Transcript import unavailable: configured PECS Python is unavailable") from exc
    if not resolved_python.is_file() or not os.access(resolved_python, os.X_OK):
        raise RuntimeError("Transcript import unavailable: configured PECS Python is unavailable")

    # Installer-created venv launchers may be symlinks to the platform's base
    # Python. Accept only the exact conventional venv launcher path, and only
    # when the venv metadata exists; arbitrary symlinks elsewhere under the
    # install tree are not enough.
    venv_python = (
        root_path / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else root_path / ".venv" / "bin" / "python"
    )
    configured_venv_python = (
        os.path.normcase(os.path.abspath(python_path))
        == os.path.normcase(os.path.abspath(venv_python))
    )
    venv_metadata = root_path / ".venv" / "pyvenv.cfg"
    trusted_venv_launcher = configured_venv_python and venv_metadata.is_file()

    # A system interpreter can be outside the PECS root when installation used
    # the active Python. In that case require an installer-recorded PECS script
    # whose POSIX shebang identifies this interpreter; Windows launchers use
    # the shared configured executable directory.
    if not _path_is_within(resolved_python, root_path) and not trusted_venv_launcher:
        scripts = config.get("console_scripts", {})
        allowed_scripts = {
            "pecs", "pecs-pro-daemon", "pecs-pro-install-workspace"
        }
        same_install_bin = False
        if isinstance(scripts, dict):
            for name, script in scripts.items():
                if name not in allowed_scripts or not isinstance(script, str):
                    continue
                script_path = Path(script)
                if not script_path.is_absolute():
                    continue
                try:
                    resolved_script = script_path.resolve(strict=True)
                except OSError:
                    continue
                if not resolved_script.is_file() or not os.access(resolved_script, os.X_OK):
                    continue
                if os.name == "nt":
                    same_runtime = resolved_script.parent == resolved_python.parent
                else:
                    try:
                        first_line = resolved_script.open(
                            "r", encoding="utf-8", errors="replace"
                        ).readline().strip()
                    except OSError:
                        continue
                    shebang = first_line[2:].strip() if first_line.startswith("#!") else ""
                    same_runtime = shebang in {
                        str(python_path), str(resolved_python)
                    }
                if same_runtime:
                    same_install_bin = True
                    break
        if not same_install_bin:
            raise RuntimeError(
                "Transcript import unavailable: configured Python is not bound to the PECS install"
            )
    # Invoke the configured path, not its resolved base-Python target: venv
    # launchers use that path to discover pyvenv.cfg and select PECS packages.
    return str(python_path), resolved_importer


def _delegate_conversation_import(workspace_root: Path, bundle_path: Path) -> None:
    python_path, importer = _resolve_canonical_importer(workspace_root)
    if not bundle_path.is_file():
        raise RuntimeError("Transcript import unavailable: export bundle does not exist")
    result = subprocess.run(
        [python_path, str(importer), str(workspace_root), "--import-json", str(bundle_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode:
        raise SystemExit(result.returncode)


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
    parser.add_argument(
        "--import-json",
        default="",
        help="Import a complete transcript using the configured PECS runtime",
    )
    args = parser.parse_args()

    workspace_root = Path(args.workspace_root).resolve()
    if args.import_json:
        try:
            _delegate_conversation_import(workspace_root, Path(args.import_json).resolve())
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1)
        return

    pecs_dir = workspace_root / ".pecs"
    pecs_dir.mkdir(parents=True, exist_ok=True)

    chat_file = pecs_dir / "ai_chat_history.json"
    history = _load_history(chat_file)
    payload = _build_payload(args, workspace_root)

    known_ids = {
        str(entry.get("event_id", ""))
        for entry in history
        if isinstance(entry, dict) and entry.get("event_id")
    }
    if payload["event_id"] in known_ids:
        print(f"Skipped duplicate chat history event: {payload['event_id']}")
        return

    history.append(payload)

    chat_file.write_text(
        json.dumps(history, indent=2, ensure_ascii=True, sort_keys=True),
        encoding="utf-8",
    )
    print(f"Appended chat history to {chat_file}")


if __name__ == "__main__":
    main()

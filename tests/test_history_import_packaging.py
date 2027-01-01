from __future__ import annotations

import hashlib
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.conversation_history import build_index
import install_workspace_integration
from install_workspace_integration import install_workspace
from workspace_assets_manager import WorkspaceAssetsManager


class InstalledHistoryImportTests(unittest.TestCase):
    def test_manifest_installed_helper_imports_marked_transcript_without_losing_history(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs-history-install-") as tmpdir:
            temp_root = Path(tmpdir)
            workspace_root = temp_root / "workspace"
            workspace_root.mkdir()
            existing_history = [{
                "event_id": "existing-progress-event",
                "event_type": "chat_event",
                "source": "continue",
                "message": "Keep this existing workspace history entry.",
                "ts": 1.0,
                "correlation": {},
            }]
            history_path = workspace_root / ".pecs" / "ai_chat_history.json"
            history_path.parent.mkdir(parents=True)
            history_path.write_text(
                json.dumps(existing_history), encoding="utf-8"
            )

            marker = "<!-- PECS_OBJECT_IDS: PECS_ID:src.notes.Notes.refresh -->"
            assistant_text = "Updated Notes refresh and preserved the user report.\n\n" + marker
            bundle = {
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "continue",
                    "thread_id": "thread-notes-1",
                    "title": "Notes refresh",
                    "complete": True,
                    "turn_count": 3,
                    "events": [
                        {
                            "turn_id": "turn-1",
                            "message_id": "message-user-1",
                            "role": "user",
                            "text": "Fix the Notes refresh behavior.",
                            "ts": 10.0,
                        },
                        {
                            "turn_id": "turn-2",
                            "message_id": "message-assistant-2",
                            "reply_to_message_id": "message-user-1",
                            "role": "assistant",
                            "text": assistant_text,
                            "ts": 11.0,
                        },
                        {
                            "turn_id": "turn-3",
                            "message_id": "message-assistant-3",
                            "role": "assistant",
                            "text": "A marker-like phrase in prose is not an association.\n"
                                    "<!-- PECS_OBJECT_IDS: -->",
                            "ts": 12.0,
                        },
                    ],
                }, {
                    "source": "chatgpt_thread_reader",
                    "thread_id": "thread-capped-import",
                    "title": "Capped imported transcript",
                    "complete": False,
                    "turn_count": 1,
                    "events": [{
                        "turn_id": "turn-capped", "message_id": "message-capped",
                        "role": "user", "text": "A retrieved excerpt only.", "ts": 13.0,
                        "text_truncated": True,
                        "text_hash_scope": "retrieved_text",
                        "retrieved_text_sha256": hashlib.sha256(
                            b"A retrieved excerpt only."
                        ).hexdigest(),
                    }],
                }],
            }
            bundle_path = temp_root / "conversation-export.json"
            bundle_path.write_text(json.dumps(bundle), encoding="utf-8")

            # This is the manifest-assets phase used by bootstrap and upgrade.
            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            result = manager.install_assets(upgrade=True, verify=False)
            self.assertEqual(result["status"], "success")

            # The install-root config is produced by the integration phase;
            # the manifest-selected helper remains the final installed script.
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            with patch.dict(
                os.environ, {"PECS_GLOBAL_DIR": str(temp_root / "pecs-global")}
            ):
                with patch.object(
                    install_workspace_integration, "_ensure_global_runtime_registry"
                ), patch.object(
                    install_workspace_integration, "register_workspace"
                ), patch.object(
                    install_workspace_integration,
                    "register_mcp_consumers",
                    return_value={"status": "NOT_CONFIGURED"},
                ):
                    install_workspace(
                        workspace_root, repo_root, preserve_existing=True
                    )
            install_config = (
                workspace_root / ".pecs" / "config" / "install_root.json"
            )
            self.assertTrue(install_config.is_file())
            configured_python = json.loads(
                install_config.read_text(encoding="utf-8")
            )["python_path"]

            installed_helper = (
                workspace_root / ".pecs" / "tools" / "append_ai_chat_history.py"
            )
            packaged_helper = (
                repo_root / "workspace_assets" / ".pecs" / "tools"
                / "append_ai_chat_history.py"
            )
            self.assertEqual(installed_helper.read_bytes(), packaged_helper.read_bytes())
            helper_source = installed_helper.read_text(encoding="utf-8")
            self.assertIn("--import-json", helper_source)
            self.assertNotIn("from pecs_pro.", helper_source)
            helper_module = runpy.run_path(str(installed_helper))
            with patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as delegated_run:
                helper_module["_delegate_conversation_import"](
                    workspace_root, bundle_path
                )
            self.assertEqual(
                delegated_run.call_args.args[0][0], configured_python
            )

            # Match integrations/vscode_access_extension/extension.js exactly:
            # python3 <helper> <workspace> --payload-json <JSON>.
            access_payload = {
                "source": "vscode",
                "event_type": "locality_access",
                "message": "VS Code reported a file access",
                "locality_access": {
                    "schema": "pecs.locality_access.v1",
                    "producer": "vscode_extension",
                    "signal": "ide_document_open",
                    "path": "src/notes.py",
                    "source_sha256": "a" * 64,
                    "source_event_id": "vscode-access-1",
                },
            }
            access_write = subprocess.run(
                [sys.executable, str(installed_helper), str(workspace_root),
                 "--payload-json", json.dumps(access_payload)],
                cwd=workspace_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(access_write.returncode, 0, access_write.stderr)

            imported = subprocess.run(
                [sys.executable, str(installed_helper), str(workspace_root),
                 "--import-json", str(bundle_path)],
                cwd=workspace_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(imported.returncode, 0, imported.stderr)

            history = json.loads(history_path.read_text(encoding="utf-8"))
            self.assertIn("existing-progress-event", {
                event.get("event_id") for event in history
            })
            access_event = next(
                event for event in history
                if event.get("locality_access", {}).get("source_event_id")
                == "vscode-access-1"
            )
            self.assertEqual(access_event["event_type"], "locality_access")
            assistant = next(
                event for event in history
                if event.get("message_id") == "message-assistant-2"
            )
            self.assertEqual(assistant["message"], assistant_text)
            self.assertEqual(assistant["role"], "assistant")
            self.assertEqual(assistant["source"], "continue")
            self.assertEqual(assistant["thread_id"], "thread-notes-1")
            self.assertEqual(assistant["turn_id"], "turn-2")
            self.assertEqual(
                assistant["correlation"]["object_ids"],
                ["PECS_ID:src.notes.Notes.refresh"],
            )

            malformed = next(
                event for event in history
                if event.get("message_id") == "message-assistant-3"
            )
            self.assertEqual(malformed["correlation"].get("object_ids", []), [])

            indexed = build_index(history)
            indexed_assistant = next(
                event for event in indexed["threads"]["thread-notes-1"]["events"]
                if event["message_id"] == "message-assistant-2"
            )
            self.assertEqual(indexed_assistant["text"], assistant_text)
            self.assertEqual(
                indexed_assistant["sha256"],
                hashlib.sha256(assistant_text.encode("utf-8")).hexdigest(),
            )
            self.assertEqual(
                indexed_assistant["correlation"]["object_ids"],
                ["PECS_ID:src.notes.Notes.refresh"],
            )
            self.assertEqual(indexed_assistant["thread_id"], "thread-notes-1")
            self.assertEqual(indexed_assistant["turn_id"], "turn-2")
            self.assertEqual(indexed_assistant["message_id"], "message-assistant-2")

            capped_thread = indexed["threads"]["thread-capped-import"]
            self.assertFalse(capped_thread["complete"])
            capped_event = capped_thread["events"][0]
            self.assertTrue(capped_event["text_truncated"])
            self.assertEqual(capped_event["text_hash_scope"], "retrieved_text")
            self.assertEqual(
                capped_event["sha256"],
                hashlib.sha256(b"A retrieved excerpt only.").hexdigest(),
            )

    def test_transcript_import_fails_closed_when_installed_runtime_config_is_missing(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs-history-no-runtime-") as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            workspace_root.mkdir()
            bundle_path = Path(tmpdir) / "bundle.json"
            bundle_path.write_text(
                json.dumps({"schema": "pecs.conversation_export.v1", "threads": []}),
                encoding="utf-8",
            )
            helper = repo_root / "workspace_assets" / ".pecs" / "tools" / "append_ai_chat_history.py"
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            result = subprocess.run(
                [sys.executable, str(helper), str(workspace_root),
                 "--import-json", str(bundle_path)],
                cwd=workspace_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("install_root.json is missing or invalid", result.stderr)
            self.assertFalse((workspace_root / ".pecs" / "ai_chat_history.json").exists())

    def test_transcript_import_rejects_python_outside_configured_install(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs-history-invalid-runtime-") as tmpdir:
            temp_root = Path(tmpdir)
            workspace_root = temp_root / "workspace"
            workspace_root.mkdir()
            install_root = temp_root / "pecs-install"
            install_root.mkdir()
            (install_root / "append_ai_chat_history.py").write_text(
                "# fixture canonical importer path\n", encoding="utf-8"
            )
            config_path = workspace_root / ".pecs" / "config" / "install_root.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({
                "install_root": str(install_root),
                "python_path": sys.executable,
                "console_scripts": {},
            }), encoding="utf-8")
            bundle_path = temp_root / "bundle.json"
            bundle_path.write_text(
                json.dumps({"schema": "pecs.conversation_export.v1", "threads": []}),
                encoding="utf-8",
            )
            helper = repo_root / "workspace_assets" / ".pecs" / "tools" / "append_ai_chat_history.py"
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            result = subprocess.run(
                [sys.executable, str(helper), str(workspace_root),
                 "--import-json", str(bundle_path)],
                cwd=workspace_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("not bound to the PECS install", result.stderr)
            self.assertFalse((workspace_root / ".pecs" / "ai_chat_history.json").exists())

    def test_transcript_import_rejects_python_symlink_escape(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs-history-python-symlink-") as tmpdir:
            temp_root = Path(tmpdir)
            workspace_root = temp_root / "workspace"
            workspace_root.mkdir()
            install_root = temp_root / "pecs-install"
            install_root.mkdir()
            (install_root / "append_ai_chat_history.py").write_text(
                "# fixture canonical importer path\n", encoding="utf-8"
            )
            linked_python = install_root / "python"
            try:
                linked_python.symlink_to(sys.executable)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink creation is unavailable: {exc}")
            config_path = workspace_root / ".pecs" / "config" / "install_root.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({
                "install_root": str(install_root),
                "python_path": str(linked_python),
                "console_scripts": {},
            }), encoding="utf-8")
            bundle_path = temp_root / "bundle.json"
            bundle_path.write_text(
                json.dumps({"schema": "pecs.conversation_export.v1", "threads": []}),
                encoding="utf-8",
            )
            helper = repo_root / "workspace_assets" / ".pecs" / "tools" / "append_ai_chat_history.py"
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            result = subprocess.run(
                [sys.executable, str(helper), str(workspace_root),
                 "--import-json", str(bundle_path)],
                cwd=workspace_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("not bound to the PECS install", result.stderr)
            self.assertFalse((workspace_root / ".pecs" / "ai_chat_history.json").exists())


if __name__ == "__main__":
    unittest.main()

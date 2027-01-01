"""Security-hardening regression tests for workspace containment and writes.

All fixtures are disposable temporary workspaces. No production artifacts,
history, or personal workspaces are read or modified.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from append_ai_chat_history import _write_json_atomically
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_mcp_config import apply_configurations, configurations
from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
from pecs_query.evidence_contract import contained_relative_path
from pecs_query.pipeline import PECSQueryPipeline
from scripts.export_workspace_continuity import _write_json
from workspace_assets_manager import (
    WorkspaceAssetsManager,
    validate_workspace_write_target,
)


class _Fixture:
    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.outside = self.root / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
        (self.outside / "secret_module.py").write_text(
            "class OutsideSecret:\n    def leak(self):\n        return 1\n",
            encoding="utf-8",
        )

    def cleanup(self) -> None:
        self._temp.cleanup()

    def write_artifacts(self, locality: dict) -> None:
        pecs = self.workspace / ".pecs"
        pecs.mkdir(parents=True, exist_ok=True)
        (pecs / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(
            json.dumps(
                {
                    "entrypoints": sorted(locality),
                    "edges": [],
                    "workspace_metadata": {"workspace_root": str(self.workspace)},
                }
            ),
            encoding="utf-8",
        )


class ContainmentHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = _Fixture()
        self.addCleanup(self.f.cleanup)

    def test_relative_path_inside_workspace_is_preserved(self):
        self.assertEqual(
            contained_relative_path(self.f.workspace, "src/app.py"), "src/app.py"
        )

    def test_absolute_path_inside_workspace_becomes_relative(self):
        self.assertEqual(
            contained_relative_path(self.f.workspace, str(self.f.workspace / "a.py")),
            "a.py",
        )

    def test_parent_traversal_is_rejected(self):
        self.assertEqual(
            contained_relative_path(self.f.workspace, "../../outside/secret_module.py"),
            "",
        )

    def test_absolute_path_outside_workspace_is_rejected(self):
        self.assertEqual(
            contained_relative_path(
                self.f.workspace, str(self.f.outside / "secret_module.py")
            ),
            "",
        )

    def test_symlink_escape_is_rejected(self):
        (self.f.workspace / "linked.py").symlink_to(self.f.outside / "secret_module.py")
        self.assertEqual(
            contained_relative_path(self.f.workspace, "linked.py"), ""
        )

    def test_pre_resolved_root_still_rejects_candidate_symlink_escape(self):
        (self.f.workspace / "linked.py").symlink_to(self.f.outside / "secret_module.py")
        self.assertEqual(
            contained_relative_path(
                self.f.workspace.resolve(), "linked.py", root_is_resolved=True
            ),
            "",
        )


class PipelineContainmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = _Fixture()
        self.addCleanup(self.f.cleanup)

    def test_poisoned_locality_paths_do_not_become_candidates(self):
        (self.f.workspace / "safe.py").write_text(
            "class SafeTarget:\n    def run(self):\n        return 1\n", encoding="utf-8"
        )
        (self.f.workspace / "linked.py").symlink_to(self.f.outside / "secret_module.py")
        self.f.write_artifacts(
            {
                "PECS_ID:safe": {"file": "safe.py", "class": "SafeTarget", "method": "run"},
                "PECS_ID:abs": {
                    "file": str(self.f.outside / "secret_module.py"),
                    "class": "OutsideSecret",
                    "method": "leak",
                },
                "PECS_ID:traversal": {
                    "file": "../../outside/secret_module.py",
                    "class": "OutsideSecret",
                    "method": "leak",
                },
                "PECS_ID:symlink": {
                    "file": "linked.py",
                    "class": "OutsideSecret",
                    "method": "leak",
                },
            }
        )
        result = PECSQueryPipeline(self.f.workspace).query(
            terms=["SafeTarget", "OutsideSecret"],
            max_clusters=3,
            max_nodes=20,
            max_depth=2,
            query_text="SafeTarget OutsideSecret",
        )
        nodes = (result.get("navigation_graph") or {}).get("nodes", {})
        files = {node.get("file_path") for node in nodes.values() if isinstance(node, dict)}
        self.assertEqual(files, {"safe.py"})

    def test_adapter_reader_refuses_outside_paths(self):
        adapter = PECSProQueryAdapter(self.f.workspace)
        self.assertEqual(
            adapter._bounded_ast_symbols(str(self.f.outside / "secret_module.py")),
            {"classes": [], "methods": [], "functions": []},
        )
        self.assertEqual(adapter._normalize_path("../../outside/secret_module.py"), "")


class InstallerContainmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = _Fixture()
        self.addCleanup(self.f.cleanup)
        self.victim = self.f.outside / "victim.txt"
        self.victim.write_text("original\n", encoding="utf-8")
        self.target_dir = self.f.workspace / ".continue"
        self.target_dir.mkdir()
        self.target = self.target_dir / "config.yaml"
        self.target.symlink_to(self.victim)

    def test_guard_refuses_symlink_target(self):
        with self.assertRaises(ValueError):
            validate_workspace_write_target(self.f.workspace, self.target)

    def test_asset_manager_refuses_symlink_target(self):
        manager = object.__new__(WorkspaceAssetsManager)
        manager.workspace_root = self.f.workspace
        source = self.f.root / "source.txt"
        source.write_text("new\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            manager._apply_merge_strategy(
                "asset", source, self.target, "overwrite", False, {}
            )
        self.assertEqual(self.victim.read_text(encoding="utf-8"), "original\n")


class BackupLocationTests(unittest.TestCase):
    def test_mcp_backup_stays_in_gitignored_pecs_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / ".vscode").mkdir()
            before = b'{"servers":{"other":{"command":"other"}}}'
            (root / ".vscode" / "mcp.json").write_bytes(before)
            result = apply_configurations(
                root, configurations(root, "/bin/sh", ["vscode"])
            )
            backup = Path(result["backup"])
            self.assertEqual(backup.parent, root / ".pecs" / "backups")
            self.assertEqual((backup / ".vscode" / "mcp.json").read_bytes(), before)
            self.assertFalse((root / "backups").exists())


class AtomicWriteTests(unittest.TestCase):
    def test_chat_history_write_failure_preserves_original(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "history.json"
            path.write_text("original\n", encoding="utf-8")
            with patch("append_ai_chat_history.os.replace", side_effect=OSError("fail")):
                with self.assertRaises(OSError):
                    _write_json_atomically(path, [{"event_id": "new"}])
            self.assertEqual(path.read_text(encoding="utf-8"), "original\n")
            self.assertEqual(list(Path(temp).glob("*.tmp")), [])

    def test_export_write_failure_preserves_original(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "artifact.json"
            path.write_text('{"keep": true}\n', encoding="utf-8")
            with patch(
                "scripts.export_workspace_continuity.os.replace", side_effect=OSError("fail")
            ):
                with self.assertRaises(OSError):
                    _write_json(path, {"new": True})
            self.assertEqual(path.read_text(encoding="utf-8"), '{"keep": true}\n')


class ForensicDisclosureTests(unittest.TestCase):
    def test_projection_discloses_diagnostic_append(self):
        with tempfile.TemporaryDirectory() as temp:
            status = {
                "persisted": True,
                "record_bytes": 42,
                "request_id": "req-1",
            }
            with patch(
                "integrations.pecs_lite_runtime_adapter.append_consultation_record",
                return_value=status,
            ):
                projection = PECSLiteRuntimeAdapter.build_projection_safe(
                    workspace_root=temp,
                    query="no candidates here",
                    model_size="medium",
                    profile_class="medium",
                    query_source="test",
                    request_id="req-1",
                )
        diagnostic = projection["forensic_diagnostic"]
        self.assertEqual(diagnostic["path"], ".pecs/logs/forensic_query_consultations.jsonl")
        self.assertTrue(diagnostic["persisted"])
        self.assertEqual(diagnostic["record_bytes"], 42)
        self.assertEqual(diagnostic["request_id"], "req-1")


if __name__ == "__main__":
    unittest.main()

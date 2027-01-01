from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import zipfile
import shutil
from pathlib import Path


class PackagingRuntimeIntegrityTests(unittest.TestCase):
    def test_lite_adapter_import_keeps_pecs_pro_continuity_first(self):
        repo_root = Path(__file__).resolve().parents[1]
        production_import_orders = {
            "bridge_then_lite": (
                "import workspace_bridge_cli; "
                "from integrations.pecs_lite_runtime_adapter import "
                "PECSLiteRuntimeAdapter, PECSLiteRuntimeV2; "
            ),
            "lite_then_pro": (
                "from integrations.pecs_lite_runtime_adapter import "
                "PECSLiteRuntimeAdapter, PECSLiteRuntimeV2; "
            ),
        }
        for order, bootstrap in production_import_orders.items():
            with self.subTest(order=order), tempfile.TemporaryDirectory() as workspace:
                script = (
                    "from pathlib import Path; "
                    f"repo=Path({str(repo_root)!r}); "
                    f"workspace=Path({workspace!r}); "
                    + bootstrap
                    + "from integrations.pecs_pro_query_adapter import PECSProQueryAdapter; "
                    + "import continuity; "
                    + "assert Path(continuity.__file__).resolve().is_relative_to(repo/'continuity'); "
                    + "from continuity.registry.continuity_registry import ContinuityRegistry; "
                    + "from run_pecs_pro import PECSProRuntime; "
                    + "assert PECSLiteRuntimeAdapter.is_available(); "
                    + "assert PECSLiteRuntimeV2 is not None; "
                    + "lite=PECSLiteRuntimeV2(workspace); "
                    + "assert isinstance(lite.adapter, PECSProQueryAdapter); "
                    + "assert lite.hardener is not None; "
                    + "print('IMPORT_ORDER_OK', PECSLiteRuntimeAdapter.__name__, "
                    + "PECSLiteRuntimeV2.__name__, ContinuityRegistry.__name__, "
                    + "PECSProRuntime.__name__, continuity.__file__)"
                )
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("IMPORT_ORDER_OK PECSLiteRuntimeAdapter PECSLiteRuntimeV2 "
                              "ContinuityRegistry PECSProRuntime", result.stdout)
                self.assertIn(str(repo_root / "continuity" / "__init__.py"), result.stdout)

    def test_built_wheel_contains_daemon_query_dependency(self):
        """The supported daemon must not rely on an editable source-tree import."""
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_root = Path(tmpdir)
            output_dir = temp_root / "wheelhouse"
            source_root = temp_root / "source"
            output_dir.mkdir()

            def ignore_generated_files(directory, names):
                current = Path(directory).resolve()
                ignored = {
                    ".git", ".venv", "build", "dist", "__pycache__",
                    ".pytest_cache", ".mypy_cache", ".ruff_cache",
                }
                if current == repo_root.resolve():
                    ignored.update({
                        ".pecs", ".commandcode", ".continue", ".cursor", ".kimi",
                        "telemetry", "Archive.zip", "docs.zip", ".pecs_workspaces.json",
                    })
                return {name for name in names if name in ignored}

            shutil.copytree(
                repo_root,
                source_root,
                ignore=ignore_generated_files,
            )
            expected_helper = source_root / "workspace_assets" / ".pecs" / "tools" / "append_ai_chat_history.py"
            self.assertTrue(expected_helper.is_file(), "staging must preserve managed .pecs assets")
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-deps",
                    "--no-build-isolation",
                    "--wheel-dir",
                    str(output_dir),
                    str(source_root),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            wheels = list(output_dir.glob("pecs_pro-*.whl"))
            self.assertEqual(len(wheels), 1)
            with zipfile.ZipFile(wheels[0]) as wheel:
                names = set(wheel.namelist())
                helper_source = wheel.read(
                    "workspace_assets/.pecs/tools/append_ai_chat_history.py"
                ).decode("utf-8")
                canonical_importer = wheel.read(
                    "append_ai_chat_history.py"
                ).decode("utf-8")

        self.assertIn("pecs_lite_runtime/pecs_lite_runtime_v2.py", names)
        self.assertIn("pecs_lite_runtime/runtime_context_resolver.py", names)
        self.assertIn("pecs_query/__init__.py", names)
        self.assertIn("pecs_query/evidence_contract.py", names)
        self.assertIn("runtime/daemon/workspace_continuity_daemon.py", names)
        self.assertIn("workspace_assets/AGENTS.md", names)
        self.assertIn(
            "workspace_assets/.pecs/PECS_CONSUMER_PROTOCOL.md", names
        )
        self.assertIn(
            "workspace_assets/.pecs/tools/append_ai_chat_history.py", names
        )
        self.assertIn("--import-json", helper_source)
        self.assertIn("_resolve_canonical_importer", helper_source)
        self.assertIn("append_ai_chat_history.py", names)
        self.assertIn("_explicit_consumer_object_ids", canonical_importer)
        self.assertIn("PECS_OBJECT_IDS", canonical_importer)
        self.assertIn(
            "integrations/vscode_access_extension/package.json", names
        )
        self.assertIn(
            "integrations/vscode_access_extension/extension.js", names
        )

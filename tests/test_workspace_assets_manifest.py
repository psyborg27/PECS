import json
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import install_workspace_integration
from pecs_pro.install_workspace_integration import install_workspace
from pecs_pro.workspace_assets_manager import WorkspaceAssetsManager


class WorkspaceAssetsManifestTests(unittest.TestCase):
    def setUp(self):
        self._global_dir = tempfile.TemporaryDirectory(prefix="pecs-global-")
        self._global_dir_patch = patch.dict(
            os.environ, {"PECS_GLOBAL_DIR": self._global_dir.name}
        )
        self._global_dir_patch.start()
        self._workspace_registry_patch = patch.object(
            install_workspace_integration,
            "_workspace_registry_path",
            return_value=Path(self._global_dir.name) / ".pecs_workspaces.json",
        )
        self._workspace_registry_patch.start()

    def tearDown(self):
        self._workspace_registry_patch.stop()
        self._global_dir_patch.stop()
        self._global_dir.cleanup()

    def test_canonical_windows_tasks_use_installed_pecs_paths(self):
        repo_root = Path(__file__).resolve().parents[1]
        tasks = json.loads(
            (repo_root / "workspace_assets" / ".vscode" / "tasks.json").read_text(
                encoding="utf-8"
            )
        )

        for task in tasks["tasks"]:
            windows = task["windows"]
            serialized = json.dumps(windows)
            self.assertNotIn("&&", serialized)
            self.assertNotIn(".\\pecs\\", serialized)
            self.assertEqual(windows["options"]["cwd"], "${workspaceFolder}")

        launcher_commands = {
            task["windows"]["command"]
            for task in tasks["tasks"]
            if task["label"]
            in {
                "PECS: Start Daemon",
                "PECS: Auto Start Daemon On Folder Open",
                "PECS: Append Chat Event",
                "PECS: Manual Update Chat History",
                "PECS: Refresh Continuity State",
                "PECS: Validate Continuity State",
                "PECS: Observation Snapshot (Opt-In)",
                "PECS: Observation Daemon (Opt-In)",
            }
        }
        self.assertTrue(all(command.startswith(".\\.pecs\\") for command in launcher_commands))

    def test_legacy_installer_entrypoint_delegates_to_canonical_bootstrap(self):
        workspace = Path("/tmp/pecs-install-target")
        repo = Path("/tmp/pecs-source")
        completed = type("Completed", (), {"returncode": 0})()
        with patch.object(
            install_workspace_integration.subprocess, "run", return_value=completed
        ) as run:
            result = install_workspace_integration._run_canonical_bootstrap(
                workspace,
                repo,
                mcp_service_root=Path("/tmp/pecs-service"),
                preserve_existing=True,
            )

        self.assertEqual(result, 0)
        run.assert_called_once_with(
            [
                install_workspace_integration.sys.executable,
                "-m",
                "workspace_bridge_cli",
                "bootstrap-workspace",
                str(workspace),
                "--repo-root",
                str(repo),
                "--upgrade",
                "--mcp-service-root",
                "/tmp/pecs-service",
            ],
            cwd=str(repo),
            check=False,
        )

    def test_legacy_installer_reports_bootstrap_failure_code(self):
        completed = type("Completed", (), {"returncode": 7})()
        with patch.object(
            install_workspace_integration.subprocess, "run", return_value=completed
        ):
            result = install_workspace_integration._run_canonical_bootstrap(
                Path("/tmp/pecs-install-target"), Path("/tmp/pecs-source")
            )
        self.assertEqual(result, 7)

    def test_windows_launcher_templates_use_powershell_51_join_path_form(self):
        repo_root = Path(__file__).resolve().parents[1]
        for launcher_name in ("run_pecs.ps1", "run_pecs_daemon.ps1"):
            content = (
                repo_root / "workspace_assets" / ".pecs" / launcher_name
            ).read_text(encoding="utf-8")
            self.assertIn(
                '$ConfigFile = Join-Path $ScriptDir (Join-Path "config" "install_root.json")',
                content,
            )
            self.assertNotIn(
                '$ConfigFile = Join-Path $ScriptDir "config" "install_root.json"',
                content,
            )

    def test_install_reports_failed_status_when_verification_fails(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            workspace_root.mkdir()
            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager._validate_installation_target = lambda: None
            manager._backup_existing_files = lambda upgrade=False: {}
            manager._deploy_assets = lambda upgrade=False: ["sample"]
            manager.verify_installation = lambda: {
                "valid": False,
                "errors": ["required managed asset is missing"],
            }

            result = manager.install_assets(upgrade=False, verify=True)

            self.assertEqual(result["status"], "failed")
            self.assertEqual(
                result["errors"], ["required managed asset is missing"]
            )
            self.assertFalse(result["verification"]["valid"])

    def test_fresh_install_deploys_corrected_tasks_and_launcher(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            workspace_root = Path(tmpdir) / "fresh workspace"
            workspace_root.mkdir()

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager.install_assets(upgrade=True, verify=False)
            install_workspace(workspace_root, repo_root, preserve_existing=True)

            installed_tasks = json.loads(
                (workspace_root / ".vscode" / "tasks.json").read_text(encoding="utf-8")
            )
            start_task = next(
                task for task in installed_tasks["tasks"] if task["label"] == "PECS: Start Daemon"
            )
            self.assertEqual(start_task["windows"]["command"], ".\\.pecs\\run_pecs_daemon.cmd")
            self.assertEqual(start_task["windows"]["args"], ["${workspaceFolder}"])
            self.assertTrue((workspace_root / ".pecs" / "run_pecs_daemon.ps1").is_file())

    def test_fresh_install_backs_up_existing_overwrite_asset_before_refresh(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            workspace_root = Path(tmpdir) / "existing workspace"
            workspace_root.mkdir()
            target = workspace_root / ".pecs" / "run_pecs_daemon.sh"
            target.parent.mkdir(parents=True)
            original = "user-custom daemon launcher\n"
            target.write_text(original, encoding="utf-8")

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            result = manager.install_assets(upgrade=False, verify=False)

            self.assertIn(".pecs/run_pecs_daemon.sh", result["backups"])
            backup = Path(result["backups"][".pecs/run_pecs_daemon.sh"])
            self.assertEqual(backup.read_text(encoding="utf-8"), original)
            self.assertNotEqual(target.read_text(encoding="utf-8"), original)

    def test_installer_rejects_pecs_source_repository_target(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs source target ") as tmpdir:
            workspace_root = Path(tmpdir)
            (workspace_root / "pecs_pro.egg-info").mkdir()
            manager = WorkspaceAssetsManager(repo_root, workspace_root)

            with self.assertRaisesRegex(ValueError, "Cannot install into PECS-PRO"):
                manager._validate_installation_target()

    def test_upgrade_replaces_stale_pecs_tasks_and_preserves_user_tasks(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            workspace_root = Path(tmpdir) / "existing workspace"
            tasks_path = workspace_root / ".vscode" / "tasks.json"
            tasks_path.parent.mkdir(parents=True)
            tasks_path.write_text(
                json.dumps(
                    {
                        "version": "2.0.0",
                        "tasks": [
                            {
                                "label": "PECS: Start Daemon",
                                "type": "shell",
                                "command": "old command",
                                "windows": {"command": "cd \"${workspaceFolder}\" && .\\pecs\\run_pecs_daemon.cmd"},
                            },
                            {"label": "User: Keep Me", "type": "shell", "command": "echo user"},
                        ],
                        "inputs": [],
                    }
                ),
                encoding="utf-8",
            )

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager.install_assets(upgrade=True, verify=False)

            installed = json.loads(tasks_path.read_text(encoding="utf-8"))
            by_label = {task["label"]: task for task in installed["tasks"]}
            self.assertEqual(
                by_label["PECS: Start Daemon"]["windows"]["command"],
                ".\\.pecs\\run_pecs_daemon.cmd",
            )
            self.assertEqual(by_label["User: Keep Me"]["command"], "echo user")

            first_upgrade = tasks_path.read_bytes()
            manager.install_assets(upgrade=True, verify=False)
            self.assertEqual(first_upgrade, tasks_path.read_bytes())

    def test_windows_task_definitions_are_powershell_51_safe_and_space_safe(self):
        repo_root = Path(__file__).resolve().parents[1]
        template_path = repo_root / "workspace_assets" / ".vscode" / "tasks.json"
        template = json.loads(template_path.read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            tasks_path = Path(tmpdir) / ".vscode" / "tasks.json"
            install_workspace_integration._merge_tasks(tasks_path, repo_root, Path(tmpdir))
            generated = json.loads(tasks_path.read_text(encoding="utf-8"))

        self.assertEqual(generated["version"], "2.0.0")
        self.assertIsInstance(generated["tasks"], list)
        template_by_label = {task["label"]: task for task in template["tasks"]}
        generated_by_label = {task["label"]: task for task in generated["tasks"]}

        for label, task in generated_by_label.items():
            windows = task.get("windows", {})
            self.assertNotIn("&&", json.dumps(windows))
            self.assertEqual(windows.get("options", {}).get("cwd"), "${workspaceFolder}")
            if label in template_by_label:
                self.assertTrue(task["command"].startswith("bash -lc 'cd \"${workspaceFolder}\""))

        for label in (
            "PECS: Start Daemon",
            "PECS: Auto Start Daemon On Folder Open",
            "PECS: Append Chat Event",
            "PECS: Manual Update Chat History",
            "PECS: Refresh Continuity State",
            "PECS: Validate Continuity State",
            "PECS: Observation Snapshot (Opt-In)",
            "PECS: Observation Daemon (Opt-In)",
        ):
            windows = generated_by_label[label]["windows"]
            self.assertIn("${workspaceFolder}", windows["args"])
            self.assertTrue(windows["command"].endswith(".cmd"))

        for label in (
            "PECS: Stop Daemon",
            "PECS: Show Emitted Envelope Log (Opt-In)",
            "PECS: Show Projection Snapshot Log (Opt-In)",
        ):
            windows = generated_by_label[label]["windows"]
            self.assertEqual(windows["command"], "powershell.exe")
            self.assertIn("-Command", windows["args"])

    def test_unix_task_commands_remain_identical_to_canonical_template(self):
        repo_root = Path(__file__).resolve().parents[1]
        template = json.loads(
            (repo_root / "workspace_assets" / ".vscode" / "tasks.json").read_text(
                encoding="utf-8"
            )
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            tasks_path = Path(tmpdir) / ".vscode" / "tasks.json"
            install_workspace_integration._merge_tasks(tasks_path, repo_root, Path(tmpdir))
            generated = json.loads(tasks_path.read_text(encoding="utf-8"))

        template_labels = {task["label"] for task in template["tasks"]}
        for task in generated["tasks"]:
            if task["label"] in template_labels:
                self.assertTrue(task["command"].startswith("bash -lc 'cd \"${workspaceFolder}\""))

        for task in template["tasks"]:
            self.assertTrue(task["command"].startswith("bash -lc 'cd \"${workspaceFolder}\""))

    def test_install_workspace_creates_windows_daemon_launcher_for_fresh_workspace(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            workspace_root = Path(tmpdir) / "target workspace"
            workspace_root.mkdir()

            install_workspace(workspace_root, repo_root, preserve_existing=True)

            pecs_dir = workspace_root / ".pecs"
            self.assertTrue(pecs_dir.is_dir())
            for launcher_name in (
                "run_pecs_daemon.cmd",
                "run_pecs_daemon.ps1",
                "run_pecs_daemon.sh",
            ):
                self.assertTrue((pecs_dir / launcher_name).is_file())

            cmd_contents = (pecs_dir / "run_pecs_daemon.cmd").read_text(encoding="utf-8")
            self.assertIn("run_pecs_daemon.ps1", cmd_contents)
            self.assertTrue((pecs_dir / "config" / "install_root.json").is_file())

    def test_install_workspace_preserves_windows_daemon_launcher_on_initialized_workspace(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="pecs workspace ") as tmpdir:
            workspace_root = Path(tmpdir) / "target workspace"
            workspace_root.mkdir()

            install_workspace(workspace_root, repo_root, preserve_existing=True)
            launcher = workspace_root / ".pecs" / "run_pecs_daemon.cmd"
            before = hashlib.sha256(launcher.read_bytes()).hexdigest()

            install_workspace(workspace_root, repo_root, preserve_existing=True)

            self.assertTrue(launcher.is_file())
            self.assertEqual(before, hashlib.sha256(launcher.read_bytes()).hexdigest())

    def test_manifest_declares_all_platform_daemon_launchers(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, repo_root)
        daemon_assets = {
            asset["target"]: asset
            for asset in manager.manifest.get("assets", [])
            if str(asset.get("target", "")).startswith(".pecs/run_pecs_daemon.")
        }

        self.assertEqual(
            set(daemon_assets),
            {
                ".pecs/run_pecs_daemon.cmd",
                ".pecs/run_pecs_daemon.ps1",
                ".pecs/run_pecs_daemon.sh",
            },
        )
        for target, asset in daemon_assets.items():
            self.assertTrue(asset["required"])
            self.assertTrue((repo_root / "workspace_assets" / asset["source"]).is_file())

    def test_manifest_sources_exist(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, repo_root)

        missing_sources = []
        for asset in manager.manifest.get("assets", []):
            source_path = repo_root / "workspace_assets" / asset["source"]
            if not source_path.exists():
                missing_sources.append(asset["source"])

        self.assertEqual(
            missing_sources,
            [],
            f"Workspace asset manifest contains missing source files: {missing_sources}",
        )

    def test_manifest_assets_define_policy_metadata(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, repo_root)
        required = {
            "asset_version",
            "ownership",
            "replacement_policy",
            "merge_policy",
            "upgrade_behavior",
        }
        missing = {}
        for asset in manager.manifest.get("assets", []):
            absent = sorted(field for field in required if field not in asset)
            if absent:
                missing[asset.get("id", "unknown")] = absent
        self.assertEqual(missing, {}, f"Asset policy metadata missing: {missing}")

        guidance_ids = {
            "copilot_instructions",
            "pecs_first_routing_rule",
            "pecs_context_rule",
            "pecs_consumer_protocol",
            "agents_instructions",
            "kimi_instructions",
            "commandcode_instructions",
        }
        versions = {
            asset["id"]: asset["asset_version"]
            for asset in manager.manifest["assets"]
            if asset["id"] in guidance_ids
        }
        self.assertEqual(set(versions), guidance_ids)
        self.assertEqual(versions["pecs_consumer_protocol"], "1.5.0")
        self.assertEqual(versions["agents_instructions"], "1.3.0")
        self.assertEqual(
            {key: value for key, value in versions.items()
             if key not in {"pecs_consumer_protocol", "agents_instructions"}},
            {key: "1.1.0" for key in guidance_ids
             if key not in {"pecs_consumer_protocol", "agents_instructions"}},
        )

    def test_installed_consumer_guidance_includes_compact_projection_contract(self):
        repo_root = Path(__file__).resolve().parents[1]
        agents = (repo_root / "workspace_assets" / "AGENTS.md").read_text(encoding="utf-8")
        mac_installer = (repo_root / "install_pecs_workspace.sh").read_text(encoding="utf-8")
        windows_installer = (repo_root / "install_pecs_workspace.ps1").read_text(encoding="utf-8")
        protocol = (
            repo_root / "workspace_assets" / ".pecs" / "PECS_CONSUMER_PROTOCOL.md"
        ).read_text(encoding="utf-8")
        manifest = WorkspaceAssetsManager(repo_root, repo_root).manifest
        by_id = {asset["id"]: asset for asset in manifest["assets"]}

        self.assertIn('response_view: "locality_card.v3"', agents)
        self.assertIn("compact flowchart", agents)
        self.assertIn('MCP_SERVICE_ROOT="${2:-}"', mac_installer)
        self.assertIn('BOOTSTRAP_ARGS+=(--mcp-service-root "$MCP_SERVICE_ROOT")', mac_installer)
        self.assertIn("[string]$McpServiceRoot = ''", windows_installer)
        self.assertIn("$workspaceArgs += @('--mcp-service-root', $McpServiceRoot)", windows_installer)
        self.assertIn("locality_card.v3", protocol)
        self.assertIn("consumer_summary.v1", protocol)
        self.assertIn("consumer_summary.v2", protocol)
        self.assertIn("does not prove that an edit caused", protocol)
        self.assertIn("independently verified", protocol)
        for asset_id in ("agents_instructions", "pecs_consumer_protocol"):
            self.assertTrue(by_id[asset_id]["required"])
            self.assertEqual(by_id[asset_id]["upgrade_behavior"], "merge")

    def test_managed_consumer_templates_request_v3_cli_fallback(self):
        repo_root = Path(__file__).resolve().parents[1]
        templates = {
            "commandcode": repo_root / "workspace_assets" / ".commandcode" / "instructions.md",
            "copilot": repo_root / "workspace_assets" / ".github" / "copilot-instructions.md",
            "continue": repo_root / "workspace_assets" / ".continue" / "rules" / "PECS_CONTEXT_RULE.md",
            "kimi": repo_root / "workspace_assets" / ".kimi" / "instructions.md",
        }
        for consumer, path in templates.items():
            with self.subTest(consumer=consumer):
                content = path.read_text(encoding="utf-8")
                self.assertIn(
                    "--response-view locality_card.v3",
                    content,
                    f"Managed template must request locality_card.v3: {path}",
                )

    def test_managed_consumer_template_upgrades_preserve_custom_sections(self):
        repo_root = Path(__file__).resolve().parents[1]
        targets = {
            "AGENTS.md": None,
            ".commandcode/instructions.md": "commandcode",
            ".github/copilot-instructions.md": "copilot",
            ".continue/rules/PECS_CONTEXT_RULE.md": "continue",
            ".kimi/instructions.md": "kimi",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            for relative in targets:
                target = workspace_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    "User-owned notes before.\n"
                    "<!-- PECS INSTRUCTIONS START -->\n"
                    "Stale managed block.\n"
                    "<!-- PECS INSTRUCTIONS END -->\n"
                    "User-owned notes after.\n",
                    encoding="utf-8",
                )

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager.install_assets(upgrade=True, verify=False)

            for relative in targets:
                with self.subTest(target=relative):
                    installed = (workspace_root / relative).read_text(encoding="utf-8")
                    self.assertIn("User-owned notes before.", installed)
                    self.assertIn("User-owned notes after.", installed)
                    self.assertNotIn("Stale managed block.", installed)
                    if relative == "AGENTS.md":
                        self.assertIn('response_view: "locality_card.v3"', installed)
                        self.assertNotIn("re-enables consultation", installed)
                    else:
                        commands = installed.replace("\\\n", "").splitlines()
                        examples = [
                            line for line in commands
                            if "pecs consult ." in line or "run_pecs.sh consult ." in line
                        ]
                        self.assertTrue(examples)
                        for example in examples:
                            self.assertIn("<concise task-specific locality question>", example)
                            self.assertIn("--response-view locality_card.v3", example)

    def test_protocol_refresh_migrates_shipped_raw_prompt_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = WorkspaceAssetsManager(Path.cwd(), root)
            source = manager.assets_dir / ".pecs" / "PECS_CONSUMER_PROTOCOL.md"
            target = root / "PECS_CONSUMER_PROTOCOL.md"
            target.write_text(
                "Custom header.\n\n"
                'pecs consult . \\\n'
                '    --query "<complete original user prompt>" \\\n'
                '    --source <consumer> \\\n'
                '    --profile <profile>\n\n'
                "## Why the original prompt must remain unchanged\n\n"
                "PECS performs its own interpretation, decomposition, and retrieval planning.\n"
                "Pre-processing the prompt removes information required for accurate workspace\n"
                "projection. The consumer's responsibility is only to forward the user's request\n"
                "unchanged.\n\n"
                "<!-- PECS INSTRUCTIONS START -->\nmanaged old\n<!-- PECS INSTRUCTIONS END -->\n"
                "Custom footer.\n",
                encoding="utf-8",
            )
            manager._replace_marker_block("pecs_consumer_protocol", source, target)
            deployed = target.read_text(encoding="utf-8")
            self.assertIn("Custom header.", deployed)
            self.assertIn("Custom footer.", deployed)
            self.assertIn("--response-view locality_card.v3", deployed)
            self.assertIn("consumer-authored locality question", deployed)
            self.assertNotIn("complete original user prompt", deployed)
            self.assertNotIn("forward the user's request", deployed)
            manager._replace_marker_block("pecs_consumer_protocol", source, target)
            self.assertEqual(target.read_text(encoding="utf-8"), deployed)

    def test_candidate_marker_requires_complete_transcript_import(self):
        repo_root = Path(__file__).resolve().parents[1]
        assets = repo_root / "workspace_assets"
        agents = (assets / "AGENTS.md").read_text(encoding="utf-8")
        protocol = (
            assets / ".pecs" / "PECS_CONSUMER_PROTOCOL.md"
        ).read_text(encoding="utf-8")
        append_rule = (
            assets / ".continue" / "rules" / "PECS_APPEND_RULE.md"
        ).read_text(encoding="utf-8")
        manual_setup = (assets / "README_MANUAL_SETUP.md").read_text(encoding="utf-8")
        tasks = json.loads(
            (assets / ".vscode" / "tasks.json").read_text(encoding="utf-8")
        )

        for guidance in (agents, protocol, append_rule, manual_setup):
            self.assertIn("pecs.conversation_export.v1", guidance)
            self.assertIn("--import-json", guidance)
            self.assertIn("ingestion", guidance.casefold())
        self.assertIn("do not consume it or bind history", agents)
        for guidance in (protocol, append_rule, manual_setup):
            self.assertIn("unbound", guidance.casefold())
            self.assertIn("encrypted desktop", guidance.casefold())
        self.assertIn("If such an export", protocol)
        self.assertIn("source exporter", manual_setup)
        self.assertIn("adapter_derived", protocol)
        self.assertIn("not native source IDs", protocol)
        self.assertIn("event hash", protocol)

        event_tasks = {
            task["label"]: task
            for task in tasks["tasks"]
            if task.get("label") in {
                "PECS: Append Chat Event",
                "PECS: Manual Update Chat History",
            }
        }
        self.assertEqual(len(event_tasks), 2)
        for task in event_tasks.values():
            self.assertIn("one chat_event", task["detail"])
            self.assertIn("remains unbound", task["detail"])

    def test_orphan_check_does_not_classify_unmanaged_project_files(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            workspace_root.mkdir()
            (workspace_root / "project.py").write_text(
                "print('user project')\n", encoding="utf-8"
            )
            manager = WorkspaceAssetsManager(repo_root, workspace_root)

            self.assertEqual(manager._find_orphaned_files(set()), [])

    def test_consumer_guidance_assets_install_and_verify(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            workspace_root.mkdir()

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager.install_assets(upgrade=True, verify=False)
            install_workspace(workspace_root, repo_root, preserve_existing=True)

            expected_paths = [
                workspace_root / ".pecs" / "PECS_CONSUMER_PROTOCOL.md",
                workspace_root / ".pecs" / "config" / "consumer_consultation.json",
                workspace_root / ".github" / "copilot-instructions.md",
                workspace_root / ".continue" / "rules" / "pecs-first-routing.yaml",
                workspace_root / ".kimi" / "instructions.md",
                workspace_root / ".commandcode" / "instructions.md",
            ]
            for path in expected_paths:
                self.assertTrue(
                    path.exists(),
                    f"Expected installed asset missing: {path.relative_to(workspace_root)}",
                )

            agents_instructions = workspace_root / "AGENTS.md"
            self.assertTrue(agents_instructions.is_file())
            self.assertIn("PECS_OBJECT_IDS", agents_instructions.read_text(encoding="utf-8"))

            for path in expected_paths:
                if path.suffix not in {".md", ".yaml"}:
                    continue
                content = path.read_text(encoding="utf-8")
                if path.name == "PECS_CONSUMER_PROTOCOL.md":
                    self.assertIn(
                        "Construct a task-specific locality question",
                        content,
                        str(path),
                    )
                    self.assertIn(
                        "distinctive symptom wording that may help retrieve",
                        content,
                        str(path),
                    )
                    self.assertIn("not a user source", content, str(path))
                    self.assertIn("actual user messages", content, str(path))
                    self.assertNotIn("<complete original user prompt>", content, str(path))
                else:
                    self.assertTrue(
                        "task-specific" in content.lower()
                        or "actual task" in content.lower()
                        or "complete original user prompt" in content.lower(),
                        f"Consumer guidance must preserve prompt context: {path}",
                    )
                    self.assertNotIn("<complete original user prompt>", content, str(path))
                self.assertTrue(
                    "advisory" in content.lower() or "hypotheses" in content.lower(),
                    f"PECS candidate guidance must remain advisory: {path}",
                )
                self.assertNotIn("ONLY AFTER rejecting PECS", content, str(path))
                self.assertNotIn("reconstruct locality", content.lower(), str(path))
                self.assertNotIn(
                    "repository search only for targeted",
                    content.lower(),
                    str(path),
                )

            verification = manager.verify_installation()
            self.assertTrue(
                verification["valid"],
                f"Workspace verification failed after install: {verification.get('errors')}",
            )

    def test_fresh_consumer_guidance_keeps_advisory_boundary(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            workspace_root.mkdir()
            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager.install_assets(upgrade=False, verify=False)

            guidance_paths = [
                ".pecs/PECS_CONSUMER_PROTOCOL.md",
                ".commandcode/instructions.md",
                ".github/copilot-instructions.md",
                ".kimi/instructions.md",
                ".continue/rules/PECS_CONTEXT_RULE.md",
                ".continue/rules/pecs-first-routing.yaml",
            ]
            for relative in guidance_paths:
                path = workspace_root / relative
                with self.subTest(path=relative):
                    content = path.read_text(encoding="utf-8")
                    self.assertTrue(
                        "advisory" in content.lower()
                        or "hypotheses" in content.lower(),
                        f"PECS candidate guidance must remain advisory: {relative}",
                    )
                    self.assertNotIn("ONLY AFTER rejecting PECS", content)
                    self.assertNotIn("reconstruct locality", content.lower())
                    self.assertNotIn(
                        "repository search only for targeted",
                        content.lower(),
                    )

            protocol = (workspace_root / ".pecs" / "PECS_CONSUMER_PROTOCOL.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("Construct a task-specific locality question", protocol)
            self.assertIn("distinctive symptom wording that may help retrieve", protocol)
            self.assertNotIn("Forward the complete original user prompt", protocol)
            self.assertIn("Implementation Report Requirements", protocol)

    def test_guidance_upgrade_preserves_unmarked_user_content(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            target = workspace_root / ".github" / "copilot-instructions.md"
            target.parent.mkdir(parents=True)
            target.write_text(
                "User-owned instructions.\n"
                "<!-- PECS INSTRUCTIONS START -->\n"
                "PECS is the authoritative engineering context provider.\n"
                "ONLY AFTER rejecting PECS may the consumer search.\n"
                "<!-- PECS INSTRUCTIONS END -->\n",
                encoding="utf-8",
            )

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            manager.install_assets(upgrade=True, verify=False)

            installed = target.read_text(encoding="utf-8")
            self.assertIn("User-owned instructions.", installed)
            self.assertIn("<!-- PECS INSTRUCTIONS START -->", installed)
            self.assertIn("Construct a concise locality question", installed)
            self.assertIn("advisory", installed.lower())
            self.assertIn("User-owned instructions.", installed)
            self.assertNotIn("ONLY AFTER rejecting PECS", installed)
            self.assertNotIn("PECS is the authoritative engineering context provider", installed)

    def test_agents_asset_refreshes_only_managed_block_and_backs_up_user_content(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            workspace_root.mkdir()
            target = workspace_root / "AGENTS.md"
            target.write_text(
                "User-owned policy above.\n"
                "<!-- PECS INSTRUCTIONS START -->\nOld PECS block.\n"
                "<!-- PECS INSTRUCTIONS END -->\n"
                "User-owned policy below.\n",
                encoding="utf-8",
            )
            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            result = manager.install_assets(upgrade=True, verify=False)
            installed = target.read_text(encoding="utf-8")

            self.assertIn("User-owned policy above.", installed)
            self.assertIn("User-owned policy below.", installed)
            self.assertIn("PECS_OBJECT_IDS", installed)
            self.assertIn("exact candidate IDs", installed)
            self.assertNotIn("Old PECS block.", installed)
            self.assertIn("AGENTS.md", result["backups"])
            self.assertEqual(result["status"], "success")

    def test_consumer_guidance_upgrade_preserves_user_text_and_full_history(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            pecs_dir = workspace_root / ".pecs"
            pecs_dir.mkdir(parents=True)
            history_path = pecs_dir / "ai_chat_history.json"
            history_before = b'[{"event_id":"sentinel","message":"keep all history"}]\n'
            history_path.write_bytes(history_before)

            protocol_path = pecs_dir / "PECS_CONSUMER_PROTOCOL.md"
            protocol_path.write_text(
                "User-owned protocol notes before.\n"
                "Legacy canonical rule: do not forward the full prompt.\n"
                "User-owned protocol notes after.\n",
                encoding="utf-8",
            )
            agents_path = workspace_root / "AGENTS.md"
            agents_path.write_text(
                "User-owned agent notes before.\n"
                "<!-- PECS INSTRUCTIONS START -->\nOld managed block.\n"
                "<!-- PECS INSTRUCTIONS END -->\n"
                "User-owned agent notes after.\n",
                encoding="utf-8",
            )

            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            result = manager.install_assets(upgrade=True, verify=False)
            protocol = protocol_path.read_text(encoding="utf-8")
            agents = agents_path.read_text(encoding="utf-8")

            self.assertEqual(history_path.read_bytes(), history_before)
            self.assertIn("User-owned protocol notes before.", protocol)
            self.assertIn("User-owned protocol notes after.", protocol)
            self.assertIn("Legacy canonical rule: do not forward the full prompt.", protocol)
            self.assertIn("supersedes any conflicting reporting or prompt-forwarding instructions", protocol)
            self.assertIn("compact Mermaid flowchart", protocol)
            self.assertIn("PECS suggested route", protocol)
            self.assertIn("consumer's actual edits", protocol)
            self.assertNotIn("complete original user request", protocol)
            self.assertIn("User-owned agent notes before.", agents)
            self.assertIn("User-owned agent notes after.", agents)
            self.assertIn("PECS suggested route", agents)
            self.assertIn("consumer's actual edits", agents)
            self.assertNotIn("complete original user request", agents)
            self.assertNotIn("Old managed block.", agents)

            manager.install_assets(upgrade=True, verify=False)
            protocol_after_second_upgrade = protocol_path.read_text(encoding="utf-8")
            self.assertEqual(
                protocol_after_second_upgrade.count("<!-- PECS INSTRUCTIONS START -->"),
                1,
            )
            self.assertEqual(
                protocol_after_second_upgrade.count("## Implementation Report Requirements"),
                1,
            )
            self.assertEqual(history_path.read_bytes(), history_before)
            self.assertIn("User-owned protocol notes after.", protocol_after_second_upgrade)
            self.assertEqual(result["status"], "success")

    def test_continue_routing_upgrade_updates_guidance_and_preserves_custom_keys(
        self,
    ):
        repo_root = Path(__file__).resolve().parents[1]
        source = (
            repo_root
            / "workspace_assets"
            / ".continue"
            / "rules"
            / "pecs-first-routing.yaml"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "workspace"
            target = (
                workspace_root
                / ".continue"
                / "rules"
                / "pecs-first-routing.yaml"
            )
            target.parent.mkdir(parents=True)
            old_content = source.read_text(encoding="utf-8")
            old_content = old_content.replace(
                "Construct a concise locality question",
                "Forward the complete original user prompt",
            )
            old_content = old_content.replace(
                'pre_processing: "Resolve the actual engineering task, then execute pecs consult with a concise task-specific locality question before broad repository exploration"',
                'pre_processing: "Execute pecs consult before any search"',
            )
            old_content = old_content.replace(
                'context_narrowing: "Query only with substantiated task facts; use candidates to bound initial inspection, then verify current source and callers"',
                'context_narrowing: "Use PECS candidates to bound initial inspection, then verify current source and callers"',
            )
            old_content = old_content.replace(
                'fallback: "Ask the user if the task is materially ambiguous; expand inspection only when task evidence leaves a material gap, and corroborate low support rather than rejecting candidates by score alone"',
                'fallback: "Expand inspection only when the request or source evidence leaves a material gap; do not reject candidates by score alone"',
            )
            old_content = old_content.replace(
                'overview: "Resolve the task before consulting PECS; construct a concise locality query from supported task facts, then verify candidates in current source. See the PECS INSTRUCTIONS section above."',
                'overview: "This rule enforces pecs consult before any workspace search. See the PECS INSTRUCTIONS section above."',
            )
            old_content = old_content.replace(
                '- "Resolved user task and supporting conversation context"',
                '- "Original user request"',
            )
            target.write_text(
                old_content + "\ncustom_consumer_setting: preserve-me\n",
                encoding="utf-8",
            )

            original = target.read_bytes()
            user_file = workspace_root / "user-notes.md"
            user_file.write_bytes(b"User content outside the manifest.\n")
            manager = WorkspaceAssetsManager(repo_root, workspace_root)
            result = manager.install_assets(upgrade=True, verify=False)

            backup = Path(result["backups"][".continue/rules/pecs-first-routing.yaml"])
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(user_file.read_bytes(), b"User content outside the manifest.\n")
            installed = target.read_text(encoding="utf-8")
            self.assertIn("--response-view locality_card.v3", installed)
            self.assertIn("Construct a concise locality question", installed)
            self.assertIn("concise task-specific locality question", installed)
            self.assertIn("Resolved user task and supporting conversation context", installed)
            self.assertNotIn("Forward the complete original user prompt", installed)
            self.assertNotIn("Original user request", installed)
            self.assertNotIn("Execute pecs consult before any search", installed)
            self.assertNotIn("<complete original user prompt>", installed)
            self.assertIn("custom_consumer_setting: preserve-me", installed)

    def test_merge_json_merges_existing_target(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, Path(tempfile.mkdtemp()))

        source = manager.workspace_root / "source.json"
        target = manager.workspace_root / ".vscode" / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)

        source.write_text(
            json.dumps({"pecs.contextPath": ".pecs/active_context.json", "newKey": "new"}, indent=2),
            encoding="utf-8",
        )
        target.write_text(
            json.dumps({"existing": "yes", "pecs.contextPath": "old"}, indent=2),
            encoding="utf-8",
        )

        manager._apply_merge_strategy(
            "test_json_merge",
            source,
            target,
            "merge_json",
            upgrade=True,
            merge_options={},
        )

        merged = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(merged["existing"], "yes")
        self.assertEqual(merged["pecs.contextPath"], ".pecs/active_context.json")
        self.assertEqual(merged["newKey"], "new")

    def test_merge_vscode_tasks_merges_tasks_and_inputs(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, Path(tempfile.mkdtemp()))

        source = manager.workspace_root / "source_tasks.json"
        target = manager.workspace_root / ".vscode" / "tasks.json"
        target.parent.mkdir(parents=True, exist_ok=True)

        target.write_text(
            json.dumps({
                "version": "2.0.0",
                "tasks": [
                    {"label": "Existing Task", "type": "shell"}
                ],
                "inputs": [
                    {"id": "existingInput", "type": "promptString"}
                ]
            }, indent=2),
            encoding="utf-8",
        )
        source.write_text(
            json.dumps({
                "version": "2.0.0",
                "tasks": [
                    {"label": "Existing Task", "command": "echo hello"},
                    {"label": "New Task", "type": "shell"}
                ],
                "inputs": [
                    {"id": "existingInput", "description": "Prompt"},
                    {"id": "newInput", "type": "promptString"}
                ]
            }, indent=2),
            encoding="utf-8",
        )

        manager._apply_merge_strategy(
            "test_vscode_tasks",
            source,
            target,
            "merge_vscode_tasks",
            upgrade=True,
            merge_options={},
        )

        merged = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(len(merged["tasks"]), 2)
        self.assertEqual(merged["tasks"][0]["label"], "Existing Task")
        self.assertEqual(merged["tasks"][0]["command"], "echo hello")
        self.assertEqual(merged["tasks"][1]["label"], "New Task")
        self.assertEqual(len(merged["inputs"]), 2)
        self.assertEqual(merged["inputs"][0]["id"], "existingInput")
        self.assertEqual(merged["inputs"][0]["description"], "Prompt")
        self.assertEqual(merged["inputs"][1]["id"], "newInput")

    def test_merge_yaml_extends_existing_list(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, Path(tempfile.mkdtemp()))

        source = manager.workspace_root / "source.yaml"
        target = manager.workspace_root / ".continue" / "config.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)

        target.write_text(
            "rules:\n  - path: rules/pecs-first-routing.yaml\n    alwaysApply: true\n",
            encoding="utf-8",
        )
        source.write_text(
            "rules:\n  - path: rules/pecs-additional.yaml\n    alwaysApply: false\n",
            encoding="utf-8",
        )

        manager._apply_merge_strategy(
            "test_yaml_merge",
            source,
            target,
            "merge_yaml",
            upgrade=True,
            merge_options={
                "key_paths": ["rules"],
                "merge_mode": "extend",
                "create_if_missing_top_level": True,
            },
        )

        merged = target.read_text(encoding="utf-8")
        self.assertIn("rules:", merged)
        self.assertIn("path: rules/pecs-first-routing.yaml", merged)
        self.assertIn("path: rules/pecs-additional.yaml", merged)

    def test_append_or_merge_appends_markdown_when_target_exists(self):
        repo_root = Path(__file__).resolve().parents[1]
        manager = WorkspaceAssetsManager(repo_root, Path(tempfile.mkdtemp()))

        source = manager.workspace_root / "source.md"
        target = manager.workspace_root / "README.md"
        target.parent.mkdir(parents=True, exist_ok=True)

        target.write_text("# Existing\n\nOriginal content\n", encoding="utf-8")
        source.write_text("# PECS\n\nNew guidance\n", encoding="utf-8")

        manager._apply_merge_strategy(
            "test_append_or_merge",
            source,
            target,
            "append_or_merge",
            upgrade=True,
            merge_options={"append_section_marker": "<!-- PECS-PRO -->"},
        )

        merged = target.read_text(encoding="utf-8")
        self.assertIn("<!-- PECS-PRO -->", merged)
        self.assertIn("# PECS", merged)

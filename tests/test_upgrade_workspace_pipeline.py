import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pecs_pro.upgrade_workspace_pipeline as upgrade_module
from pecs_pro.artifact_provenance import publish_currentness
from pecs_pro.upgrade_workspace_pipeline import UpgradeWorkspacePipeline


class UpgradeWorkspacePipelineTests(unittest.TestCase):
    def test_upgrade_uses_bounded_readiness_window_for_daemon_rebuild(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "parent"
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            pipeline._daemon_launch_started = 1.0
            observed = {}

            def wait_for_health(*args, **kwargs):
                observed.update(kwargs)
                return {"fingerprint": "fixture"}

            with patch(
                "workspace_bridge_cli._wait_for_workspace_daemon_health",
                side_effect=wait_for_health,
            ):
                pipeline._wait_for_daemon_health()

            self.assertEqual(observed.get("timeout_seconds"), 2400)
            self.assertTrue(pipeline._daemon_build_identity_verified)

    def _mock_non_live_upgrade_stages(self, pipeline):
        """Keep the upgrade fixture local; only asset/file handling stays real."""
        pipeline._stop_running_daemon = lambda: None
        pipeline._run_producer_topology_refresh = lambda: {
            "authority": {"lease_id": "fixture", "generation": 1}
        }
        pipeline._run_workspace_bridge = lambda command: {
            "success": True, "returncode": 0
        }
        pipeline._ensure_workspace_graph_and_registry = lambda: None
        pipeline._exercise_query_pipeline = lambda: None
        pipeline._verify_producer_currentness = lambda committed_marker: None
        pipeline._run_verify_workspace = lambda: True
        pipeline._run_doctor = lambda: True
        pipeline._run_canonical_verification = lambda: {"valid": True}

    def test_mocked_upgrade_preserves_history_continuity_child_and_agents_text(
        self,
    ):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir) / "parent"
            child_root = workspace_root / "Beta 2"
            parent_pecs = workspace_root / ".pecs"
            continuity = parent_pecs / "continuity"
            child_pecs = child_root / ".pecs"
            child_source = child_root / "src" / "child_module.py"
            for directory in (continuity, child_pecs, child_source.parent):
                directory.mkdir(parents=True, exist_ok=True)

            parent_history = (
                b'[\n'
                b'  {"event_id":"user-1","source":"codex","role":"user",'
                b'"message":"preserve original report","thread_id":"thread-a"},\n'
                b'  {"event_id":"assistant-1","source":"codex","role":"assistant",'
                b'"message":"verified follow-up","reply_to":"user-1"}\n'
                b']\n'
            )
            parent_history_path = parent_pecs / "ai_chat_history.json"
            parent_history_path.write_bytes(parent_history)

            continuity_bytes = {
                "architectural_decisions.md": (
                    b"# Decisions\n\nKeep the existing source of truth.\n"
                ),
                "current_workspace_focus.md": (
                    b"# Focus\n\nRetain nested Beta 2 scope.\n"
                ),
                "unresolved_tensions.md": (
                    b"# Open items\n\nNo child-history promotion.\n"
                ),
            }
            for name, content in continuity_bytes.items():
                (continuity / name).write_bytes(content)

            child_sentinels = {
                child_source: b"def child_entry():\n    return 'untouched'\n",
                child_root / "AGENTS.md": b"Child-owned instructions.\n",
                child_pecs / "ai_chat_history.json": (
                    b'[{"event_id":"child-history","scope":"Beta 2"}]\n'
                ),
                child_pecs / "continuity" / "current_workspace_focus.md": (
                    b"Child-only continuity state.\n"
                ),
            }
            for path, content in child_sentinels.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)

            agents_path = workspace_root / "AGENTS.md"
            agents_before = (
                b"User-owned instructions above.\n"
                b"<!-- PECS INSTRUCTIONS START -->\nOld managed block.\n"
                b"<!-- PECS INSTRUCTIONS END -->\n"
                b"User-owned instructions below.\n"
            )
            agents_path.write_bytes(agents_before)

            service_root = workspace_root.parent
            pipeline = UpgradeWorkspacePipeline(
                workspace_root, repo_root, mcp_service_root=service_root
            )
            self._mock_non_live_upgrade_stages(pipeline)
            pipeline._start_workspace_daemon = lambda: None
            pipeline._wait_for_daemon_health = lambda: setattr(
                pipeline,
                "_daemon_build_identity_verified",
                {
                    "install_root": str(repo_root.resolve()),
                    "version": "synthetic",
                    "fingerprint": "synthetic-build",
                },
            )

            install_args = {}
            with patch.object(
                upgrade_module,
                "install_workspace",
                lambda *args, **kwargs: install_args.update(
                    workspace=args[0], service_root=kwargs.get("mcp_service_root")
                ),
            ):
                report = pipeline.run()

            self.assertTrue(report.success)
            self.assertEqual(install_args["workspace"], workspace_root.resolve())
            self.assertEqual(install_args["service_root"], service_root.resolve())
            self.assertEqual(parent_history_path.read_bytes(), parent_history)
            for name, content in continuity_bytes.items():
                self.assertEqual((continuity / name).read_bytes(), content)
            for path, content in child_sentinels.items():
                self.assertEqual(path.read_bytes(), content)

            refreshed_agents = agents_path.read_text(encoding="utf-8")
            self.assertIn("User-owned instructions above.", refreshed_agents)
            self.assertIn("User-owned instructions below.", refreshed_agents)
            self.assertIn("PECS_OBJECT_IDS", refreshed_agents)
            self.assertNotIn("Old managed block.", refreshed_agents)
            self.assertIn("AGENTS.md", report.merged_files)
            backups = list((parent_pecs / "backups").glob("AGENTS.md__*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), agents_before)

    def test_upgrade_rejects_stale_or_missing_restarted_daemon_identity(self):
        import workspace_bridge_cli
        from pecs_pro.artifact_provenance import producer_identity

        repo_root = Path.cwd()
        real_wait = workspace_bridge_cli._wait_for_workspace_daemon_health

        def bounded_wait(workspace_root, repo_root, launched_after, timeout_seconds=60):
            return real_wait(
                workspace_root, repo_root, launched_after, timeout_seconds=0.05
            )

        for mode in ("stale", "missing"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmpdir:
                workspace_root = Path(tmpdir) / "parent"
                (workspace_root / ".pecs").mkdir(parents=True)
                pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
                self._mock_non_live_upgrade_stages(pipeline)

                def write_synthetic_daemon_health():
                    identity = producer_identity(repo_root)
                    if mode == "stale":
                        identity["fingerprint"] = "stale-build"
                    health = {
                        "status": "healthy",
                        "continuity_ready": True,
                        "authority_current": True,
                        "producer_currentness": {"current": True},
                    }
                    if mode == "stale":
                        health["producer_build_identity"] = identity
                    (workspace_root / ".pecs" / "daemon_health.json").write_text(
                        json.dumps(health), encoding="utf-8"
                    )
                    (workspace_root / ".pecs" / "daemon.pid").write_text(
                        str(os.getpid()), encoding="utf-8"
                    )

                pipeline._start_workspace_daemon = write_synthetic_daemon_health
                message = (
                    "build identity"
                    if mode == "stale"
                    else "did not report a producer build identity"
                )
                with (
                    patch.object(
                        workspace_bridge_cli,
                        "_wait_for_workspace_daemon_health",
                        side_effect=bounded_wait,
                    ),
                    patch.object(
                        workspace_bridge_cli, "_is_process_running", return_value=True
                    ),
                    patch.object(
                        upgrade_module, "install_workspace", lambda *args, **kwargs: None
                    ),
                ):
                    with self.assertRaisesRegex(RuntimeError, message):
                        pipeline.run()
                self.assertIsNone(pipeline._daemon_build_identity_verified)

    def test_inspect_workspace_populates_plan_fields(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            plan = pipeline.inspect_workspace()

            self.assertIsNotNone(plan.installed_version)
            self.assertEqual(plan.installer_version, plan.installed_version)
            self.assertIn(".github/copilot-instructions.md", plan.managed_asset_status)
            self.assertIsInstance(plan.generated_artifact_status, dict)
            self.assertIn("copilot", plan.consumer_config_present)
            self.assertIsInstance(plan.legacy_artifacts, list)

    def test_classify_artifacts_assigns_expected_labels(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            plan = pipeline.inspect_workspace()
            plan = pipeline.classify_artifacts(plan)

            self.assertIn(".github/copilot-instructions.md", plan.classified_artifacts)
            self.assertIn("AGENTS.md", plan.classified_artifacts)
            self.assertEqual(plan.classified_artifacts["AGENTS.md"], "MERGE")
            self.assertEqual(plan.classified_artifacts[".github/copilot-instructions.md"], "MERGE")
            self.assertIn(".pecs/active_context.json", plan.classified_artifacts)
            self.assertEqual(plan.classified_artifacts[".pecs/active_context.json"], "REGENERATE")

    def test_run_pipeline_reuses_existing_logic(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            pipeline.manager.install_assets = lambda upgrade, verify: {
                "warnings": [],
                "status": "success",
            }
            pipeline._stop_running_daemon = lambda: None
            pipeline._run_producer_topology_refresh = lambda: None
            pipeline._run_workspace_bridge = lambda command: {"success": True}
            pipeline._ensure_workspace_graph_and_registry = lambda: None
            pipeline._exercise_query_pipeline = lambda: None
            pipeline._verify_producer_currentness = lambda committed_marker: None
            pipeline._start_workspace_daemon = lambda: None
            pipeline._wait_for_daemon_health = lambda: setattr(
                pipeline, "_daemon_build_identity_verified",
                {"install_root": str(repo_root), "version": "test", "fingerprint": "fixture"},
            )
            pipeline._run_verify_workspace = lambda: True
            pipeline._run_doctor = lambda: True
            upgrade_module.install_workspace = lambda *args, **kwargs: None
            canonical = {"valid": True, "checks": {"workspace_health": True}}
            with patch.object(pipeline, "_run_canonical_verification", return_value=canonical) as verify:
                report = pipeline.run()

            verify.assert_called_once_with()
            self.assertEqual(report.canonical_verification, canonical)
            self.assertTrue(report.validation_results["legacy_validate"])
            self.assertTrue(report.success)
            self.assertTrue(report.validation_results["daemon_build_identity"]["verified"])
            self.assertEqual(
                Path(report.rollback_location).resolve(),
                (workspace_root / ".pecs" / "backups").resolve(),
            )
            self.assertIn(".github/copilot-instructions.md", report.merged_files)

    def test_upgrade_stops_before_assets_and_starts_after_current_refresh(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            events = []
            pipeline.manager.install_assets = lambda **kwargs: events.append("assets") or {
                "warnings": [], "status": "success"
            }
            pipeline._stop_running_daemon = lambda: events.append("stop")
            pipeline._run_producer_topology_refresh = lambda: events.append("producer")
            pipeline._run_workspace_bridge = lambda command: events.append(command) or {"success": True}
            pipeline._ensure_workspace_graph_and_registry = lambda: events.append("graph")
            pipeline._exercise_query_pipeline = lambda: events.append("query")
            pipeline._verify_producer_currentness = lambda committed_marker: events.append("verify-current")
            pipeline._start_workspace_daemon = lambda: events.append("start")
            pipeline._wait_for_daemon_health = lambda: (
                events.append("ready"),
                setattr(
                    pipeline, "_daemon_build_identity_verified",
                    {"install_root": str(repo_root), "version": "test", "fingerprint": "fixture"},
                ),
            )
            pipeline._run_verify_workspace = lambda: True
            pipeline._run_doctor = lambda: True
            pipeline._run_canonical_verification = lambda: {"valid": True}

            with patch.object(upgrade_module, "install_workspace", lambda *args, **kwargs: events.append("integration")):
                report = pipeline.run()

            self.assertTrue(report.success)
            self.assertTrue(report.validation_results["daemon_build_identity"]["verified"])
            self.assertLess(events.index("stop"), events.index("assets"))
            self.assertLess(events.index("assets"), events.index("producer"))
            self.assertLess(events.index("producer"), events.index("verify-current"))
            self.assertLess(events.index("verify-current"), events.index("start"))
            self.assertLess(events.index("start"), events.index("ready"))

    def test_upgrade_pipeline_detects_stale_local_runtime_copy(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            stale_runtime_dir = workspace_root / ".pecs" / "pecs_pro"
            stale_egg_info_dir = workspace_root / ".pecs" / "pecs_pro.egg-info"
            stale_runtime_dir.mkdir(parents=True, exist_ok=True)
            stale_egg_info_dir.mkdir(parents=True, exist_ok=True)

            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            plan = pipeline.inspect_workspace()

            self.assertIn(".pecs/pecs_pro", plan.stale_workspace_runtime_paths)
            self.assertIn(".pecs/pecs_pro.egg-info", plan.stale_workspace_runtime_paths)

    def test_obsolete_cleanup_backs_up_only_explicitly_listed_paths(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            legacy = workspace_root / "pecs_lite"
            legacy.mkdir()
            (legacy / "old_runtime.py").write_text("legacy", encoding="utf-8")
            unrelated = workspace_root / "user_notes.txt"
            unrelated.write_text("keep", encoding="utf-8")

            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            pipeline.plan = pipeline.inspect_workspace()
            pipeline.plan.legacy_artifacts = ["pecs_lite"]

            removed = pipeline._perform_obsolete_cleanup()

            self.assertEqual(removed, ["pecs_lite"])
            self.assertFalse(legacy.exists())
            self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep")
            backups = list((workspace_root / ".pecs" / "backups").glob("stale_obsolete_pecs_lite_*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(
                (backups[0] / "old_runtime.py").read_text(encoding="utf-8"),
                "legacy",
            )

    def test_rejected_source_checkout_upgrade_leaves_daemon_running(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "pecs_pro.egg-info").mkdir()
            pipeline = UpgradeWorkspacePipeline(workspace, Path.cwd())

            with patch.object(pipeline, "_stop_running_daemon") as stop_daemon:
                with self.assertRaisesRegex(ValueError, "Cannot install into PECS-PRO repository itself"):
                    pipeline.run()
            stop_daemon.assert_not_called()

    def test_legacy_retirement_preserves_a_differently_cased_directory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            current = workspace / "PECS_LITE"
            current.mkdir()
            sentinel = current / "keep.py"
            sentinel.write_text("preserve", encoding="utf-8")
            legacy = workspace / "pecs_lite"
            exists = Path.exists

            def exists_with_case_alias(path):
                return exists(current) if path.name == legacy.name and path.parent == workspace else exists(path)

            pipeline = UpgradeWorkspacePipeline(workspace, Path.cwd())
            with patch.object(Path, "exists", exists_with_case_alias):
                self.assertNotIn("pecs_lite", pipeline.inspect_workspace().legacy_artifacts)
                result = upgrade_module.retire_obsolete_workspace_assets(workspace, ["pecs_lite"])

            self.assertEqual(result, {"removed": [], "errors": []})
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")
            self.assertFalse((workspace / ".pecs" / "backups").exists())

    def test_repeated_obsolete_retirement_keeps_distinct_rollback_copies(self):
        class FixedMoment:
            def __init__(self, microseconds):
                self.microseconds = microseconds

            def strftime(self, format_string):
                if "%f" in format_string:
                    return "20261121_121314_" + self.microseconds
                return "20261121_121314"

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            target = workspace_root / "old-guidance.md"
            with patch("datetime.datetime") as datetime_class:
                datetime_class.now.side_effect = [
                    FixedMoment("000001"), FixedMoment("000002")
                ]
                target.write_text("first revision", encoding="utf-8")
                first = upgrade_module.retire_obsolete_workspace_assets(
                    workspace_root, ["old-guidance.md"]
                )
                target.write_text("second revision", encoding="utf-8")
                second = upgrade_module.retire_obsolete_workspace_assets(
                    workspace_root, ["old-guidance.md"]
                )

            self.assertEqual(first["removed"], ["old-guidance.md"])
            self.assertEqual(second["removed"], ["old-guidance.md"])
            backups = sorted((workspace_root / ".pecs" / "backups").glob(
                "stale_obsolete_old-guidance.md_*"
            ))
            self.assertEqual(len(backups), 2)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "first revision")
            self.assertEqual(backups[1].read_text(encoding="utf-8"), "second revision")

    def test_obsolete_cleanup_failure_is_reported_and_prevents_success(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            legacy = workspace_root / "docs" / "README_ALPHA1.md"
            legacy.parent.mkdir()
            legacy.write_text("old guide", encoding="utf-8")
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            pipeline._stop_running_daemon = lambda: None
            pipeline.manager.install_assets = lambda **kwargs: {
                "warnings": [], "status": "success"
            }
            pipeline._run_producer_topology_refresh = lambda: None
            pipeline._run_workspace_bridge = lambda command: {"success": True}
            pipeline._ensure_workspace_graph_and_registry = lambda: None
            pipeline._exercise_query_pipeline = lambda: None
            pipeline._verify_producer_currentness = lambda committed_marker: None
            pipeline._start_workspace_daemon = lambda: None
            pipeline._wait_for_daemon_health = lambda: None
            pipeline._run_verify_workspace = lambda: True
            pipeline._run_doctor = lambda: True
            pipeline._run_canonical_verification = lambda: {"valid": True}

            with patch.object(
                upgrade_module.shutil, "copy2", side_effect=OSError("backup denied")
            ), patch.object(upgrade_module, "install_workspace", lambda *a, **k: None):
                report = pipeline.run()

            self.assertFalse(report.success)
            self.assertTrue(legacy.exists())
            self.assertTrue(any("Could not safely retire obsolete asset" in warning
                                for warning in report.warnings))

    def test_obsolete_cleanup_does_not_follow_symlink_into_user_data(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            workspace_root = base / "workspace"
            workspace_root.mkdir()
            external = base / "user_data"
            external.mkdir()
            sentinel = external / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            (workspace_root / "pecs_lite").symlink_to(external, target_is_directory=True)

            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            pipeline.plan = pipeline.inspect_workspace()
            pipeline.plan.legacy_artifacts = ["pecs_lite"]

            removed = pipeline._perform_obsolete_cleanup()

            self.assertEqual(removed, [])
            self.assertTrue((workspace_root / "pecs_lite").is_symlink())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertTrue(pipeline._obsolete_cleanup_errors)

    def test_upgrade_pipeline_reads_install_root_binding(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            config_dir = workspace_root / ".pecs" / "config"
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "install_root.json").write_text(
                json.dumps({"install_root": str(repo_root.resolve())}),
                encoding="utf-8",
            )

            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            plan = pipeline.inspect_workspace()

            self.assertEqual(plan.workspace_install_root, repo_root.resolve())
            self.assertTrue(plan.workspace_install_root_matches_repo_root)

    def test_verify_accepts_generation_bound_committed_marker(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir).resolve()
            pecs_dir = workspace_root / ".pecs"
            pecs_dir.mkdir()
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            (pecs_dir / "locality_index.json").write_text(
                json.dumps({"PECS_ID:module.example": {"file": "example.py"}}),
                encoding="utf-8",
            )
            (pecs_dir / "topology_compact.json").write_text(
                json.dumps({"entrypoints": ["PECS_ID:module.example"], "edges": []}),
                encoding="utf-8",
            )
            authority = {
                "lease_id": "lease-1",
                "generation": 11,
                "kind": "maintenance",
                "workspace_root": str(workspace_root),
                "pid": 1,
                "process_start_identity": "start-1",
            }
            marker = publish_currentness(workspace_root, repo_root, authority=authority)

            pipeline._verify_producer_currentness(marker)

            self.assertEqual(marker["schema"], "pecs.producer_currentness.v2")
            self.assertEqual(marker["producer"]["install_root"], str(repo_root.resolve()))
            self.assertEqual(marker["authority"]["generation"], 11)
            self.assertIn("locality_index.json", marker["artifacts"])

    def test_verify_rejects_marker_without_maintenance_authority(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir).resolve()
            pecs_dir = workspace_root / ".pecs"
            pecs_dir.mkdir()
            pipeline = UpgradeWorkspacePipeline(workspace_root, repo_root)
            for filename, payload in (
                ("locality_index.json", {"PECS_ID:module.example": {"file": "example.py"}}),
                ("topology_compact.json", {"entrypoints": ["PECS_ID:module.example"], "edges": []}),
            ):
                (pecs_dir / filename).write_text(json.dumps(payload), encoding="utf-8")
            authority = {
                "lease_id": "lease-1",
                "generation": 11,
                "kind": "maintenance",
                "workspace_root": str(workspace_root),
                "pid": 1,
                "process_start_identity": "start-1",
            }
            committed = publish_currentness(workspace_root, repo_root, authority=authority)
            # Replace the on-disk marker with an authority-less legacy marker.
            publish_currentness(workspace_root, repo_root)

            with self.assertRaises(RuntimeError):
                pipeline._verify_producer_currentness(committed)


if __name__ == "__main__":
    unittest.main()

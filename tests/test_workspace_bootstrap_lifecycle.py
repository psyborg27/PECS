from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import workspace_bridge_cli as cli
from pecs_pro.artifact_provenance import producer_identity


class WorkspaceBootstrapLifecycleTests(unittest.TestCase):
    def test_bootstrap_cli_accepts_optional_mcp_service_root_and_preserves_default(self):
        target = "/tmp/target workspace"
        service = "/tmp/project root"
        for command, extra, expected in (
            ("bootstrap-workspace", ["--mcp-service-root", service], service),
            ("bootstrap-workspace", [], ""),
            ("setup-workspace", ["--mcp-service-root", service], service),
            ("upgrade-workspace", ["--mcp-service-root", service], service),
            ("upgrade-workspace", [], ""),
        ):
            with self.subTest(command=command, extra=extra):
                captured = {}
                with (
                    patch.object(sys, "argv", ["workspace_bridge_cli", command, target, *extra]),
                    patch.object(cli, f"_cmd_{'upgrade_workspace' if command == 'upgrade-workspace' else 'bootstrap_workspace'}",
                                 side_effect=lambda args: captured.update(vars(args))),
                ):
                    cli.main()
                self.assertEqual(captured["mcp_service_root"], expected)
                self.assertEqual(captured["workspace_root"], target)

    def test_source_identity_diagnostic_is_opt_in_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            (workspace / ".pecs").mkdir()
            projection = {"candidates": [], "status": "partial"}
            identities = [
                "auto_toc_camlt.py::_extract_with_opencv_grid|ad77bee72af6d13ca2381303c636d349460d8fe489933de7795bac7656d7ccbf",
                "Qt/auto_toc_dialog_rewrite.py::AutoTOCDialog._is_full_opencv_for_pages|8eb910cc2be4d0e67d2eb120dba0d716e436fd8756c1f54f2be86450c614d3d7",
            ]
            trace = cli._source_identity_diagnostic(workspace, projection, identities)
            self.assertTrue(trace["opt_in"])
            self.assertEqual(set(trace["identities"]), set(identities))
            for stages in trace["identities"].values():
                self.assertEqual(
                    set(stages),
                    {
                        "discovery",
                        "manifest_ordering",
                        "materialization",
                        "validation",
                        "selection",
                        "compaction",
                        "collection_lanes",
                    },
                )
                self.assertIn("absent from the returned same-run manifest", stages["discovery"]["reason"])
                self.assertEqual(stages["discovery"]["disposition"], "not_retained")
                self.assertEqual(stages["manifest_ordering"]["disposition"], "not_reached")
            self.assertNotIn("source_identity_diagnostic", projection)

    def test_source_identity_diagnostic_uses_same_run_manifest(self):
        workspace = Path("/service/workspace")
        identity = "/service/workspace/Beta 2/ocr_workspace/services/ocr_execution_service.py::OCRExecutionService._compose_force_ocr_final_pdf|" + "a" * 64
        target = {
            "candidate_id": "PECS_SOURCE_ID:target",
            "node_id": "PECS_SOURCE_ID:target",
            "file": "Beta 2/ocr_workspace/services/ocr_execution_service.py",
            "symbol_name": "OCRExecutionService._compose_force_ocr_final_pdf",
            "source_sha256": "a" * 64,
            "line_range": {"start": 1980, "end": 2082},
            "materialization_state": "unvalidated_deferred",
            "recommendation": False,
        }
        projection = {
            "source_candidate_manifest": [{"candidate_id": "other", "file": "other.py", "symbol_name": "other"}, target],
            "source_candidate_manifest_summary": {"eligible": 28, "materialized": 12, "deferred_unvalidated": 16},
            "source_candidates": [],
            "candidates": [],
            "human_readable_projection": "No candidate selected",
        }

        trace = cli._source_identity_diagnostic(workspace, projection, [identity])
        stages = trace["identities"][identity]
        self.assertEqual(stages["discovery"]["disposition"], "retained")
        self.assertEqual(stages["manifest_ordering"]["rank"], 2)
        self.assertEqual(stages["materialization"]["disposition"], "deferred")
        self.assertEqual(stages["validation"]["disposition"], "not_reached")
        self.assertEqual(stages["selection"]["disposition"], "not_selected")
        self.assertEqual(stages["compaction"]["disposition"], "omitted")
        self.assertEqual(stages["materialization"]["evidence"][0]["line_range"], {"start": 1980, "end": 2082})

        projection["human_readable_projection"] = (
            "1. advisory: Beta 2/ocr_workspace/services/ocr_execution_service.py:1980-2082 "
            "-> OCRExecutionService._compose_force_ocr_final_pdf"
        )
        card_trace = cli._source_identity_diagnostic(workspace, projection, [identity])
        card_stages = card_trace["identities"][identity]
        self.assertEqual(card_stages["selection"]["disposition"], "selected")
        self.assertEqual(card_stages["selection"]["rank"], 1)
        self.assertEqual(card_stages["selection"]["contributing_lane"], "not_recorded")
        self.assertEqual(card_stages["compaction"]["disposition"], "present")

    def test_deferred_manifest_and_runtime_target_are_traced_as_separate_lanes(self):
        workspace = Path("/service/workspace")
        digest = "a" * 64
        identity = f"auto_toc_camlt.py::_validate_page_sequence|{digest}"
        manifest_row = {
            "candidate_id": "PECS_SOURCE_ID:validator",
            "file": "auto_toc_camlt.py",
            "symbol_name": "_validate_page_sequence",
            "source_sha256": digest,
            "line_range": {"start": 100, "end": 140},
            "materialization_state": "unvalidated_deferred",
            "source_behavior_evidence": {},
            "same_scope_graph_support": False,
            "matched_functional_actions": [],
            "matched_functional_subjects": [],
            "matched_query_concepts": ["page"],
            "matched_context_dimensions": ["function"],
            "lightweight_score": 1,
        }
        runtime_row = {
            "candidate_id": "PECS_ID:validator",
            "node_id": "PECS_ID:validator",
            "file": "auto_toc_camlt.py",
            "symbol_name": "_validate_page_sequence",
            "probable_method": "_validate_page_sequence",
            "node_type": "function",
            "source_sha256": digest,
            "line_range": {"start": 100, "end": 140},
            "integrity": "pass",
            "source_currentness": "observed_current_at_consultation",
            "source_pointer": {
                "workspace_root": str(workspace),
                "file": "auto_toc_camlt.py",
                "source_sha256": digest,
                "line_range": {"start": 100, "end": 140},
            },
            "evidence_score": {"value": 0.6},
            "matched_query_terms": ["page"],
        }
        projection = {
            "canonical_query": {"issue": "Where is _validate_page_sequence implemented?"},
            "source_candidate_manifest": [manifest_row],
            "source_candidate_manifest_summary": {
                "materialized": 12, "deferred_unvalidated": 20,
            },
            "source_candidates": [],
            "runtime_targets": [runtime_row],
            "advisory_localities": [],
            "human_readable_projection": (
                "1. auto_toc_camlt.py:100-140 -> _validate_page_sequence"
            ),
        }

        stages = cli._source_identity_diagnostic(
            workspace, projection, [identity],
        )["identities"][identity]
        self.assertEqual(stages["manifest_ordering"]["rank"], 1)
        self.assertEqual(stages["materialization"]["disposition"], "deferred")
        self.assertEqual(stages["validation"]["disposition"], "not_reached")
        self.assertEqual(
            stages["collection_lanes"]["source_candidates"]["disposition"],
            "not_present",
        )
        runtime_lane = stages["collection_lanes"]["runtime_targets"]
        self.assertEqual(runtime_lane["disposition"], "present")
        self.assertEqual(runtime_lane["candidate"]["validation"]["state"], "pass")
        self.assertEqual(stages["selection"]["rank"], 1)
        self.assertEqual(stages["selection"]["contributing_lane"], "runtime_targets")
        self.assertEqual(stages["selection"]["disposition"], "selected")
        self.assertEqual(stages["compaction"]["disposition"], "present")
        manifest_keys = stages["collection_lanes"]["source_candidate_manifest"]["candidate"]["manifest_rank_features"]
        self.assertEqual(manifest_keys["contextual_behavior"]["state"], "not_recorded")
        self.assertIsNone(manifest_keys["contextual_behavior"]["effective_sort_value"])
        self.assertEqual(manifest_keys["nested_copy_role"]["state"], "not_recorded")
        self.assertEqual(manifest_keys["lexical_context"]["state"], "available")

    def test_source_identity_diagnostic_keeps_physical_copies_distinct(self):
        workspace = Path("/service/workspace")
        symbol = "_validate_page_sequence"
        parent = {"file": "auto_toc_camlt.py", "symbol_name": symbol, "source_sha256": "a" * 64}
        backup = {**parent, "file": "Beta 2/auto-toc-extras/00.auto_toc_camlt.py"}
        copy = {**parent, "file": "Beta 2/auto_toc_camlt.py"}
        outside = {**parent, "file": "/external/workspace/auto_toc_camlt.py"}
        identity = f"auto_toc_camlt.py::{symbol}|{parent['source_sha256']}"
        absolute_identity = f"{workspace}/{identity}"
        projection = {
            "source_candidate_manifest": [backup, copy, outside, parent],
            "source_candidates": [backup, copy, outside],
            "candidates": [backup, copy, outside],
            "human_readable_projection": (
                f"1. {backup['file']}:1-2 -> {symbol}\n"
                f"2. {copy['file']}:1-2 -> {symbol}\n"
                f"3. {outside['file']}:1-2 -> {symbol}"
            ),
        }

        for requested in (identity, absolute_identity):
            with self.subTest(requested=requested):
                stages = cli._source_identity_diagnostic(workspace, projection, [requested])["identities"][requested]
                self.assertEqual(stages["manifest_ordering"]["rank"], 4)
                self.assertEqual(stages["materialization"]["disposition"], "not_established")
                self.assertEqual(stages["selection"]["disposition"], "not_selected")
                self.assertEqual(stages["compaction"]["disposition"], "omitted")

        projection["source_candidates"] = [{**parent, "file": str(workspace / parent["file"])}]
        projection["human_readable_projection"] = f"{workspace}/{parent['file']}:1-2 -> {symbol}"
        stages = cli._source_identity_diagnostic(workspace, projection, [identity])["identities"][identity]
        self.assertEqual(stages["materialization"]["disposition"], "materialized")
        self.assertEqual(stages["compaction"]["disposition"], "present")

    def test_start_restores_pid_for_live_authority_without_relaunch(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            pecs = workspace / ".pecs"
            pecs.mkdir()
            from pecs_pro.daemon_authority import WorkspaceAuthority

            lease = WorkspaceAuthority(workspace, Path.cwd(), "daemon")
            self.assertTrue(lease.acquire("producer"))
            try:
                with patch.object(
                    __import__("pecs_pro.daemon_authority", fromlist=["daemon_authority"]),
                    "discover_workspace_daemons",
                    return_value=[],
                ), patch.object(cli.subprocess, "Popen") as popen:
                    cli._start_workspace_daemon(workspace)
                self.assertEqual(
                    (pecs / "daemon.pid").read_text(encoding="utf-8"),
                    str(lease.record["pid"]),
                )
                popen.assert_not_called()
            finally:
                lease.release()

    def test_bootstrap_stops_before_replacement_and_verifies_new_daemon(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            workspace.mkdir(exist_ok=True)
            legacy = workspace / "pecs_lite" / "old_runtime.py"
            legacy.parent.mkdir()
            legacy.write_text("deprecated", encoding="utf-8")
            manager = type("Manager", (), {})()
            events = []
            retire_real = cli.retire_obsolete_workspace_assets
            manager.install_assets = lambda **kwargs: events.append("assets") or {
                "status": "success", "installed_assets": [], "errors": [],
            }
            manager.verify_installation = lambda: events.append("verify") or {
                "valid": True, "errors": [],
            }
            args = argparse.Namespace(
                workspace_root=str(workspace), repo_root=str(Path.cwd()), preserve=True,
                mcp_service_root=str(workspace.parent),
            )
            observed = {}
            with (
                patch.object(cli, "print_install_root_guidance"),
                patch.object(cli, "validate_dependencies", return_value={}),
                patch.object(cli, "_stop_workspace_daemon_for_asset_refresh",
                             side_effect=lambda root: events.append("stop")),
                patch.object(cli, "WorkspaceAssetsManager", return_value=manager),
                patch.object(cli, "_append_lifecycle_record"),
                patch.object(
                    cli,
                    "retire_obsolete_workspace_assets",
                    side_effect=lambda root: events.append("retire") or retire_real(root),
                ),
                patch.object(cli, "install_workspace",
                             side_effect=lambda *a, **k: (observed.update(k), events.append("bindings"))),
                patch.object(cli, "_start_workspace_daemon",
                             side_effect=lambda root: (observed.update(daemon_root=root), events.append("start"))),
                patch.object(cli, "_wait_for_workspace_daemon_health",
                             side_effect=lambda *a, **k: events.append("ready")),
                patch.object(cli, "_run_workspace_bridge",
                             side_effect=lambda *a, **k: events.append("refresh")),
                patch.object(cli, "_run_canonical_verification_or_exit",
                             side_effect=lambda *a, **k: events.append("canonical")),
            ):
                cli._cmd_bootstrap_workspace(args)

            self.assertEqual(
                events,
                ["stop", "assets", "retire", "bindings", "start", "ready",
                 "refresh", "verify", "canonical"],
            )
            self.assertFalse((workspace / "pecs_lite").exists())
            self.assertEqual(observed["mcp_service_root"], workspace.parent.resolve())
            self.assertEqual(observed["daemon_root"], workspace.resolve())
            backups = list((workspace / ".pecs" / "backups").glob(
                "stale_obsolete_pecs_lite_*"
            ))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "old_runtime.py").read_text(), "deprecated")

    def test_bootstrap_aborts_before_start_when_legacy_retirement_is_unsafe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            manager = type("Manager", (), {})()
            manager.install_assets = lambda **kwargs: {
                "status": "success", "installed_assets": [], "errors": [],
            }
            args = argparse.Namespace(
                workspace_root=str(workspace), repo_root=str(Path.cwd()), preserve=True
            )
            events = []
            with (
                patch.object(cli, "print_install_root_guidance"),
                patch.object(cli, "validate_dependencies", return_value={}),
                patch.object(cli, "_stop_workspace_daemon_for_asset_refresh"),
                patch.object(cli, "WorkspaceAssetsManager", return_value=manager),
                patch.object(cli, "_append_lifecycle_record"),
                patch.object(
                    cli,
                    "retire_obsolete_workspace_assets",
                    return_value={"removed": [], "errors": ["backup failed"]},
                ),
                patch.object(cli, "_start_workspace_daemon", side_effect=lambda root: events.append("start")),
            ):
                with self.assertRaises(SystemExit) as raised:
                    cli._cmd_bootstrap_workspace(args)
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(events, [])

    def test_stop_helper_removes_stale_health_after_confirmed_stop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            pecs = workspace / ".pecs"
            pecs.mkdir()
            health = pecs / "daemon_health.json"
            health.write_text('{"status":"healthy"}', encoding="utf-8")
            with (
                patch.object(cli, "_stop_workspace_daemon") as stop,
                patch("pecs_pro.daemon_authority.discover_workspace_daemons", return_value=[]),
            ):
                cli._stop_workspace_daemon_for_asset_refresh(workspace)
            stop.assert_called_once_with(workspace)
            self.assertFalse(health.exists())

    def test_stop_helper_fails_before_refresh_if_live_pid_remains(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / ".pecs").mkdir()
            with (
                patch.object(cli, "_stop_workspace_daemon"),
                patch.object(cli, "_read_pid_file", return_value=32123),
                patch.object(cli, "_is_process_running", return_value=True),
            ):
                with self.assertRaisesRegex(RuntimeError, "before asset changes"):
                    cli._stop_workspace_daemon_for_asset_refresh(workspace)

    def test_fresh_healthy_daemon_must_report_expected_build_identity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            pecs = workspace / ".pecs"
            pecs.mkdir()
            health = {
                "status": "healthy",
                "continuity_ready": True,
                "authority_current": True,
                "producer_currentness": {"current": True},
                "producer_build_identity": producer_identity(Path.cwd()),
            }
            (pecs / "daemon_health.json").write_text(json.dumps(health), encoding="utf-8")
            (pecs / "daemon.pid").write_text(str(os.getpid()), encoding="utf-8")
            with patch.object(cli, "_is_process_running", return_value=True):
                cli._wait_for_workspace_daemon_health(
                    workspace, Path.cwd(), launched_after=time.time() - 2,
                    timeout_seconds=1,
                )

    def test_stale_daemon_build_identity_fails_readiness(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            pecs = workspace / ".pecs"
            pecs.mkdir()
            health = {
                "status": "healthy",
                "continuity_ready": True,
                "authority_current": True,
                "producer_currentness": {"current": True},
                "producer_build_identity": {
                    **producer_identity(Path.cwd()), "fingerprint": "old-build",
                },
            }
            (pecs / "daemon_health.json").write_text(json.dumps(health), encoding="utf-8")
            (pecs / "daemon.pid").write_text(str(os.getpid()), encoding="utf-8")
            with patch.object(cli, "_is_process_running", return_value=True):
                with self.assertRaisesRegex(RuntimeError, "build identity"):
                    cli._wait_for_workspace_daemon_health(
                        workspace, Path.cwd(), launched_after=time.time() - 2,
                        timeout_seconds=1,
                    )


if __name__ == "__main__":
    unittest.main()

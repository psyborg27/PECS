import json
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.daemon.workspace_continuity_daemon import WorkspaceContinuityDaemon
from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
from run_pecs_pro import PECSProRuntime


class WorkspaceContinuityDaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.tempdir.name)
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.runtime = PECSProRuntime(workspace_root=self.workspace_root)
        components = self.runtime.initialize()
        self.daemon = WorkspaceContinuityDaemon(
            workspace_root=self.workspace_root,
            runtime_session=components["runtime_session"],
            compact_builder=components["compact_builder"],
        )
        self.assertTrue(self.daemon._acquire_workspace_authority("test"))

    def tearDown(self) -> None:
        self.daemon._release_workspace_authority()
        self.tempdir.cleanup()

    def _read_json_artifact(self, name: str) -> dict:
        path = self.workspace_root / ".pecs" / name
        return json.loads(path.read_text(encoding="utf-8"))

    def _create_main_app(self, content: str = "print('hello')\n") -> None:
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        (self.workspace_root / "main_app.py").write_text(content, encoding="utf-8")

    def test_processed_changes_write_revision_aware_edit_journal(self):
        source = (self.workspace_root / "sample.py").resolve()
        source.write_text("def run():\n    return 1\n", encoding="utf-8")
        self.assertEqual(
            self.daemon._relative_key(source),
            "sample.py",
            (str(source), str(self.daemon.workspace_root)),
        )
        self.daemon._record_processed_change_identities([source])

        source.write_text("def run():\n    return 2\n", encoding="utf-8")
        self.daemon._record_change(source)
        self.daemon._record_processed_change_identities([source])

        result = PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()
        self.assertEqual(result["event_count"], 2, result)
        event = result["events"][1]
        self.assertEqual(event["path"], "sample.py")
        self.assertTrue(event["observation_window"]["first_seen"])
        self.assertTrue(event["observation_window"]["last_seen"])
        self.assertEqual(event["changed_ranges"], [{"start_line": 2, "end_line": 2}])
        self.assertEqual(event["changed_symbols"][0]["qualname"], "run")
        self.assertEqual(event["historical_symbols"][0]["qualname"], "run")

    def test_known_non_topology_source_edit_is_journaled_without_graph_refresh(self):
        source = (self.workspace_root / "standalone.py").resolve()
        before = "def helper():\n    return 1\n"
        after = "def helper():\n    return 2\n"
        source.write_text(before, encoding="utf-8")
        self.daemon._record_processed_change_identities([source])
        self.assertNotIn("standalone.py", self.daemon._prior_reachable_rel)

        source.write_text(after, encoding="utf-8")
        self.daemon.change_debounce_seconds = 0.0
        self.daemon._record_change(source)
        with patch.object(self.daemon, "_rebuild_runtime_topology") as rebuild:
            self.daemon._drain_pending_changes()
            rebuild.assert_not_called()

        journal = PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()
        self.assertEqual(journal["event_count"], 2)
        event = journal["events"][-1]
        self.assertEqual(event["path"], "standalone.py")
        self.assertEqual(event["before_sha256"], hashlib.sha256(before.encode()).hexdigest())
        self.assertEqual(event["after_sha256"], hashlib.sha256(after.encode()).hexdigest())
        self.assertEqual(event["changed_ranges"], [{"start_line": 2, "end_line": 2}])
        self.assertEqual(event["changed_symbols"][0]["qualname"], "helper")

    def test_mixed_batch_keeps_topology_change_retryable_after_rebuild_failure(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0
        main = (self.workspace_root / "main_app.py").resolve()
        old_identity = self.daemon._change_signatures["main_app.py"]

        standalone = (self.workspace_root / "standalone.py").resolve()
        standalone_before = "def helper():\n    return 1\n"
        standalone_after = "def helper():\n    return 2\n"
        standalone.write_text(standalone_before, encoding="utf-8")
        self.daemon._record_processed_change_identities([standalone])

        main.write_text("print('second')\n", encoding="utf-8")
        standalone.write_text(standalone_after, encoding="utf-8")
        self.daemon._record_change(main)
        self.daemon._record_change(standalone)
        with patch.object(
            self.daemon, "_rebuild_runtime_topology", side_effect=RuntimeError("boom")
        ):
            self.daemon._drain_pending_changes()

        # Journal-only work is durable, while the failed graph change retains
        # its previous identity so a later notification/retry still rebuilds.
        self.assertEqual(self.daemon._change_signatures["main_app.py"], old_identity)
        journal = PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()
        standalone_events = [
            event for event in journal["events"] if event["path"] == "standalone.py"
        ]
        self.assertEqual(len(standalone_events), 2)
        self.assertEqual(
            standalone_events[-1]["before_sha256"],
            hashlib.sha256(standalone_before.encode()).hexdigest(),
        )

        with patch.object(
            self.daemon,
            "_rebuild_runtime_topology",
            wraps=self.daemon._rebuild_runtime_topology,
        ) as rebuild:
            with self.daemon._change_lock:
                self.daemon._change_retry_not_before = None
            self.daemon._drain_pending_changes()
            self.assertEqual(rebuild.call_count, 1)

        journal_after_retry = PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()
        standalone_events_after_retry = [
            event
            for event in journal_after_retry["events"]
            if event["path"] == "standalone.py"
        ]
        self.assertEqual(len(standalone_events_after_retry), 2)

    def test_isolated_edit_journal_graph_refresh_and_deletion_path(self):
        main = self.workspace_root / "main_app.py"
        source = self.workspace_root / "worker.py"
        main.write_text("from worker import run_task\nrun_task()\n", encoding="utf-8")
        original = "class Worker:\n    def run(self):\n        return 1\n\ndef run_task():\n    return Worker().run()\n"
        source.write_text(original, encoding="utf-8")
        with patch.object(self.daemon, "_run_continuity_refresh"):
            self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0
        graph = self.daemon.runtime_session.get_workspace_graph()
        run_id = "PECS_ID:worker.run_task"
        self.assertIn(run_id, graph.nodes)
        self.assertEqual(graph.nodes[run_id].metadata["line_range"], {"start": 5, "end": 6})

        updated = (
            "class Worker:\n    def run(self):\n        return 2\n\n"
            "def helper():\n    return 0\n\ndef run_task():\n"
            "    return Worker().run()\n"
        )
        source.write_text(updated, encoding="utf-8")
        self.daemon._record_change(source.resolve())
        with patch.object(self.daemon, "_run_continuity_refresh"):
            self.daemon._drain_pending_changes()

        journal = PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()
        self.assertEqual(journal["event_count"], 1)
        event = journal["events"][-1]
        self.assertTrue(event["baseline_content_available"])
        self.assertEqual(event["before_sha256"], hashlib.sha256(original.encode()).hexdigest())
        self.assertEqual(event["after_sha256"], hashlib.sha256(updated.encode()).hexdigest())
        self.assertLessEqual(len(event["patch"]), 65536)
        self.assertIn("return 1", event["patch"])
        self.assertIn("return 2", event["patch"])
        self.assertTrue(event["timestamp"])
        self.assertTrue(event["observation_window"]["first_seen"])
        self.assertTrue(event["observation_window"]["last_seen"])
        self.assertEqual(event["changed_ranges"], [{"start_line": 3, "end_line": 6}])
        self.assertTrue(any(
            item["qualname"] == "Worker.run"
            and item["start_line"] == 2
            and item["end_line"] == 3
            for item in event["changed_symbols"]
        ))
        self.assertTrue(any(
            item["qualname"] == "Worker"
            and item["kind"] == "class"
            and item["start_line"] == 1
            and item["end_line"] == 3
            for item in event["changed_symbols"]
        ))
        self.assertTrue(any(
            item["qualname"] == "Worker.run"
            and item["start_line"] == 2
            and item["end_line"] == 3
            for item in event["historical_symbols"]
        ))
        self.assertTrue(any(
            item["qualname"] == "run_task"
            and item["start_line"] == 5
            and item["end_line"] == 6
            for item in event["historical_symbols"]
        ))
        self.assertIn({
            "kind": "function",
            "qualname": "run_task",
            "historical_range": {"start_line": 5, "end_line": 6},
            "current_range": {"start_line": 8, "end_line": 9},
            "historical_source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "current_source_sha256": hashlib.sha256(updated.encode()).hexdigest(),
            "resolution": "exact_ast_source_segment_match",
        }, event["range_transitions"])
        graph = self.daemon.runtime_session.get_workspace_graph()
        self.assertEqual(graph.nodes[run_id].metadata["line_range"], {"start": 8, "end": 9})
        self.assertEqual(
            graph.nodes[run_id].metadata["graph_source_sha256"],
            hashlib.sha256(updated.encode()).hexdigest(),
        )
        self.assertGreater(self.daemon.workspace_graph_builder.last_build_stats["reused_nodes"], 0)
        self.assertGreater(self.daemon.workspace_graph_builder.last_build_stats["rebuilt_nodes"], 0)

        source.unlink()
        main.write_text("print('worker removed')\n", encoding="utf-8")
        self.daemon._record_change(source.resolve())
        self.daemon._record_change(main.resolve())
        with patch.object(self.daemon, "_run_continuity_refresh"):
            self.daemon._drain_pending_changes()
        deleted = PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()["events"][-2:]
        self.assertTrue(any(item["change_kind"] == "delete" for item in deleted))
        self.assertEqual(
            PECSProQueryAdapter(self.workspace_root).edit_journal_lookup()["event_count"],
            3,
        )
        graph = self.daemon.runtime_session.get_workspace_graph()
        self.assertNotIn(run_id, graph.nodes)
        self.assertGreater(self.daemon.workspace_graph_builder.last_build_stats["removed_nodes"], 0)

    def test_health_status_single_file_workspace_is_healthy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_root = Path(tmpdir)
            daemon = WorkspaceContinuityDaemon(
                workspace_root=workspace_root,
                runtime_session=object(),
                compact_builder=object(),
            )
            daemon.runtime_locality_payload = {"PECS_ID:main": {"path": "main.py"}}
            daemon.runtime_reachable_files = {workspace_root / "main.py"}
            daemon.runtime_topology_edges = []
            artifact_dir = workspace_root / ".pecs"
            artifact_dir.mkdir(parents=True, exist_ok=True)
            (artifact_dir / "workspace_graph_validation.json").write_text(
                json.dumps({"valid": True}), encoding="utf-8"
            )
            (artifact_dir / "workspace_registry_validation.json").write_text(
                json.dumps({"valid": True}), encoding="utf-8"
            )

            self.assertTrue(daemon._acquire_workspace_authority("test"))
            daemon._rebuild_source_symbol_index()
            health = daemon._health_status()
            daemon._release_workspace_authority()

            self.assertEqual(health["status"], "healthy")
            self.assertEqual(
                health["producer_build_identity"]["fingerprint"],
                self.daemon._health_status()["producer_build_identity"]["fingerprint"],
            )
            self.assertEqual(
                health["producer_build_identity"]["install_root"],
                str(Path(__file__).resolve().parents[1]),
            )
            self.assertTrue(health["retrieval_ready"])
            self.assertTrue(health["topology_ready"])
            self.assertTrue(health["continuity_ready"])
            self.assertEqual(health["health_issues"], [])

    def test_fresh_workspace_emits_validation_artifacts(self):
        self._create_main_app()

        self.daemon._rebuild_runtime_topology()

        graph_validation_path = self.workspace_root / ".pecs" / "workspace_graph_validation.json"
        registry_validation_path = self.workspace_root / ".pecs" / "workspace_registry_validation.json"

        self.assertTrue(graph_validation_path.exists())
        self.assertTrue(registry_validation_path.exists())

        restarted_runtime = PECSProRuntime(workspace_root=self.workspace_root)
        restarted_components = restarted_runtime.initialize()
        restarted_daemon = WorkspaceContinuityDaemon(
            workspace_root=self.workspace_root,
            runtime_session=restarted_components["runtime_session"],
            compact_builder=restarted_components["compact_builder"],
        )
        self.daemon._release_workspace_authority()
        self.assertTrue(restarted_daemon._acquire_workspace_authority("test"))
        restarted_daemon._rebuild_runtime_topology()
        restarted_daemon._release_workspace_authority()
        self.assertTrue(self.daemon._acquire_workspace_authority("test"))

        self.assertTrue(graph_validation_path.exists())
        self.assertTrue(registry_validation_path.exists())

        graph_validation = self._read_json_artifact("workspace_graph_validation.json")
        registry_validation = self._read_json_artifact("workspace_registry_validation.json")

        self.assertIn("valid", graph_validation)
        self.assertIn("valid", registry_validation)

    def test_empty_workspace_emits_validation_artifacts(self):
        self.daemon._rebuild_runtime_topology()

        self.assertTrue((self.workspace_root / ".pecs" / "workspace_graph_validation.json").exists())
        self.assertTrue((self.workspace_root / ".pecs" / "workspace_registry_validation.json").exists())

        self.daemon._rebuild_source_symbol_index()
        health = self.daemon._health_status()
        self.assertEqual(health["status"], "healthy")

    def test_large_workspace_emits_validation_artifacts(self):
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        modules = []
        for index in range(100):
            module_name = f"module_{index}.py"
            modules.append(module_name)
            content = "\n".join(
                [f"from module_{index - 1} import foo" if index > 0 else "def foo():\n    return 'root'", "\n"]
            )
            (self.workspace_root / module_name).write_text(content, encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from module_0 import foo\nprint(foo())\n", encoding="utf-8"
        )

        self.daemon._rebuild_runtime_topology()

        self.assertTrue((self.workspace_root / ".pecs" / "workspace_graph_validation.json").exists())
        self.assertTrue((self.workspace_root / ".pecs" / "workspace_registry_validation.json").exists())

    def test_incremental_update_updates_validation_artifacts(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()

        graph_mtime_before = (self.workspace_root / ".pecs" / "workspace_graph_validation.json").stat().st_mtime_ns
        registry_mtime_before = (self.workspace_root / ".pecs" / "workspace_registry_validation.json").stat().st_mtime_ns

        (self.workspace_root / "main_app.py").write_text("print('second')\n", encoding="utf-8")
        self.daemon._rebuild_runtime_topology()

        graph_mtime_after = (self.workspace_root / ".pecs" / "workspace_graph_validation.json").stat().st_mtime_ns
        registry_mtime_after = (self.workspace_root / ".pecs" / "workspace_registry_validation.json").stat().st_mtime_ns

        self.assertGreaterEqual(graph_mtime_after, graph_mtime_before)
        self.assertGreaterEqual(registry_mtime_after, registry_mtime_before)

    def test_daemon_restart_preserves_validation_artifacts(self):
        self._create_main_app()
        self.daemon._rebuild_runtime_topology()

        graph_validation_path = self.workspace_root / ".pecs" / "workspace_graph_validation.json"
        registry_validation_path = self.workspace_root / ".pecs" / "workspace_registry_validation.json"
        self.assertTrue(graph_validation_path.exists())
        self.assertTrue(registry_validation_path.exists())

    def test_startup_detects_stale_but_valid_source_artifacts(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()

        self.assertFalse(self.daemon._should_full_scan())
        (self.workspace_root / "main_app.py").write_text(
            "print('changed')\n", encoding="utf-8"
        )

        self.assertTrue(self.daemon._should_full_scan())

    def test_explicit_refresh_rebuilds_current_bounded_topology(self):
        self._create_main_app("print('first')\n")
        self.assertTrue(self.daemon.refresh_topology())
        self.assertNotIn(
            (self.workspace_root / "ocr_route.py").resolve(),
            self.daemon.runtime_reachable_files,
        )

        (self.workspace_root / "ocr_route.py").write_text(
            "def run_ocr():\n    return True\n", encoding="utf-8"
        )
        (self.workspace_root / "main_app.py").write_text(
            "from ocr_route import run_ocr\nprint(run_ocr())\n",
            encoding="utf-8",
        )

        self.assertTrue(self.daemon.refresh_topology())
        self.assertIn(
            (self.workspace_root / "ocr_route.py").resolve(),
            self.daemon.runtime_reachable_files,
        )

    def test_daemon_rebuild_advances_currentness_marker_and_health_requires_it(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        marker_path = self.workspace_root / ".pecs" / "producer_currentness.json"
        first_marker = self._read_json_artifact("producer_currentness.json")

        (self.workspace_root / "main_app.py").write_text("print('second')\n", encoding="utf-8")
        self.daemon._rebuild_runtime_topology()
        second_marker = self._read_json_artifact("producer_currentness.json")

        self.assertGreater(second_marker["produced_at_ns"], first_marker["produced_at_ns"])
        self.assertTrue(marker_path.exists())
        self.assertTrue(self.daemon._health_status()["producer_currentness"]["current"])

        topology_path = self.workspace_root / ".pecs" / "topology_compact.json"
        topology = json.loads(topology_path.read_text(encoding="utf-8"))
        topology["external_change"] = True
        topology_path.write_text(json.dumps(topology), encoding="utf-8")
        health = self.daemon._health_status()

        self.assertEqual(health["status"], "unhealthy")
        self.assertFalse(health["producer_currentness"]["current"])

    def test_import_transition_admits_reachable_module_and_graph_edge(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        module_path = self.workspace_root / "ocr_route.py"
        module_path.write_text("def run_ocr():\n    return True\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from ocr_route import run_ocr\nprint(run_ocr())\n",
            encoding="utf-8",
        )

        self.daemon._rebuild_runtime_topology(
            changed_files=[self.workspace_root / "main_app.py"]
        )

        self.assertIn(module_path.resolve(), self.daemon.runtime_reachable_files)
        self.assertTrue(
            any(
                value.get("file") == "ocr_route.py"
                for value in self.daemon.runtime_locality_payload.values()
                if isinstance(value, dict)
            )
        )
        graph = self.daemon.runtime_session.get_workspace_graph()
        self.assertIsNotNone(graph)
        self.assertTrue(any(edge.edge_type.value == "import" for edge in graph.edges.values()))

    def test_deleted_reachable_module_is_removed_and_unreachable_file_stays_out(self):
        self._create_main_app("from ocr_route import run_ocr\nrun_ocr()\n")
        module_path = self.workspace_root / "ocr_route.py"
        module_path.write_text("def run_ocr():\n    return True\n", encoding="utf-8")
        orphan_path = self.workspace_root / "orphan.py"
        orphan_path.write_text("def unused():\n    return False\n", encoding="utf-8")
        self.daemon._rebuild_runtime_topology()
        self.assertIn(module_path.resolve(), self.daemon.runtime_reachable_files)
        self.assertNotIn(orphan_path.resolve(), self.daemon.runtime_reachable_files)

        module_path.unlink()
        (self.workspace_root / "main_app.py").write_text("print('removed')\n", encoding="utf-8")
        self.daemon._rebuild_runtime_topology(
            changed_files=[self.workspace_root / "main_app.py", module_path]
        )

        self.assertNotIn(module_path.resolve(), self.daemon.runtime_reachable_files)
        self.assertNotIn("ocr_route.py", str(self.daemon.runtime_locality_payload))
        self.assertNotIn(orphan_path.resolve(), self.daemon.runtime_reachable_files)

    def test_runtime_wiring_reaches_persisted_topology_and_workspace_graph(self):
        self._create_main_app("from ocr_route import run_ocr\nrun_ocr()\n")
        (self.workspace_root / "ocr_route.py").write_text(
            "def run_ocr():\n    return True\n", encoding="utf-8"
        )

        self.daemon._rebuild_runtime_topology()

        topology = self._read_json_artifact("topology_compact.json")
        self.assertTrue(any(edge.get("type") == "import" for edge in topology["edges"]))
        graph = self.daemon.runtime_session.get_workspace_graph()
        self.assertIsNotNone(graph)
        self.assertTrue(any(edge.edge_type.value == "import" for edge in graph.edges.values()))

    def test_verified_activation_reconciles_but_unknown_anchor_does_not(self):
        self.daemon.runtime_locality_payload = {"PECS_ID:main_app": {"file": "main_app.py"}}
        with patch.object(self.daemon, "_rebuild_runtime_topology") as rebuild:
            self.daemon.runtime_activation_logger.append_event(
                {
                    "event": "ocr_execution",
                    "source": "PECS_ID:main_app",
                    "target": "",
                    "runtime_zone": "ocr",
                }
            )
            self.daemon._on_activation_update()
            rebuild.assert_called_once_with()

        rebuild.reset_mock()
        self.daemon.runtime_activation_logger.event_path.write_text(
            json.dumps(
                {
                    "event": "ocr_execution",
                    "source": "PECS_ID:unknown",
                    "target": "",
                    "runtime_zone": "ocr",
                    "metadata": {},
                    "ts": 1,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.daemon._on_activation_update()
        rebuild.assert_not_called()
        self.assertNotIn("PECS_ID:unknown", self.daemon.runtime_locality_payload)

    def test_rebuild_persists_topology_before_continuity_refresh(self):
        self._create_main_app()
        call_order = []
        original_refresh = self.daemon._run_continuity_refresh

        def record_refresh(*args, **kwargs):
            call_order.append((self.workspace_root / ".pecs" / "topology_compact.json").exists())
            return original_refresh(*args, **kwargs)

        with patch.object(self.daemon, "_run_continuity_refresh", side_effect=record_refresh):
            self.daemon._rebuild_runtime_topology()

        self.assertTrue(call_order)
        self.assertTrue(all(call_order))

    # ------------------------------------------------------------------
    # P0 rebuild-storm corrections
    # ------------------------------------------------------------------

    def test_working_data_directories_excluded_but_source_and_tests_are_not(self):
        root = self.daemon.workspace_root
        excluded = (
            ".commandcode/scratch/annotation-migration-bench/impl/x.py",
            ".venv/lib/python3.11/site-packages/y.py",
            ".tmp/scratch.py",
            ".tmp_home/scratch.py",
            ".vscode/tasks.py",
        )
        for rel in excluded:
            self.assertTrue(self.daemon._is_hard_excluded(root / rel), rel)
        kept = (
            "tests/test_sample.py",
            "impl/feature.py",
            "src/module.py",
            ".github/agents/helper.py",
        )
        for rel in kept:
            self.assertFalse(self.daemon._is_hard_excluded(root / rel), rel)

    def test_scratch_file_is_not_monitored(self):
        scratch = self.workspace_root / ".commandcode" / "scratch" / "impl" / "bench.py"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_text("def bench():\n    return 1\n", encoding="utf-8")
        self.assertFalse(self.daemon._is_monitored_file(scratch))

    def test_ten_identical_notifications_do_not_rebuild(self):
        self._create_main_app("print('hello')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0
        main_path = (self.workspace_root / "main_app.py").resolve()

        with patch.object(
            self.daemon,
            "_rebuild_runtime_topology",
            wraps=self.daemon._rebuild_runtime_topology,
        ) as rebuild:
            for _ in range(10):
                self.daemon._record_change(main_path)
                self.daemon._drain_pending_changes()
            rebuild.assert_not_called()

    def test_rapid_burst_coalesces_into_one_rebuild(self):
        self._create_main_app("print('hello')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 30.0

        for name in ("burst_a.py", "burst_b.py", "burst_c.py"):
            (self.workspace_root / name).write_text(
                f"def f():\n    return {name!r}\n", encoding="utf-8"
            )
            self.daemon._record_change((self.workspace_root / name).resolve())

        with patch.object(self.daemon, "_rebuild_runtime_topology") as rebuild:
            # Quiet window has not elapsed: nothing runs yet.
            self.daemon._drain_pending_changes()
            rebuild.assert_not_called()
            # Once quiet, the whole burst is one refresh cycle.
            with self.daemon._change_lock:
                self.daemon._pending_change_since = time.monotonic() - 60.0
            self.daemon._drain_pending_changes()
            self.assertEqual(rebuild.call_count, 1)

    def test_genuine_reachable_modification_rebuilds_once(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0
        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('second')\n", encoding="utf-8")

        with patch.object(
            self.daemon,
            "_rebuild_runtime_topology",
            wraps=self.daemon._rebuild_runtime_topology,
        ) as rebuild:
            self.daemon._record_change(main_path)
            self.daemon._drain_pending_changes()
            self.assertEqual(rebuild.call_count, 1)

    def test_deleted_reachable_source_triggers_rebuild_and_is_removed(self):
        self._create_main_app("from ocr_route import run_ocr\nrun_ocr()\n")
        module_path = (self.workspace_root / "ocr_route.py").resolve()
        module_path.write_text("def run_ocr():\n    return True\n", encoding="utf-8")
        self.daemon._rebuild_runtime_topology()
        self.assertIn(module_path, self.daemon.runtime_reachable_files)

        self.daemon.change_debounce_seconds = 0.0
        module_path.unlink()
        (self.workspace_root / "main_app.py").write_text("print('removed')\n", encoding="utf-8")
        self.daemon._record_change(module_path)
        self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
        self.daemon._drain_pending_changes()

        self.assertNotIn(module_path, self.daemon.runtime_reachable_files)
        self.assertNotIn("ocr_route.py", str(self.daemon.runtime_locality_payload))

    def test_new_reachable_source_is_discovered_via_watcher(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0

        new_path = (self.workspace_root / "ocr_route.py").resolve()
        new_path.write_text("def run_ocr():\n    return True\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from ocr_route import run_ocr\nrun_ocr()\n", encoding="utf-8"
        )
        self.daemon._record_change(new_path)
        self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
        self.daemon._drain_pending_changes()

        self.assertIn(new_path, self.daemon.runtime_reachable_files)

    def test_event_arriving_during_rebuild_is_processed_subsequently(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0

        first = (self.workspace_root / "main_app.py").resolve()
        first.write_text("print('second')\n", encoding="utf-8")
        late = (self.workspace_root / "late_module.py").resolve()
        late.write_text("def late():\n    return 1\n", encoding="utf-8")

        calls = []

        def fake_rebuild(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                # A change arrives while the rebuild is running.
                self.daemon._record_change(late)

        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=fake_rebuild):
            self.daemon._record_change(first)
            self.daemon._drain_pending_changes()
            self.daemon._drain_pending_changes()

        self.assertEqual(len(calls), 2)

    def test_failed_rebuild_preserves_last_good_artifacts(self):
        self._create_main_app("print('first')\n")
        self.daemon._rebuild_runtime_topology()
        topology_path = self.workspace_root / ".pecs" / "topology_compact.json"
        before = topology_path.read_bytes()

        self.daemon.change_debounce_seconds = 0.0
        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('second')\n", encoding="utf-8")
        with patch.object(
            self.daemon, "_rebuild_runtime_topology", side_effect=RuntimeError("boom")
        ):
            self.daemon._record_change(main_path)
            self.daemon._drain_pending_changes()  # must not raise / kill the loop

        self.assertEqual(topology_path.read_bytes(), before)
        # The failed change is retained for retry, not silently dropped.
        self.assertIn(main_path, self.daemon.current_changes)

    def test_repeated_changes_to_non_reachable_file_do_not_rebuild(self):
        self._create_main_app("print('hello')\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0

        orphan = (self.workspace_root / "orphan_tool.py").resolve()
        orphan.write_text("def tool():\n    return 1\n", encoding="utf-8")

        with patch.object(
            self.daemon,
            "_rebuild_runtime_topology",
            wraps=self.daemon._rebuild_runtime_topology,
        ) as rebuild:
            # First observation of an unknown file: one conservative refresh.
            self.daemon._record_change(orphan)
            self.daemon._drain_pending_changes()
            baseline = rebuild.call_count
            # Subsequent genuine changes to a topology-irrelevant file do not.
            for index in range(5):
                orphan.write_text(f"def tool():\n    return {index}\n", encoding="utf-8")
                self.daemon._record_change(orphan)
                self.daemon._drain_pending_changes()
            self.assertEqual(rebuild.call_count, baseline)


    # ------------------------------------------------------------------
    # Stage 1 final corrections: bounded backoff
    # ------------------------------------------------------------------

    def _prepare_workspace(self):
        (self.workspace_root / "core.py").write_text(
            "def run():\n    return 1\n", encoding="utf-8"
        )
        self._create_main_app("from core import run\nrun()\n")
        self.daemon._rebuild_runtime_topology()
        self.daemon.change_debounce_seconds = 0.0

    def _reachable_rel(self):
        root = self.daemon.workspace_root
        return {str(p.relative_to(root)) for p in self.daemon.runtime_reachable_files}

    def test_persistent_failure_applies_bounded_exponential_backoff(self):
        self._prepare_workspace()
        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('second')\n", encoding="utf-8")

        def boom(*args, **kwargs):
            raise RuntimeError("persistent")

        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=boom):
            self.daemon._record_change(main_path)
            delays = []
            for _ in range(6):
                with self.daemon._change_lock:
                    self.daemon._change_retry_not_before = None
                self.daemon._drain_pending_changes()
                delays.append(round(self.daemon._last_change_backoff_seconds, 3))

        self.assertEqual(delays, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0])
        self.assertEqual(self.daemon._consecutive_change_failures, 6)

    def test_backoff_is_capped_at_configured_maximum(self):
        self._prepare_workspace()
        self.daemon.change_retry_backoff_cap_seconds = 8.0
        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('capped')\n", encoding="utf-8")

        def boom(*args, **kwargs):
            raise RuntimeError("persistent")

        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=boom):
            self.daemon._record_change(main_path)
            delays = []
            for _ in range(6):
                with self.daemon._change_lock:
                    self.daemon._change_retry_not_before = None
                self.daemon._drain_pending_changes()
                delays.append(round(self.daemon._last_change_backoff_seconds, 3))

        self.assertEqual(delays, [1.0, 2.0, 4.0, 8.0, 8.0, 8.0])

    def test_no_retry_storm_within_backoff_window(self):
        self._prepare_workspace()
        attempts = {"n": 0}

        def boom(*args, **kwargs):
            attempts["n"] += 1
            raise RuntimeError("persistent")

        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('storm')\n", encoding="utf-8")
        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=boom):
            self.daemon._record_change(main_path)
            self.daemon._drain_pending_changes()  # first attempt + backoff window set
            self.assertEqual(attempts["n"], 1)
            for _ in range(30):                    # many loop iterations inside the window
                self.daemon._drain_pending_changes()
            self.assertEqual(attempts["n"], 1)

    def test_new_changes_during_backoff_are_preserved_and_do_not_bypass(self):
        self._prepare_workspace()
        attempts = {"n": 0}

        def boom(*args, **kwargs):
            attempts["n"] += 1
            raise RuntimeError("persistent")

        main_path = (self.workspace_root / "main_app.py").resolve()
        new_path = (self.workspace_root / "later.py").resolve()
        main_path.write_text("print('first change')\n", encoding="utf-8")

        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=boom):
            self.daemon._record_change(main_path)
            self.daemon._drain_pending_changes()
            self.assertEqual(attempts["n"], 1)
            self.assertGreater(
                self.daemon._change_retry_not_before, time.monotonic()
            )
            # A new genuine change arrives during the backoff window.
            new_path.write_text("def later():\n    return 1\n", encoding="utf-8")
            self.daemon._record_change(new_path)
            self.daemon._drain_pending_changes()
            # It must not trigger the failing batch before the window elapses.
            self.assertEqual(attempts["n"], 1)

        self.assertIn(main_path, self.daemon.current_changes)
        self.assertIn(new_path, self.daemon.current_changes)

    def test_backoff_state_resets_after_success(self):
        self._prepare_workspace()
        attempts = {"n": 0}
        real_build = self.daemon._rebuild_runtime_topology

        def flaky(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise RuntimeError("transient")
            return real_build(*args, **kwargs)

        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('transient')\n", encoding="utf-8")
        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=flaky):
            self.daemon._record_change(main_path)
            self.daemon._drain_pending_changes()   # fail 1
            with self.daemon._change_lock:
                self.daemon._change_retry_not_before = None
            self.daemon._drain_pending_changes()   # fail 2
            self.assertEqual(self.daemon._consecutive_change_failures, 2)
            with self.daemon._change_lock:
                self.daemon._change_retry_not_before = None
            self.daemon._drain_pending_changes()   # success

        self.assertEqual(self.daemon._consecutive_change_failures, 0)
        self.assertIsNone(self.daemon._change_retry_not_before)
        self.assertEqual(self.daemon._last_change_backoff_seconds, 0.0)
        self.assertEqual(self.daemon._health_status()["status"], "healthy")

    # ------------------------------------------------------------------
    # Stage 1 final corrections: publication integrity
    # ------------------------------------------------------------------

    def test_failure_during_index_population_restores_state(self):
        self._prepare_workspace()
        before_reachable = self._reachable_rel()
        before_locality = set(self.daemon.runtime_locality_payload)
        before_nodes = len(self.daemon.runtime_session.graph_index.node_index)

        real_populate = self.daemon._populate_runtime_indexes

        def populate_then_fail(*args, **kwargs):
            real_populate(*args, **kwargs)   # mutate, then fail
            raise RuntimeError("inject during index population")

        main_path = (self.workspace_root / "main_app.py").resolve()
        main_path.write_text("print('population failure')\n", encoding="utf-8")
        with patch.object(
            self.daemon, "_populate_runtime_indexes", side_effect=populate_then_fail
        ):
            self.daemon._record_change(main_path)
            self.daemon._drain_pending_changes()

        self.assertEqual(self._reachable_rel(), before_reachable)
        self.assertEqual(set(self.daemon.runtime_locality_payload), before_locality)
        self.assertEqual(
            len(self.daemon.runtime_session.graph_index.node_index), before_nodes
        )
        self.assertIn(main_path, self.daemon.current_changes)
        # No artifact was rewritten, so the last-good generation stays certified.
        self.assertTrue(
            self.daemon._health_status()["producer_currentness"]["current"]
        )

    def test_failure_during_core_preparation_is_not_certified(self):
        self._prepare_workspace()
        real_write = self.daemon._write_json

        def failing_write(name, data):
            if name == "topology_compact.json":
                raise OSError("inject during core preparation")
            return real_write(name, data)

        extra = (self.workspace_root / "extra.py").resolve()
        extra.write_text("def e():\n    return 1\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from core import run\nfrom extra import e\nrun(); e()\n", encoding="utf-8"
        )
        with patch.object(self.daemon, "_write_json", side_effect=failing_write):
            self.daemon._record_change(extra)
            self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
            self.daemon._drain_pending_changes()

        health = self.daemon._health_status()
        self.assertFalse(health["producer_currentness"]["current"])
        self.assertEqual(health["status"], "unhealthy")
        self.assertIn(extra, self.daemon.current_changes)

    def test_failure_during_derived_preparation_is_not_certified(self):
        self._prepare_workspace()
        marker_path = self.workspace_root / ".pecs" / "producer_currentness.json"
        self.assertTrue(marker_path.exists())
        real_write = self.daemon._write_json

        def failing_write(name, data):
            if name == "compact_bundle.json":
                raise OSError("inject during derived preparation")
            return real_write(name, data)

        extra = (self.workspace_root / "extra.py").resolve()
        extra.write_text("def e():\n    return 1\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from core import run\nfrom extra import e\nrun(); e()\n", encoding="utf-8"
        )
        with patch.object(self.daemon, "_write_json", side_effect=failing_write):
            self.daemon._record_change(extra)
            self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
            self.daemon._drain_pending_changes()

        # Core pair was rewritten but the marker was never published for it.
        health = self.daemon._health_status()
        self.assertFalse(health["producer_currentness"]["current"])
        self.assertEqual(health["status"], "unhealthy")

    def test_failure_after_currentness_publication_revokes_certification(self):
        self._prepare_workspace()
        marker_path = self.workspace_root / ".pecs" / "producer_currentness.json"

        def failing_health():
            raise RuntimeError("inject after marker")

        extra = (self.workspace_root / "extra.py").resolve()
        extra.write_text("def e():\n    return 1\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from core import run\nfrom extra import e\nrun(); e()\n", encoding="utf-8"
        )
        with patch.object(
            self.daemon, "_write_health_state", side_effect=failing_health
        ):
            self.daemon._record_change(extra)
            self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
            self.daemon._drain_pending_changes()

        self.assertFalse(marker_path.exists())
        health = self.daemon._health_status()
        self.assertFalse(health["producer_currentness"]["current"])
        self.assertIn(extra, self.daemon.current_changes)
        # In-memory state was restored to the last-good generation.
        self.assertNotIn(extra, self.daemon.runtime_reachable_files)

    def test_derived_write_returning_false_is_not_certified(self):
        # ``_write_json`` returns False (rather than raising) when an atomic
        # write fails.  A returned failure must still abort the generation so a
        # partially written artifact set is never certified as current.
        self._prepare_workspace()
        marker_path = self.workspace_root / ".pecs" / "producer_currentness.json"
        first_marker = json.loads(marker_path.read_text(encoding="utf-8"))
        real_write = self.daemon._write_json

        def false_write(name, data):
            if name == "compact_bundle.json":
                return False
            return real_write(name, data)

        extra = (self.workspace_root / "extra.py").resolve()
        extra.write_text("def e():\n    return 1\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from core import run\nfrom extra import e\nrun(); e()\n", encoding="utf-8"
        )
        with patch.object(self.daemon, "_write_json", side_effect=false_write):
            self.daemon._record_change(extra)
            self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
            self.daemon._drain_pending_changes()  # must not raise / kill the loop

        # The failed change is retained for retry, not silently dropped.
        self.assertIn(extra, self.daemon.current_changes)
        # The new generation was never certified: the previous marker is intact
        # while the rewritten core pair no longer matches it.
        self.assertEqual(
            json.loads(marker_path.read_text(encoding="utf-8")), first_marker
        )
        health = self.daemon._health_status()
        self.assertFalse(health["producer_currentness"]["current"])
        self.assertEqual(health["status"], "unhealthy")
        # In-memory state was rolled back to the last-good generation.
        self.assertNotIn(extra, self.daemon.runtime_reachable_files)

    def test_every_generation_artifact_write_is_required(self):
        self._prepare_workspace()
        extra = (self.workspace_root / "extra.py").resolve()
        extra.write_text("def e():\n    return 1\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from core import run\nfrom extra import e\nrun(); e()\n", encoding="utf-8"
        )

        for name in (
            "compact_bundle.json",
            "active_context.json",
            "session_context.json",
            "daemon_state.json",
        ):
            with self.subTest(artifact=name):
                real_write = self.daemon._write_json

                def false_write(n, data, _name=name, _real=real_write):
                    if n == _name:
                        return False
                    return _real(n, data)

                self.daemon._record_change(extra)
                with patch.object(
                    self.daemon, "_write_json", side_effect=false_write
                ):
                    with self.assertRaises(RuntimeError):
                        self.daemon._process_changes_unlocked()

        with self.subTest(artifact="runtime_topology_snapshots/latest_snapshot.json"):
            self.daemon._record_change(extra)
            with patch.object(
                self.daemon,
                "_write_runtime_topology_snapshot",
                return_value=False,
            ):
                with self.assertRaises(RuntimeError):
                    self.daemon._process_changes_unlocked()

    def test_recovery_after_failure_produces_consistent_generation(self):
        self._prepare_workspace()
        attempts = {"n": 0}
        real_build = self.daemon._rebuild_runtime_topology

        def flaky(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient")
            return real_build(*args, **kwargs)

        extra = (self.workspace_root / "extra.py").resolve()
        extra.write_text("def e():\n    return 1\n", encoding="utf-8")
        (self.workspace_root / "main_app.py").write_text(
            "from core import run\nfrom extra import e\nrun(); e()\n", encoding="utf-8"
        )
        with patch.object(self.daemon, "_rebuild_runtime_topology", side_effect=flaky):
            self.daemon._record_change(extra)
            self.daemon._record_change((self.workspace_root / "main_app.py").resolve())
            self.daemon._drain_pending_changes()   # fails first time
            with self.daemon._change_lock:
                self.daemon._change_retry_not_before = None
            self.daemon._drain_pending_changes()   # succeeds

        health = self.daemon._health_status()
        self.assertTrue(health["producer_currentness"]["current"])
        self.assertEqual(health["status"], "healthy")
        self.assertIn(extra, self.daemon.runtime_reachable_files)
        self.assertEqual(self.daemon._consecutive_change_failures, 0)

    def test_restart_after_success_is_coherent(self):
        self._prepare_workspace()
        health = self.daemon._health_status()
        self.assertTrue(health["producer_currentness"]["current"])

        self.daemon._release_workspace_authority()
        restarted_runtime = PECSProRuntime(workspace_root=self.workspace_root)
        components = restarted_runtime.initialize()
        restarted = WorkspaceContinuityDaemon(
            workspace_root=self.workspace_root,
            runtime_session=components["runtime_session"],
            compact_builder=components["compact_builder"],
        )
        self.assertTrue(restarted._acquire_workspace_authority("test"))
        try:
            self.assertFalse(restarted._should_full_scan())
            self.assertTrue(
                restarted._health_status()["producer_currentness"]["current"]
            )
        finally:
            restarted._release_workspace_authority()
        self.assertTrue(self.daemon._acquire_workspace_authority("test"))


if __name__ == "__main__":
    unittest.main()

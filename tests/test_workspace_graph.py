from __future__ import annotations

import unittest
import tempfile
from unittest.mock import patch
from pathlib import Path

from execution_graph.builders.workspace_graph_builder import (
    WorkspaceGraphBuilder,
)
from execution_graph.graph.workspace_graph import (
    Edge,
    EdgeType,
    Graph,
    Node,
    NodeType,
)
from execution_graph.indexes.execution_index import ExecutionIndex
from execution_graph.indexes.graph_index import GraphIndex
from execution_graph.indexes.ownership_index import OwnershipIndex
from execution_graph.indexes.runtime_path_index import RuntimePathIndex
from topology.indexing.locality_index import LocalityIndex
from validation.workspace_graph_validator import (
    WorkspaceGraphValidator,
)


class TestWorkspaceGraph(unittest.TestCase):
    """Smoke tests for the incremental Workspace Graph."""

    def test_node_creation(self) -> None:
        node = Node(
            node_id="PECS_ID:module.example",
            node_type=NodeType.MODULE,
            canonical_name="example",
        )
        self.assertEqual(node.node_id, "PECS_ID:module.example")
        self.assertEqual(node.node_type, NodeType.MODULE)

    def test_graph_registers_edge_between_nodes(self) -> None:
        graph = Graph()
        source = Node(
            node_id="PECS_ID:module.a",
            node_type=NodeType.MODULE,
            canonical_name="a",
        )
        target = Node(
            node_id="PECS_ID:module.b",
            node_type=NodeType.MODULE,
            canonical_name="b",
        )
        graph.register_node(source)
        graph.register_node(target)
        edge = graph.edges.get("PECS_ID:module.a--import--PECS_ID:module.b")
        self.assertIsNone(edge)

        edge = Edge(
            edge_id="PECS_ID:module.a--import--PECS_ID:module.b",
            source_node_id="PECS_ID:module.a",
            target_node_id="PECS_ID:module.b",
            edge_type=EdgeType.IMPORT,
        )
        graph.register_edge(edge)
        self.assertIn(edge.edge_id, source.outgoing_edges)
        self.assertIn(edge.edge_id, target.incoming_edges)

    def test_builder_produces_deterministic_hash(self) -> None:
        workspace_root = Path("/tmp/pecs-wg-test")
        builder = WorkspaceGraphBuilder(workspace_root)
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "class": "Klass",
                "method": "method",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:module.file.Klass": {
                "file": "module/file.py",
                "class": "Klass",
                "method": "method",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:module.file.method": {
                "file": "module/file.py",
                "class": "Klass",
                "method": "method",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {
                "from": "PECS_ID:module.file",
                "to": "PECS_ID:module.file.Klass",
                "type": "qaction_register",
            }
        ]

        graph1 = builder.build(
            reachable_files=set(),
            runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )
        graph2 = builder.build(
            reachable_files=set(),
            runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )

        self.assertTrue(graph1.metadata.graph_hash)
        self.assertEqual(
            graph1.metadata.graph_hash,
            graph2.metadata.graph_hash,
        )

    def test_module_anchor_is_not_misclassified_when_file_stem_matches_method(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "workspace_core" / "interaction" / "hit_test.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                "class HitTestService:\n"
                "    def hit_test(self): pass\n"
                "    def hit_test_all(self): pass\n"
                "    def items_in_rect(self): pass\n",
                encoding="utf-8",
            )

            module_id = "PECS_ID:workspace_core.interaction.hit_test"
            class_id = f"{module_id}.HitTestService"
            method_ids = [
                f"{class_id}.hit_test",
                f"{class_id}.hit_test_all",
                f"{class_id}.items_in_rect",
            ]
            anchors = [module_id, class_id, *method_ids]
            payload = {
                module_id: {
                    "file": "workspace_core/interaction/hit_test.py",
                    "class": "HitTestService",
                    "method": "hit_test",
                    "runtime_zone": "general_runtime",
                },
                class_id: {
                    "file": "workspace_core/interaction/hit_test.py",
                    "class": "HitTestService",
                    "method": "",
                    "symbol_kind": "class",
                    "runtime_zone": "general_runtime",
                },
                method_ids[0]: {
                    "file": "workspace_core/interaction/hit_test.py",
                    "class": "HitTestService",
                    "method": "hit_test",
                    "symbol_kind": "method",
                    "runtime_zone": "general_runtime",
                },
                method_ids[1]: {
                    "file": "workspace_core/interaction/hit_test.py",
                    "class": "HitTestService",
                    "method": "hit_test_all",
                    "symbol_kind": "method",
                    "runtime_zone": "general_runtime",
                },
                method_ids[2]: {
                    "file": "workspace_core/interaction/hit_test.py",
                    "class": "HitTestService",
                    "method": "items_in_rect",
                    "symbol_kind": "method",
                    "runtime_zone": "general_runtime",
                },
            }
            edges = [
                {"from": module_id, "to": class_id, "type": "ownership"},
                *[
                    {"from": class_id, "to": method_id, "type": "ownership"}
                    for method_id in method_ids
                ],
            ]
            graph_index = GraphIndex()
            graph_index.register_node("workspace_core.interaction.hit_test", {})
            execution_index = ExecutionIndex()
            execution_index.register_execution_path(
                "workspace_core.interaction.hit_test", anchors
            )
            ownership_index = OwnershipIndex()
            ownership_index.register_ownership_locality(
                "workspace_core.interaction.hit_test", anchors
            )
            locality_index = LocalityIndex()
            locality_index.register_object_locality(
                "workspace_core.interaction.hit_test", anchors
            )

            graph = WorkspaceGraphBuilder(root).build(
                reachable_files={source},
                runtime_locality_payload=payload,
                runtime_topology_edges=edges,
                graph_index=graph_index,
                execution_index=execution_index,
                ownership_index=ownership_index,
                locality_index=locality_index,
            )
            report = WorkspaceGraphValidator().validate(
                graph,
                graph_index=graph_index,
                execution_index=execution_index,
                ownership_index=ownership_index,
                locality_index=locality_index,
            )

            self.assertEqual(graph.nodes[module_id].node_type, NodeType.MODULE)
            self.assertTrue(report.valid, report.mismatches)

    def test_builder_reuses_unchanged_source_and_handles_updates_and_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sample.py"
            source.write_text("def run():\n    return 1\n", encoding="utf-8")
            builder = WorkspaceGraphBuilder(root)
            payload = {"PECS_ID:sample.run": {"file": "sample.py", "method": "run"}}

            initial = builder.build(set(), payload, [])
            builder.build(set(), payload, [])
            self.assertEqual(builder.last_build_stats["reused_nodes"], 1)

            source.write_text("def run():\n    return 2\n", encoding="utf-8")
            updated = builder.build(set(), payload, [])
            self.assertEqual(builder.last_build_stats["rebuilt_nodes"], 1)
            self.assertNotEqual(
                initial.nodes["PECS_ID:sample.run"].metadata["graph_source_sha256"],
                updated.nodes["PECS_ID:sample.run"].metadata["graph_source_sha256"],
            )

            moved = root / "renamed.py"
            moved.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            builder.build(
                set(),
                {"PECS_ID:renamed.run": {"file": "renamed.py", "method": "run"}},
                [],
            )
            self.assertEqual(builder.last_build_stats["removed_nodes"], 1)
            self.assertEqual(builder.last_build_stats["rebuilt_nodes"], 1)

            builder.build(set(), {}, [])
            self.assertEqual(builder.last_build_stats["removed_nodes"], 1)

    def test_builder_hashes_each_source_file_once_per_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sample.py"
            source.write_text(
                "class Panel:\n    def first(self): pass\n"
                "    def second(self): pass\n",
                encoding="utf-8",
            )
            payload = {
                "PECS_ID:sample.Panel.first": {
                    "file": "sample.py", "class": "Panel", "method": "first",
                },
                "PECS_ID:sample.Panel.second": {
                    "file": "sample.py", "class": "Panel", "method": "second",
                },
            }
            builder = WorkspaceGraphBuilder(root)
            original_source_hash = builder._source_hash

            with patch.object(builder, "_source_hash", wraps=original_source_hash) as hash_spy:
                graph = builder.build({source}, payload, [], entrypoints=[source])
            self.assertEqual(hash_spy.call_count, 1)
            first_hash = graph.nodes["PECS_ID:sample.Panel.first"].metadata[
                "graph_source_sha256"
            ]
            self.assertEqual(
                graph.nodes["PECS_ID:sample.Panel.second"].metadata[
                    "graph_source_sha256"
                ],
                first_hash,
            )

            source.write_text(
                "class Panel:\n    def first(self): return 1\n"
                "    def second(self): return 2\n",
                encoding="utf-8",
            )
            with patch.object(builder, "_source_hash", wraps=original_source_hash) as hash_spy:
                updated = builder.build({source}, payload, [], entrypoints=[source])
            self.assertEqual(hash_spy.call_count, 1)
            self.assertNotEqual(
                first_hash,
                updated.nodes["PECS_ID:sample.Panel.first"].metadata[
                    "graph_source_sha256"
                ],
            )

    def test_builder_does_not_reuse_failed_symlink_hash_across_builds(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            outside_source = Path(outside) / "outside.py"
            outside_source.write_text("def run(): pass\n", encoding="utf-8")
            link = root / "linked.py"
            try:
                link.symlink_to(outside_source)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink creation is unavailable: {type(exc).__name__}")

            builder = WorkspaceGraphBuilder(root)
            payload = {
                "PECS_ID:linked.first": {"file": "linked.py", "method": "first"},
                "PECS_ID:linked.second": {"file": "linked.py", "method": "second"},
            }
            original_source_hash = builder._source_hash
            with patch.object(builder, "_source_hash", wraps=original_source_hash) as hash_spy:
                escaped = builder.build(set(), payload, [])
            self.assertEqual(hash_spy.call_count, 1)
            self.assertNotIn(
                "graph_source_sha256",
                escaped.nodes["PECS_ID:linked.first"].metadata,
            )

            link.unlink()
            internal_source = root / "internal.py"
            internal_source.write_text("def run(): pass\n", encoding="utf-8")
            link.symlink_to(internal_source)
            with patch.object(builder, "_source_hash", wraps=original_source_hash) as hash_spy:
                contained = builder.build(set(), payload, [])
            self.assertEqual(hash_spy.call_count, 1)
            self.assertIn(
                "graph_source_sha256",
                contained.nodes["PECS_ID:linked.first"].metadata,
            )

    def test_validator_reports_valid_for_equivalent_indexes(self) -> None:
        workspace_root = Path("/tmp/pecs-wg-test")
        builder = WorkspaceGraphBuilder(workspace_root)
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "class": "",
                "method": "",
                "runtime_zone": "general_runtime",
            },
        }
        edges: list = []
        graph = builder.build(
            reachable_files=set(),
            runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )

        graph_index = GraphIndex()
        graph_index.register_node(
            "module.file",
            {"object_id": "module.file", "path": "module/file.py"},
        )

        execution_index = ExecutionIndex()
        execution_index.register_execution_path(
            "module.file",
            ["PECS_ID:module.file"],
        )

        ownership_index = OwnershipIndex()
        ownership_index.register_ownership_locality(
            "module.file",
            ["PECS_ID:module.file"],
        )

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=graph_index,
            execution_index=execution_index,
            ownership_index=ownership_index,
            locality_index=locality_index,
        )

        self.assertTrue(report.valid)
        self.assertTrue(report.graph_hash_stable)

    def test_validator_accepts_runtime_owner_locality_without_self_anchor(self) -> None:
        workspace_root = Path("/tmp/pecs-wg-runtime-owner")
        builder = WorkspaceGraphBuilder(workspace_root)
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:action.save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:dialog.open_file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:callback.save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:signal.changed": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:shortcut.save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {
                "from": "PECS_ID:module.file",
                "to": "PECS_ID:action.save",
                "type": "qaction_ownership",
            },
            {
                "from": "PECS_ID:module.file",
                "to": "PECS_ID:dialog.open_file",
                "type": "dialog_launch",
            },
            {
                "from": "PECS_ID:callback.save",
                "to": "PECS_ID:module.file",
                "type": "signal_slot",
            },
            {
                "from": "PECS_ID:module.file",
                "to": "PECS_ID:shortcut.save",
                "type": "shortcut_ownership",
            },
            {
                "from": "PECS_ID:module.file",
                "to": "PECS_ID:signal.changed",
                "type": "signal_slot",
            },
        ]

        graph = builder.build(
            reachable_files=set(),
            runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )

        ownership_index = OwnershipIndex()
        ownership_index.register_ownership_locality(
            "PECS_ID:action.save",
            ["PECS_ID:module.file"],
        )
        ownership_index.register_ownership_locality(
            "PECS_ID:dialog.open_file",
            ["PECS_ID:module.file"],
        )
        ownership_index.register_ownership_locality(
            "PECS_ID:callback.save",
            ["PECS_ID:module.file"],
        )
        ownership_index.register_ownership_locality(
            "PECS_ID:signal.changed",
            ["PECS_ID:module.file"],
        )
        ownership_index.register_ownership_locality(
            "PECS_ID:shortcut.save",
            ["PECS_ID:module.file"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=ownership_index,
            locality_index=LocalityIndex(),
        )

        self.assertTrue(report.valid)

    def test_validator_traverses_source_proven_ownership_for_symbol_locality(self) -> None:
        root = Path("/tmp/pecs-wg-nested-ownership")
        payload = {
            "PECS_ID:module.file": {"file": "module/file.py"},
            "PECS_ID:module.file.Window": {
                "file": "module/file.py", "class": "Window", "method": "",
                "symbol_kind": "class",
            },
            "PECS_ID:module.file.Window.edit": {
                "file": "module/file.py", "class": "Window", "method": "edit",
                "symbol_kind": "method",
            },
            "PECS_ID:module.file.Window.edit.nested": {
                "file": "module/file.py", "class": "", "method": "nested",
                "symbol_kind": "function",
            },
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:module.file.Window",
             "type": "ownership"},
            {"from": "PECS_ID:module.file.Window", "to": "PECS_ID:module.file.Window.edit",
             "type": "ownership"},
            {"from": "PECS_ID:module.file.Window.edit",
             "to": "PECS_ID:module.file.Window.edit.nested", "type": "ownership"},
        ]
        graph = WorkspaceGraphBuilder(root).build(
            reachable_files=set(), runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )
        locality = LocalityIndex()
        locality.register_object_locality(
            "module.file",
            [
                "PECS_ID:module.file",
                "PECS_ID:module.file.Window",
                "PECS_ID:module.file.Window.edit",
                "PECS_ID:module.file.Window.edit.nested",
            ],
        )

        report = WorkspaceGraphValidator().validate(graph, locality_index=locality)

        self.assertTrue(report.valid, report.mismatches)
        self.assertEqual(len(report.mismatches), 0)

    def test_graph_from_dict_roundtrip_preserves_hash(self) -> None:
        workspace_root = Path("/tmp/pecs-wg-roundtrip")
        builder = WorkspaceGraphBuilder(workspace_root)
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "class": "Klass",
                "method": "method",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:module.file.Klass": {
                "file": "module/file.py",
                "class": "Klass",
                "method": "method",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {
                "from": "PECS_ID:module.file",
                "to": "PECS_ID:module.file.Klass",
                "type": "import",
            }
        ]
        graph = builder.build(
            reachable_files=set(),
            runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )
        original_hash = graph.metadata.graph_hash

        rebuilt = Graph.from_dict(graph.to_dict())
        self.assertEqual(rebuilt.metadata.graph_hash, original_hash)
        self.assertEqual(len(rebuilt.nodes), len(graph.nodes))
        self.assertEqual(len(rebuilt.edges), len(graph.edges))


class TestWorkspaceGraphTransitiveValidation(unittest.TestCase):
    """Regression tests for transitive ownership/locality validation."""

    def _build_graph(self, payload, edges):
        builder = WorkspaceGraphBuilder(Path("/tmp/pecs-transitive"))
        return builder.build(
            reachable_files=set(),
            runtime_locality_payload=payload,
            runtime_topology_edges=edges,
        )

    def test_callback_reachable_via_module_action_callback(self):
        """module -> action -> callback: transitive BFS must capture callback."""
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:action.save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:callback.on_save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:action.save", "type": "qaction_ownership"},
            {"from": "PECS_ID:action.save", "to": "PECS_ID:callback.on_save", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        # Locality index: module owns action AND transitive callback
        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:action.save", "PECS_ID:callback.on_save"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"locality mismatches: {report.mismatches}")

    def test_already_prefixed_pecs_id_no_double_prefix(self):
        """Runtime anchor keys already start with PECS_ID: must not get double-prefixed."""
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:action.save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:action.save", "type": "qaction_ownership"},
        ]
        graph = self._build_graph(payload, edges)

        # Locality index with already-prefixed key (as daemon produces for runtime anchors)
        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "PECS_ID:action.save",
            ["PECS_ID:module.file"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"locality mismatches: {report.mismatches}")

    def test_execution_index_with_transitive_callback(self):
        """execution_paths must validate with transitive anchor derivation."""
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:dialog.open_file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:callback.on_open": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:dialog.open_file", "type": "dialog_launch"},
            {"from": "PECS_ID:dialog.open_file", "to": "PECS_ID:callback.on_open", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        execution_index = ExecutionIndex()
        execution_index.register_execution_path(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:dialog.open_file", "PECS_ID:callback.on_open"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=execution_index,
            ownership_index=OwnershipIndex(),
            locality_index=LocalityIndex(),
        )
        self.assertTrue(report.valid, f"execution mismatches: {report.mismatches}")

    def test_runtime_path_index_with_transitive_callback(self):
        """runtime_paths must validate with transitive anchor derivation."""
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:shortcut.ctrl_s": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:callback.on_ctrl_s": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:shortcut.ctrl_s", "type": "shortcut_ownership"},
            {"from": "PECS_ID:shortcut.ctrl_s", "to": "PECS_ID:callback.on_ctrl_s", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        runtime_path_index = RuntimePathIndex()
        runtime_path_index.register_runtime_path(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:shortcut.ctrl_s", "PECS_ID:callback.on_ctrl_s"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=LocalityIndex(),
            runtime_path_index=runtime_path_index,
        )
        self.assertTrue(report.valid, f"runtime_path mismatches: {report.mismatches}")

    def test_transitive_bfs_does_not_explode_with_cycles(self):
        """BFS must handle cycles in the interaction edge graph."""
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:action.a": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:action.b": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:callback.c": {"file": "module/file.py", "runtime_zone": "general_runtime"},
        }
        # action.a -> callback.c, callback.c -> action.a (cycle), both owned by module
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:action.a", "type": "qaction_ownership"},
            {"from": "PECS_ID:module.file", "to": "PECS_ID:action.b", "type": "qaction_ownership"},
            {"from": "PECS_ID:action.a", "to": "PECS_ID:callback.c", "type": "signal_slot"},
            {"from": "PECS_ID:callback.c", "to": "PECS_ID:action.a", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:action.a", "PECS_ID:action.b", "PECS_ID:callback.c"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"locality mismatches: {report.mismatches}")

    def test_runtime_owner_self_anchor_excluded_after_transitive_bfs(self):
        """Runtime owner anchors (action/dialog/callback/shortcut/signal) must have self excluded."""
        payload = {
            "PECS_ID:module.file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:callback.on_save": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:dialog.open_file": {
                "file": "module/file.py",
                "runtime_zone": "general_runtime",
            },
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:dialog.open_file", "type": "dialog_launch"},
            {"from": "PECS_ID:dialog.open_file", "to": "PECS_ID:callback.on_save", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "PECS_ID:callback.on_save",
            ["PECS_ID:module.file", "PECS_ID:dialog.open_file"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"locality mismatches: {report.mismatches}")

    def test_subset_semantics_accepts_superset_in_graph(self):
        """The graph can discover more anchors than the legacy index (subset check)."""
        payload = {
            "PECS_ID:module.a": {
                "file": "module/a.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:module.b": {
                "file": "module/b.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:action.save": {
                "file": "module/a.py",
                "runtime_zone": "general_runtime",
            },
            "PECS_ID:callback.on_save": {
                "file": "module/a.py",
                "runtime_zone": "general_runtime",
            },
        }
        # Both modules own the action, and it connects to a callback
        edges = [
            {"from": "PECS_ID:module.a", "to": "PECS_ID:action.save", "type": "qaction_ownership"},
            {"from": "PECS_ID:module.b", "to": "PECS_ID:action.save", "type": "qaction_ownership"},
            {"from": "PECS_ID:action.save", "to": "PECS_ID:callback.on_save", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        # Locality index only records module.a as owner (canonical),
        # but the graph also finds module.b
        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.a",
            ["PECS_ID:module.a", "PECS_ID:action.save"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        # Should pass because expected ⊆ derived (graph found action.save + callback too)
        self.assertTrue(report.valid, f"mismatches: {report.mismatches}")

    def test_clicked_signal_source_reaches_callback(self):
        """clicked.* intermediate source must anchor its callback via BFS."""
        payload = {
            "PECS_ID:module.file": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:clicked.save_btn": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:callback.on_save": {"file": "module/file.py", "runtime_zone": "general_runtime"},
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:clicked.save_btn", "type": "signal_slot"},
            {"from": "PECS_ID:clicked.save_btn", "to": "PECS_ID:callback.on_save", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:clicked.save_btn", "PECS_ID:callback.on_save"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"mismatches: {report.mismatches}")

    def test_failed_signal_source_reaches_callback(self):
        """failed.* intermediate source must anchor its callback via BFS."""
        payload = {
            "PECS_ID:module.file": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:failed.worker": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:callback.on_worker_failed": {"file": "module/file.py", "runtime_zone": "general_runtime"},
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:failed.worker", "type": "signal_slot"},
            {"from": "PECS_ID:failed.worker", "to": "PECS_ID:callback.on_worker_failed", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:failed.worker", "PECS_ID:callback.on_worker_failed"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"mismatches: {report.mismatches}")

    def test_timeout_signal_source_reaches_callback(self):
        """timeout.* intermediate source must anchor its callback via BFS."""
        payload = {
            "PECS_ID:module.file": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:timeout.refresh_timer": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:callback.on_refresh": {"file": "module/file.py", "runtime_zone": "general_runtime"},
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:timeout.refresh_timer", "type": "signal_slot"},
            {"from": "PECS_ID:timeout.refresh_timer", "to": "PECS_ID:callback.on_refresh", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:timeout.refresh_timer", "PECS_ID:callback.on_refresh"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"mismatches: {report.mismatches}")

    def test_unknown_future_signal_source_reaches_callback(self):
        """A future/invented signal prefix must work without any allowlist changes."""
        payload = {
            "PECS_ID:module.file": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:phaseChange.detector": {"file": "module/file.py", "runtime_zone": "general_runtime"},
            "PECS_ID:callback.on_phase_change": {"file": "module/file.py", "runtime_zone": "general_runtime"},
        }
        edges = [
            {"from": "PECS_ID:module.file", "to": "PECS_ID:phaseChange.detector", "type": "signal_slot"},
            {"from": "PECS_ID:phaseChange.detector", "to": "PECS_ID:callback.on_phase_change", "type": "signal_slot"},
        ]
        graph = self._build_graph(payload, edges)

        locality_index = LocalityIndex()
        locality_index.register_object_locality(
            "module.file",
            ["PECS_ID:module.file", "PECS_ID:phaseChange.detector", "PECS_ID:callback.on_phase_change"],
        )

        validator = WorkspaceGraphValidator()
        report = validator.validate(
            graph,
            graph_index=GraphIndex(),
            execution_index=ExecutionIndex(),
            ownership_index=OwnershipIndex(),
            locality_index=locality_index,
        )
        self.assertTrue(report.valid, f"mismatches: {report.mismatches}")


if __name__ == "__main__":
    unittest.main()

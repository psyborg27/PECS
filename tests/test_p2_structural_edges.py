from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from run_pecs_pro import PECSProRuntime
from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from runtime.daemon.workspace_continuity_daemon import WorkspaceContinuityDaemon
from validation.workspace_graph_validator import WorkspaceGraphValidator

class P2StructuralEdgesTests(unittest.TestCase):
    def test_graph_builder_preserves_existing_callsite_line(self):
        with tempfile.TemporaryDirectory() as folder:
            builder = WorkspaceGraphBuilder(Path(folder).resolve())
            edge = builder._edge_from_dict({
                "from": "PECS_ID:module.caller", "to": "PECS_ID:module.target",
                "type": "method_call", "line": 27,
            })
        self.assertEqual(edge.metadata, {"line": 27})

    def test_conservative_ast_edges(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve(); source=root/'main.py'
            source.write_text('class A:\n def one(self): self.two()\n def two(self): pass\n def dyn(self, x): x.two()\nclass B:\n def two(self): pass\n')
            parts=PECSProRuntime(workspace_root=root).initialize()
            daemon=WorkspaceContinuityDaemon(root, parts['runtime_session'], parts['compact_builder'])
            edges=daemon._extract_runtime_edges(source)
            triples={(e['from'],e['to'],e['type']) for e in edges}
            prefix='PECS_ID:main.A'
            self.assertIn(('PECS_ID:main',prefix,'ownership'),triples)
            self.assertIn((prefix,prefix+'.one','ownership'),triples)
            self.assertIn((prefix+'.one',prefix+'.two','method_call'),triples)
            self.assertNotIn((prefix+'.dyn',prefix+'.two','method_call'),triples)

    def test_nested_ownership_and_calls_preserve_lexical_scope(self):
        source_text = (
            "class A:\n"
            "    def one(self):\n"
            "        def nested():\n"
            "            def leaf():\n"
            "                return 1\n"
            "            leaf()\n"
            "        nested()\n"
            "        self.two()\n"
            "        def other():\n"
            "            def leaf():\n"
            "                return 2\n"
            "            leaf()\n"
            "        other()\n"
            "    def two(self):\n"
            "        return 2\n"
            "\n"
            "def outer():\n"
            "    def nested():\n"
            "        def leaf():\n"
            "            return 3\n"
            "        leaf()\n"
            "    nested()\n"
            "\n"
            "def unrelated():\n"
            "    def similarly_named():\n"
            "        return 4\n"
            "    def caller():\n"
            "        not_similarly_named()\n"
            "        receiver.similarly_named()\n"
            "    caller()\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root / "main.py"
            source.write_text(source_text, encoding="utf-8")
            parts = PECSProRuntime(workspace_root=root).initialize()
            daemon = WorkspaceContinuityDaemon(
                workspace_root=root,
                runtime_session=parts["runtime_session"],
                compact_builder=parts["compact_builder"],
            )
            daemon._populate_runtime_indexes({source})
            graph = WorkspaceGraphBuilder(root).build(
                reachable_files=set(),
                runtime_locality_payload=daemon.runtime_locality_payload,
                runtime_topology_edges=daemon.runtime_topology_edges,
            )

        triples = {
            (edge.source_node_id, edge.target_node_id, edge.edge_type.value)
            for edge in graph.edges.values()
        }
        expected = {
            ("PECS_ID:main.A", "PECS_ID:main.A.one", "ownership"),
            ("PECS_ID:main.A.one", "PECS_ID:main.A.one.nested", "ownership"),
            ("PECS_ID:main.A.one.nested", "PECS_ID:main.A.one.nested.leaf", "ownership"),
            ("PECS_ID:main.A.one", "PECS_ID:main.A.one.nested", "method_call"),
            ("PECS_ID:main.A.one.nested", "PECS_ID:main.A.one.nested.leaf", "method_call"),
            ("PECS_ID:main.A.one", "PECS_ID:main.A.two", "method_call"),
            ("PECS_ID:main.A.one", "PECS_ID:main.A.one.other", "ownership"),
            ("PECS_ID:main.A.one.other", "PECS_ID:main.A.one.other.leaf", "ownership"),
            ("PECS_ID:main.A.one.other", "PECS_ID:main.A.one.other.leaf", "method_call"),
            ("PECS_ID:main", "PECS_ID:main.outer", "ownership"),
            ("PECS_ID:main.outer", "PECS_ID:main.outer.nested", "ownership"),
            ("PECS_ID:main.outer", "PECS_ID:main.outer.nested", "method_call"),
            ("PECS_ID:main.outer.nested", "PECS_ID:main.outer.nested.leaf", "ownership"),
            ("PECS_ID:main.outer.nested", "PECS_ID:main.outer.nested.leaf", "method_call"),
        }
        self.assertTrue(expected <= triples)
        self.assertNotIn(
            ("PECS_ID:main.unrelated.caller", "PECS_ID:main.unrelated.similarly_named", "method_call"),
            triples,
        )
        self.assertIn(
            "PECS_ID:main.A.one.nested.leaf", graph.nodes
        )
        self.assertIn(
            "PECS_ID:main.A.one.other.leaf", graph.nodes
        )
        self.assertEqual(graph.nodes["PECS_ID:main.A.one.nested"].node_type.value, "function")
        self.assertEqual(graph.nodes["PECS_ID:main.A.one"].node_type.value, "method")
        self.assertEqual(graph.nodes["PECS_ID:main.outer"].node_type.value, "function")

    def test_nested_declarations_in_control_flow_have_source_parent_ownership(self):
        source_text = (
            "try:\n"
            "    class Outer:\n"
            "        def build(self):\n"
            "            if True:\n"
            "                class Nested:\n"
            "                    def child(self):\n"
            "                        return 1\n"
            "                def local():\n"
            "                    return Nested()\n"
            "            try:\n"
            "                raise ValueError()\n"
            "            except ValueError:\n"
            "                def recovered():\n"
            "                    return 2\n"
            "            return local()\n"
            "except Exception:\n"
            "    def fallback():\n"
            "        return 3\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root / "main.py"
            source.write_text(source_text, encoding="utf-8")
            parts = PECSProRuntime(workspace_root=root).initialize()
            daemon = WorkspaceContinuityDaemon(
                workspace_root=root,
                runtime_session=parts["runtime_session"],
                compact_builder=parts["compact_builder"],
            )
            daemon._populate_runtime_indexes({source})
            graph = WorkspaceGraphBuilder(root).build(
                reachable_files={source},
                runtime_locality_payload=daemon.runtime_locality_payload,
                runtime_topology_edges=daemon.runtime_topology_edges,
                graph_index=parts["graph_index"],
                execution_index=parts["execution_index"],
                ownership_index=parts["topology_retriever"].ownership_index,
                locality_index=parts["locality_index"],
            )
            report = WorkspaceGraphValidator().validate(
                graph,
                graph_index=parts["graph_index"],
                execution_index=parts["execution_index"],
                ownership_index=parts["topology_retriever"].ownership_index,
                locality_index=parts["locality_index"],
            )

        ownership = {
            (edge.source_node_id, edge.target_node_id, edge.edge_type.value)
            for edge in graph.edges.values()
        }
        expected = {
            ("PECS_ID:main", "PECS_ID:main.Outer", "ownership"),
            ("PECS_ID:main.Outer", "PECS_ID:main.Outer.build", "ownership"),
            ("PECS_ID:main.Outer.build", "PECS_ID:main.Outer.build.Nested", "ownership"),
            ("PECS_ID:main.Outer.build.Nested", "PECS_ID:main.Outer.build.Nested.child", "ownership"),
            ("PECS_ID:main.Outer.build", "PECS_ID:main.Outer.build.local", "ownership"),
            ("PECS_ID:main.Outer.build", "PECS_ID:main.Outer.build.recovered", "ownership"),
            ("PECS_ID:main", "PECS_ID:main.fallback", "ownership"),
        }
        self.assertTrue(expected <= ownership)
        self.assertIn(
            ("PECS_ID:main.Outer.build", "PECS_ID:main.Outer.build.local", "method_call"),
            ownership,
        )
        self.assertNotIn("PECS_ID:main.Outer.fallback", graph.nodes)
        self.assertTrue(set(graph.nodes) <= set(daemon.runtime_locality_payload))
        self.assertTrue(report.valid, report.mismatches)

    def test_reexported_symbol_does_not_become_case_folded_module_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            package = root / "workspace_core"
            package.mkdir()
            (package / "__init__.py").write_text(
                "from .bounds import Bounds\n", encoding="utf-8"
            )
            (package / "bounds.py").write_text(
                "class Bounds:\n    pass\n", encoding="utf-8"
            )
            consumer = root / "consumer.py"
            consumer.write_text(
                "from workspace_core import Bounds\n", encoding="utf-8"
            )
            parts = PECSProRuntime(workspace_root=root).initialize()
            daemon = WorkspaceContinuityDaemon(
                workspace_root=root,
                runtime_session=parts["runtime_session"],
                compact_builder=parts["compact_builder"],
            )

            self.assertIsNone(
                daemon._resolve_module_to_path("workspace_core.Bounds", consumer, 0)
            )
            reachable = daemon._resolve_runtime_reachable_files([consumer])
            self.assertEqual(
                reachable,
                {consumer, package / "__init__.py", package / "bounds.py"},
            )
            daemon._populate_runtime_indexes(reachable)
            graph = WorkspaceGraphBuilder(root).build(
                reachable_files=reachable,
                runtime_locality_payload=daemon.runtime_locality_payload,
                runtime_topology_edges=daemon.runtime_topology_edges,
                graph_index=parts["graph_index"],
                execution_index=parts["execution_index"],
                ownership_index=parts["topology_retriever"].ownership_index,
                locality_index=parts["locality_index"],
            )

        self.assertIn("PECS_ID:workspace_core.bounds.Bounds", graph.nodes)
        self.assertNotIn("PECS_ID:workspace_core.Bounds", graph.nodes)
        self.assertNotIn("workspace_core.Bounds", parts["graph_index"].node_index)
        imports = {
            (edge.source_node_id, edge.target_node_id, edge.edge_type.value)
            for edge in graph.edges.values()
        }
        self.assertIn(
            ("PECS_ID:consumer", "PECS_ID:workspace_core.__init__", "import"),
            imports,
        )
        self.assertIn(
            ("PECS_ID:workspace_core.__init__", "PECS_ID:workspace_core.bounds", "import"),
            imports,
        )

if __name__ == '__main__': unittest.main()

from __future__ import annotations

import ast
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_graph.builders.workspace_graph_builder import WorkspaceGraphBuilder
from runtime.workspace import static_workspace_graph
from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data
from run_pecs_pro import PECSProRuntime
from runtime.daemon.workspace_continuity_daemon import WorkspaceContinuityDaemon


class StaticWorkspaceGraphTests(unittest.TestCase):
    def setUp(self):
        self.root = "/synthetic/Beta 2"
        self.wrapper = (
            b"from qt_large_pdf_viewer_new_20251201 import "
            b"QtLargePDFViewer_new_20251201 as Viewer\n"
            b"class Dialog:\n"
            b"    def __init__(self):\n"
            b"        self.viewer = Viewer()\n"
            b"    def open(self):\n"
            b"        self.viewer.load_pdf()\n"
        )
        self.viewer = (
            b"class QtLargePDFViewer_new_20251201:\n"
            b"    def load_pdf(self):\n"
            b"        pass\n"
        )

    def _build(self, sources, expected=None):
        return build_static_workspace_graph_data(self.root, sources, expected)

    def test_nested_helper_calls_are_wired_with_source_ranges_and_shadowing(self):
        source = (
            b"def extract():\n"
            b"    def normalize_page_token(value):\n"
            b"        return value\n"
            b"    def validate_sequence(value):\n"
            b"        return value\n"
            b"    normalized = normalize_page_token(1)\n"
            b"    return validate_sequence(normalized)\n"
            b"def shadowed(normalize_page_token):\n"
            b"    return normalize_page_token(1)\n"
        )
        result = self._build({"auto_toc.py": source})
        edges = [
            edge for edge in result.runtime_topology_edges
            if edge["derivation"] == "ast_nested_function_call"
        ]
        self.assertEqual(
            {(edge["from"], edge["to"], edge["line"]) for edge in edges},
            {
                ("PECS_ID:auto_toc.extract", "PECS_ID:auto_toc.extract.normalize_page_token", 6),
                ("PECS_ID:auto_toc.extract", "PECS_ID:auto_toc.extract.validate_sequence", 7),
            },
        )
        for edge in edges:
            self.assertEqual(edge["source_file"], "auto_toc.py")
            self.assertEqual(edge["target_file"], "auto_toc.py")
            self.assertEqual(edge["runtime_observation"], "unknown")

    def test_unique_same_module_function_calls_emit_hash_bound_static_edges(self):
        source = (
            b"def extract_toc_from_pdf():\n"
            b"    return _extract_with_opencv_grid()\n"
            b"def reextract_opencv_page_data():\n"
            b"    return _extract_with_opencv_grid()\n"
            b"def _extract_with_opencv_grid():\n"
            b"    return []\n"
        )
        result = self._build({"auto_toc_camlt.py": source})
        edges = [
            edge for edge in result.runtime_topology_edges
            if edge.get("derivation") == "ast_same_module_function_call"
        ]
        self.assertEqual(
            {(edge["from"], edge["to"], edge["line"]) for edge in edges},
            {
                ("PECS_ID:auto_toc_camlt.extract_toc_from_pdf",
                 "PECS_ID:auto_toc_camlt._extract_with_opencv_grid", 2),
                ("PECS_ID:auto_toc_camlt.reextract_opencv_page_data",
                 "PECS_ID:auto_toc_camlt._extract_with_opencv_grid", 4),
            },
        )
        for edge in edges:
            self.assertEqual(edge["source_file"], "auto_toc_camlt.py")
            self.assertEqual(edge["target_file"], "auto_toc_camlt.py")
            self.assertEqual(edge["static_evidence"], "ast_possible_wiring")
            self.assertEqual(edge["runtime_observation"], "unknown")

    def test_same_module_calls_reject_ambiguous_conditional_or_shadowed_targets(self):
        sources = {
            "duplicate.py": (
                b"def caller():\n    target()\n"
                b"def target():\n    pass\n"
                b"def target():\n    pass\n"
            ),
            "conditional.py": (
                b"def caller():\n    target()\n"
                b"if True:\n    def target():\n        pass\n"
            ),
            "assigned.py": (
                b"def caller():\n    target()\n"
                b"def target():\n    pass\n"
                b"target = replacement\n"
            ),
            "parameter.py": (
                b"def caller(target):\n    target()\n"
                b"def target():\n    pass\n"
            ),
        }
        for path, source in sources.items():
            with self.subTest(path=path):
                result = self._build({path: source})
                self.assertFalse([
                    edge for edge in result.runtime_topology_edges
                    if edge.get("derivation") == "ast_same_module_function_call"
                ])

    def test_nested_helper_binding_rejects_reassignment_and_conditional_definition(self):
        source = (
            b"def extract(replacement):\n"
            b"    def rebound(value):\n"
            b"        return value\n"
            b"    rebound = replacement\n"
            b"    rebound(1)\n"
            b"    if replacement:\n"
            b"        def conditional(value):\n"
            b"            return value\n"
            b"    conditional(1)\n"
            b"def nonlocal_case():\n"
            b"    def outer(value):\n"
            b"        return value\n"
            b"    def inner():\n"
            b"        nonlocal outer\n"
            b"        return outer(1)\n"
            b"    return inner()\n"
        )
        result = self._build({"auto_toc.py": source})
        nested_edges = [
            edge for edge in result.runtime_topology_edges
            if edge["derivation"] == "ast_nested_function_call"
        ]
        self.assertEqual(
            {(edge["from"], edge["to"]) for edge in nested_edges},
            {("PECS_ID:auto_toc.nonlocal_case", "PECS_ID:auto_toc.nonlocal_case.inner")},
        )

    def test_graph_reuses_one_ast_parse_per_source_file(self):
        with patch(
            "runtime.workspace.static_workspace_graph.ast.parse",
            wraps=ast.parse,
        ) as parse:
            result = self._build({"viewer.py": self.viewer})
        parse.assert_called_once()
        self.assertEqual(len(result.runtime_locality_payload), 3)

    def test_module_shadow_scan_is_reused_for_every_function_in_a_file(self):
        source = (
            b"class Writer:\n"
            b"    pass\n"
            b"def begin_one():\n"
            b"    yield Writer()\n"
            b"def begin_two():\n"
            b"    yield Writer()\n"
        )
        with patch(
            "runtime.workspace.static_workspace_graph._module_level_stores",
            wraps=static_workspace_graph._module_level_stores,
        ) as scan:
            self._build({"workspace.py": source})
        scan.assert_called_once()

    def test_graph_output_fingerprint_preserves_nodes_edges_and_source_provenance(self):
        sources = {
            "new files/controller.py": (
                b"from pdf_canvas_viewer import PDFCanvasViewer\n"
                b"class MainWindow:\n"
                b"    def __init__(self):\n"
                b"        self.viewer = PDFCanvasViewer()\n"
                b"    def open(self):\n"
                b"        self.viewer.clear_selection()\n"
            ),
            "pdf_canvas_viewer.py": (
                b"class PDFCanvasViewer:\n"
                b"    def clear_selection(self):\n"
                b"        self.clear_selection_if_scrolled()\n"
                b"    def clear_selection_if_scrolled(self):\n"
                b"        return True\n"
            ),
            "Backups/controller.py": (
                b"from pdf_canvas_viewer import PDFCanvasViewer\n"
                b"class MainWindow:\n"
                b"    def __init__(self):\n"
                b"        self.viewer = PDFCanvasViewer()\n"
                b"    def open(self):\n"
                b"        self.viewer.clear_selection()\n"
            ),
            "Backups/pdf_canvas_viewer.py": (
                b"class PDFCanvasViewer:\n"
                b"    def clear_selection(self):\n"
                b"        self.clear_selection_if_scrolled()\n"
                b"    def clear_selection_if_scrolled(self):\n"
                b"        return True\n"
            ),
        }
        result = build_static_workspace_graph_data("/synthetic/fingerprint", sources)
        canonical = json.dumps(
            {
                "locality": result.runtime_locality_payload,
                "edges": result.runtime_topology_edges,
                "hashes": result.source_sha256_by_file,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        self.assertEqual(
            hashlib.sha256(canonical).hexdigest(),
            "12cb4d03f1363cf4a0ed2cdfbc1b9832a23c087c76b1298e66c0b8f3169f5c4e",
        )

    def test_actual_scoped_source_shape_builds_directed_edges_through_graph_builder(self):
        sources = {
            "Qt/auto_toc_dialog_rewrite.py": self.wrapper,
            "qt_large_pdf_viewer_new_20251201.py": self.viewer,
        }
        result = self._build(sources)
        route = [
            edge for edge in result.runtime_topology_edges
            if edge["type"] == "method_call"
            and edge["to"].endswith("QtLargePDFViewer_new_20251201.load_pdf")
        ]
        self.assertEqual(len(route), 1)
        edge = route[0]
        self.assertTrue(edge["from"].endswith("Dialog.open"))
        self.assertEqual(edge["line"], 6)
        self.assertEqual(edge["callsite_lines"], [6])
        self.assertEqual(edge["source_range"], {"start": 5, "end": 6})
        self.assertEqual(edge["target_range"], {"start": 2, "end": 3})
        self.assertEqual(edge["source_workspace_root"], self.root)
        self.assertEqual(edge["target_workspace_root"], self.root)
        self.assertEqual(edge["source_file"], "Qt/auto_toc_dialog_rewrite.py")
        self.assertEqual(edge["target_file"], "qt_large_pdf_viewer_new_20251201.py")
        self.assertEqual(edge["runtime_observation"], "unknown")
        self.assertEqual(edge["static_evidence"], "ast_possible_wiring")
        graph = WorkspaceGraphBuilder(Path(self.root)).build(
            reachable_files=set(),
            runtime_locality_payload=result.runtime_locality_payload,
            runtime_topology_edges=result.runtime_topology_edges,
        )
        graph_edge = next(item for item in graph.edges.values()
                          if item.source_node_id == edge["from"]
                          and item.target_node_id == edge["to"])
        self.assertEqual(graph_edge.metadata["line"], 6)
        self.assertEqual(graph_edge.metadata["derivation"], "ast_unique_instance_member_method_call")
        self.assertEqual(graph_edge.metadata["target_sha256"], hashlib.sha256(self.viewer).hexdigest())

    def test_module_alias_and_constructor_edges_are_static_and_precise(self):
        source = (
            b"import qt_large_pdf_viewer_new_20251201 as viewer_module\n"
            b"def make():\n"
            b"    return viewer_module.QtLargePDFViewer_new_20251201()\n"
        )
        result = self._build({
            "Qt/factory.py": source,
            "qt_large_pdf_viewer_new_20251201.py": self.viewer,
        })
        imported = [edge for edge in result.runtime_topology_edges if edge["type"] == "import"]
        constructed = [edge for edge in result.runtime_topology_edges
                       if edge["derivation"] == "ast_constructor_call"]
        self.assertEqual(len(imported), 1)
        self.assertEqual(len(constructed), 1)
        self.assertEqual(constructed[0]["line"], 3)
        self.assertEqual(constructed[0]["runtime_observation"], "unknown")

    def test_function_local_import_constructor_resolves_same_body(self):
        result = self._build({
            "Qt/factory.py": (
                b"def launch():\n"
                b"    from Qt.dialog import Dialog as LocalDialog\n"
                b"    return LocalDialog()\n"
            ),
            "Qt/dialog.py": b"class Dialog:\n    pass\n",
        })
        edges = [edge for edge in result.runtime_topology_edges
                 if edge.get("derivation") == "ast_constructor_call"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["from"], "PECS_ID:Qt.factory.launch")
        self.assertEqual(edges[0]["to"], "PECS_ID:Qt.dialog.Dialog")
        self.assertEqual(edges[0]["line"], 3)
        self.assertEqual(edges[0]["supporting_import_line"], 2)
        self.assertEqual(edges[0]["source_range"], {"start": 1, "end": 3})
        self.assertEqual(edges[0]["target_range"], {"start": 1, "end": 2})
        self.assertEqual(edges[0]["callsite_source_sha256"], hashlib.sha256(
            b"def launch():\n"
            b"    from Qt.dialog import Dialog as LocalDialog\n"
            b"    return LocalDialog()\n"
        ).hexdigest())
        self.assertEqual(edges[0]["runtime_observation"], "unknown")

    def test_function_local_import_constructor_resolves_inside_try_body(self):
        result = self._build({
            "launcher.py": (
                b"def launch():\n"
                b"    try:\n"
                b"        from dialogs import MainDialog\n"
                b"        return MainDialog()\n"
                b"    except ImportError:\n"
                b"        return None\n"
            ),
            "dialogs.py": b"class MainDialog:\n    pass\n",
        })
        edges = [edge for edge in result.runtime_topology_edges
                 if edge.get("derivation") == "ast_constructor_call"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["to"], "PECS_ID:dialogs.MainDialog")
        self.assertEqual(edges[0]["line"], 4)

    def test_function_local_import_constructor_respects_same_line_column_order(self):
        after = self._build({
            "launcher.py": (
                b"def launch():\n"
                b"    from dialogs import MainDialog as LocalDialog; LocalDialog()\n"
            ),
            "dialogs.py": b"class MainDialog:\n    pass\n",
        })
        after_edges = [edge for edge in after.runtime_topology_edges
                       if edge.get("derivation") == "ast_constructor_call"]
        self.assertEqual(len(after_edges), 1)
        self.assertEqual(after_edges[0]["line"], 2)
        self.assertEqual(after_edges[0]["supporting_import_line"], 2)

        before = self._build({
            "launcher.py": (
                b"def launch():\n"
                b"    LocalDialog(); from dialogs import MainDialog as LocalDialog\n"
            ),
            "dialogs.py": b"class MainDialog:\n    pass\n",
        })
        self.assertFalse(any(
            edge.get("derivation") == "ast_constructor_call"
            for edge in before.runtime_topology_edges
        ))

    def test_function_local_import_constructor_fails_closed_for_cross_block_or_shadow(self):
        sources = {
            "launcher.py": (
                b"def launch():\n"
                b"    try:\n"
                b"        from dialogs import MainDialog\n"
                b"    except ImportError:\n"
                b"        pass\n"
                b"    return MainDialog()\n"
                b"def shadow():\n"
                b"    from dialogs import MainDialog as LocalDialog\n"
                b"    LocalDialog = factory\n"
                b"    return LocalDialog()\n"
            ),
            "dialogs.py": b"class MainDialog:\n    pass\n",
        }
        result = self._build(sources)
        self.assertFalse(any(
            edge.get("derivation") == "ast_constructor_call"
            and edge.get("to") == "PECS_ID:dialogs.MainDialog"
            for edge in result.runtime_topology_edges
        ))

    def test_function_local_import_constructor_rejects_duplicate_target_definitions(self):
        result = self._build({
            "launcher.py": (
                b"def launch():\n"
                b"    from dialogs import MainDialog\n"
                b"    return MainDialog()\n"
            ),
            "dialogs.py": (
                b"class MainDialog:\n    pass\n"
                b"class MainDialog:\n    pass\n"
            ),
        })
        self.assertFalse(any(
            edge.get("derivation") == "ast_constructor_call"
            and edge.get("to") == "PECS_ID:dialogs.MainDialog"
            for edge in result.runtime_topology_edges
        ))

    def test_function_local_import_constructor_rejects_duplicate_alias_blocks(self):
        result = self._build({
            "launcher.py": (
                b"def launch(flag):\n"
                b"    from dialogs import MainDialog as LocalDialog\n"
                b"    try:\n"
                b"        from dialogs import MainDialog as LocalDialog\n"
                b"        return LocalDialog()\n"
                b"    except ImportError:\n"
                b"        return None\n"
            ),
            "dialogs.py": b"class MainDialog:\n    pass\n",
        })
        self.assertFalse(any(
            edge.get("derivation") == "ast_constructor_call"
            and edge.get("to") == "PECS_ID:dialogs.MainDialog"
            for edge in result.runtime_topology_edges
        ))

    def test_unsupported_nested_local_import_shadows_module_alias(self):
        result = self._build({
            "launcher.py": (
                b"from original import MainDialog\n"
                b"def launch(flag):\n"
                b"    result = MainDialog()\n"
                b"    if flag:\n"
                b"        from dialogs import MainDialog\n"
                b"    return result\n"
            ),
            "original.py": b"class MainDialog:\n    pass\n",
            "dialogs.py": b"class MainDialog:\n    pass\n",
        })
        self.assertFalse(any(
            edge.get("derivation") == "ast_constructor_call"
            and edge.get("to") == "PECS_ID:original.MainDialog"
            for edge in result.runtime_topology_edges
        ))

    def test_same_module_constructor_inside_yield_emits_static_edge_without_promoting_caller(self):
        source = (
            b"class _MacBoundedArtifactWriter:\n"
            b"    pass\n"
            b"class _MacArtifactArea:\n"
            b"    @contextmanager\n"
            b"    def begin_stream(self, sink):\n"
            b"        yield draft, _MacBoundedArtifactWriter(sink)\n"
        )
        result = self._build({"workspace_orchestrator/publication_mac.py": source})
        target = (
            "PECS_ID:workspace_orchestrator.publication_mac."
            "_MacBoundedArtifactWriter"
        )
        caller = (
            "PECS_ID:workspace_orchestrator.publication_mac."
            "_MacArtifactArea.begin_stream"
        )
        edges = [
            edge for edge in result.runtime_topology_edges
            if edge["from"] == caller and edge["to"] == target
        ]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["derivation"], "ast_constructor_call")
        self.assertEqual(edges[0]["line"], 6)
        self.assertEqual(edges[0]["static_evidence"], "ast_possible_wiring")
        self.assertEqual(edges[0]["runtime_observation"], "unknown")
        self.assertEqual(
            result.runtime_locality_payload[caller]["source_binding"]["state"],
            "uncertain",
        )

    def test_imported_constructor_shadowed_by_parameter_emits_no_false_edge(self):
        result = self._build({
            "writer.py": b"class Writer:\n    pass\n",
            "area.py": (
                b"from writer import Writer\n"
                b"def begin(Writer):\n"
                b"    yield Writer()\n"
            ),
        })
        writer = "PECS_ID:writer.Writer"
        self.assertFalse(any(
            edge["to"] == writer
            and edge["derivation"] == "ast_constructor_call"
            for edge in result.runtime_topology_edges
        ))

    def test_unique_same_class_self_method_calls_preserve_exact_callsite(self):
        source = (
            b"class PDFCanvasViewer:\n"
            b"    def mouseMoveEvent(self, event):\n"
            b"        self._update_selected_boxes()\n"
            b"    def _update_selected_boxes(self):\n"
            b"        self._update_cross_page_selection()\n"
            b"    def _update_cross_page_selection(self):\n"
            b"        return True\n"
        )
        result = self._build({"pdf_canvas_viewer.py": source})
        edges = [
            edge for edge in result.runtime_topology_edges
            if edge.get("type") == "method_call"
            and edge.get("derivation") == "ast_same_class_instance_method_call"
        ]
        self.assertEqual(len(edges), 2)
        self.assertEqual(
            {(edge["from"].rsplit(".", 1)[-1], edge["to"].rsplit(".", 1)[-1], edge["line"]) for edge in edges},
            {
                ("mouseMoveEvent", "_update_selected_boxes", 3),
                ("_update_selected_boxes", "_update_cross_page_selection", 5),
            },
        )
        self.assertTrue(all(edge["runtime_observation"] == "unknown" for edge in edges))

    def test_bound_qt_signal_slot_routes_to_unique_local_worker_method(self):
        source = (
            b"class _OcrExtractionWorker:\n"
            b"    def run(self):\n"
            b"        return True\n"
            b"class AutoTOCDialog:\n"
            b"    def start_ocr(self):\n"
            b"        worker = _OcrExtractionWorker()\n"
            b"        thread = QThread()\n"
            b"        thread.started.connect(worker.run)\n"
        )
        result = self._build({"Qt/auto_toc_dialog_rewrite.py": source})
        edges = [
            edge for edge in result.runtime_topology_edges
            if edge.get("derivation") == "ast_bound_signal_slot_method"
        ]
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertTrue(edge["from"].endswith("AutoTOCDialog.start_ocr"))
        self.assertTrue(edge["to"].endswith("_OcrExtractionWorker.run"))
        self.assertEqual(edge["type"], "signal_slot")
        self.assertEqual(edge["line"], 8)
        self.assertEqual(edge["callsite_lines"], [8])
        self.assertEqual(edge["runtime_observation"], "unknown")
        self.assertEqual(edge["static_evidence"], "ast_possible_wiring")

    def test_unique_local_instance_call_requires_prior_direct_construction(self):
        before = (
            b"class MappingDialog:\n"
            b"    def get_mapping(self): return []\n"
            b"class Controller:\n"
            b"    def collect(self):\n"
            b"        dialog = MappingDialog()\n"
            b"        return dialog.get_mapping()\n"
        )
        after = (
            b"class MappingDialog:\n"
            b"    def get_mapping(self): return []\n"
            b"class Controller:\n"
            b"    def collect(self):\n"
            b"        result = dialog.get_mapping()\n"
            b"        dialog = MappingDialog()\n"
            b"        return result\n"
        )
        same_line_before = (
            b"class MappingDialog:\n"
            b"    def get_mapping(self): return []\n"
            b"class Controller:\n"
            b"    def collect(self):\n"
            b"        dialog = MappingDialog(); return dialog.get_mapping()\n"
        )

        for name, source, expected in (
            ("before.py", before, True),
            ("after.py", after, False),
            ("same_line.py", same_line_before, True),
        ):
            with self.subTest(name=name):
                result = self._build({name: source})
                edges = [
                    edge for edge in result.runtime_topology_edges
                    if edge.get("derivation") == "ast_unique_local_instance_method_call"
                    and edge.get("to", "").endswith("MappingDialog.get_mapping")
                ]
                self.assertEqual(bool(edges), expected)

    def test_qt_signal_slot_does_not_bind_ambiguous_or_dynamic_receivers(self):
        dynamic = (
            b"class Controller:\n"
            b"    def start(self, worker, thread):\n"
            b"        thread.started.connect(worker.run)\n"
        )
        duplicate = (
            b"class Worker:\n"
            b"    def run(self): pass\n"
            b"class Worker:\n"
            b"    def run(self): pass\n"
            b"class Controller:\n"
            b"    def start(self):\n"
            b"        worker = Worker()\n"
            b"        thread = QThread()\n"
            b"        thread.started.connect(worker.run)\n"
        )
        for source in (dynamic, duplicate):
            with self.subTest(source=source[:50]):
                result = self._build({"worker.py": source})
                self.assertFalse(any(
                    edge.get("derivation") == "ast_bound_signal_slot_method"
                    for edge in result.runtime_topology_edges
                ))

    def test_same_class_self_method_call_rejects_shadowing_and_duplicate_definitions(self):
        shadowed = (
            b"class Viewer:\n"
            b"    def caller(self):\n"
            b"        self.target()\n"
            b"    def target(self):\n"
            b"        pass\n"
            b"    def rebind(self):\n"
            b"        self.target = resolve()\n"
        )
        result = self._build({"viewer.py": shadowed})
        self.assertFalse(any(
            edge.get("derivation") == "ast_same_class_instance_method_call"
            for edge in result.runtime_topology_edges
        ))

        duplicate = (
            b"class Viewer:\n"
            b"    def caller(self): self.target()\n"
            b"    def target(self): pass\n"
            b"class Viewer:\n"
            b"    def target(self): pass\n"
        )
        result = self._build({"viewer.py": duplicate})
        self.assertFalse(any(
            edge.get("derivation") == "ast_same_class_instance_method_call"
            for edge in result.runtime_topology_edges
        ))

    def test_ambiguous_shadowed_conditional_and_dynamic_receivers_are_not_edges(self):
        source = (
            b"from qt_large_pdf_viewer_new_20251201 import "
            b"QtLargePDFViewer_new_20251201 as Viewer\n"
            b"Viewer = resolve_at_runtime()\n"
            b"class Dialog:\n"
            b"    def __init__(self):\n"
            b"        if enabled():\n"
            b"            self.viewer = Viewer()\n"
            b"        self.viewer = resolve_at_runtime()\n"
            b"    def open(self, viewer):\n"
            b"        viewer.load_pdf()\n"
        )
        result = self._build({
            "Qt/auto_toc_dialog_rewrite.py": source,
            "qt_large_pdf_viewer_new_20251201.py": self.viewer,
        })
        self.assertFalse(any(edge["type"] == "method_call" for edge in result.runtime_topology_edges))

    def test_copies_are_distinct_and_no_cross_copy_edges_are_borrowed(self):
        sources = {
            "Qt/auto_toc_dialog_rewrite.py": self.wrapper,
            "qt_large_pdf_viewer_new_20251201.py": self.viewer,
            "Backups/auto_toc_dialog_rewrite.py": self.wrapper,
            "Backups/qt_large_pdf_viewer_new_20251201.py": self.viewer,
        }
        result = self._build(sources)
        calls = [edge for edge in result.runtime_topology_edges
                 if edge["derivation"] == "ast_unique_instance_member_method_call"]
        self.assertEqual(len(calls), 2)
        pairs = {(edge["source_file"], edge["target_file"]) for edge in calls}
        self.assertEqual(pairs, {
            ("Qt/auto_toc_dialog_rewrite.py", "qt_large_pdf_viewer_new_20251201.py"),
            ("Backups/auto_toc_dialog_rewrite.py", "Backups/qt_large_pdf_viewer_new_20251201.py"),
        })
        self.assertEqual(len({edge["from"] for edge in calls}), 2)
        self.assertEqual(len({edge["to"] for edge in calls}), 2)

    def test_expected_hash_gates_current_manual_edit_and_missing_snapshot(self):
        current = self.viewer + b"\n# current manual edit\n"
        expected = {"qt_large_pdf_viewer_new_20251201.py": hashlib.sha256(self.viewer).hexdigest()}
        result = self._build({"qt_large_pdf_viewer_new_20251201.py": current}, expected)
        self.assertNotIn("qt_large_pdf_viewer_new_20251201.py", result.source_sha256_by_file)
        result = self._build({"qt_large_pdf_viewer_new_20251201.py": current})
        self.assertEqual(result.source_sha256_by_file["qt_large_pdf_viewer_new_20251201.py"], hashlib.sha256(current).hexdigest())
        self.assertEqual(result.runtime_locality_payload["PECS_ID:qt_large_pdf_viewer_new_20251201.QtLargePDFViewer_new_20251201.load_pdf"]["line_range"], {"start": 2, "end": 3})
        self.assertEqual(self._build({}).runtime_topology_edges, [])

    def test_lexical_escape_and_noncanonical_paths_are_rejected(self):
        result = self._build({
            "../Beta 2 backup/qt_large_pdf_viewer_new_20251201.py": self.viewer,
            "/outside/qt_large_pdf_viewer_new_20251201.py": self.viewer,
            "./qt_large_pdf_viewer_new_20251201.py": self.viewer,
        })
        self.assertEqual(result.runtime_locality_payload, {})
        self.assertEqual(result.runtime_topology_edges, [])


    def test_duplicate_target_definitions_are_not_resolved_as_unique_callable(self):
        ambiguous_viewer = (
            b"class QtLargePDFViewer_new_20251201:\n"
            b"    def load_pdf(self): pass\n"
            b"class QtLargePDFViewer_new_20251201:\n"
            b"    def load_pdf(self): pass\n"
        )
        result = self._build({
            "Qt/auto_toc_dialog_rewrite.py": self.wrapper,
            "qt_large_pdf_viewer_new_20251201.py": ambiguous_viewer,
        })
        self.assertFalse(any(edge["type"] == "method_call" for edge in result.runtime_topology_edges))


    def test_daemon_adds_static_edges_after_legacy_anchor_registration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            wrapper_path = root / "Qt" / "auto_toc_dialog_rewrite.py"
            viewer_path = root / "Qt" / "qt_large_pdf_viewer_new_20251201.py"
            wrapper_path.parent.mkdir(parents=True)
            wrapper_path.write_bytes(self.wrapper)
            viewer_path.write_bytes(self.viewer)
            parts = PECSProRuntime(workspace_root=root).initialize()
            daemon = WorkspaceContinuityDaemon(
                workspace_root=root,
                runtime_session=parts["runtime_session"],
                compact_builder=parts["compact_builder"],
            )
            daemon._populate_runtime_indexes({wrapper_path, viewer_path})
            caller = "PECS_ID:Qt.auto_toc_dialog_rewrite.Dialog.open"
            target = "PECS_ID:Qt.qt_large_pdf_viewer_new_20251201.QtLargePDFViewer_new_20251201.load_pdf"
            self.assertTrue(any(
                edge.get("from") == caller and edge.get("to") == target
                and edge.get("static_evidence") == "ast_possible_wiring"
                and edge.get("runtime_observation") == "unknown"
                for edge in daemon.runtime_topology_edges
            ))
            wrapper_object = daemon._object_id_from_path(wrapper_path)
            anchors = set(parts["runtime_session"].locality_index.object_locality[wrapper_object])
            self.assertEqual(anchors, {
                "PECS_ID:Qt.auto_toc_dialog_rewrite",
                "PECS_ID:Qt.auto_toc_dialog_rewrite.Dialog",
                "PECS_ID:Qt.auto_toc_dialog_rewrite.Dialog.__init__",
                "PECS_ID:Qt.auto_toc_dialog_rewrite.Dialog.open",
            })

    def test_daemon_reachability_rejects_symlink_resolving_outside_scope(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as outside:
            root = Path(folder).resolve()
            external = Path(outside) / "outside.py"
            external.write_text("def not_in_child(): pass\n", encoding="utf-8")
            link = root / "outside.py"
            link.symlink_to(external)
            parts = PECSProRuntime(workspace_root=root).initialize()
            daemon = WorkspaceContinuityDaemon(
                workspace_root=root,
                runtime_session=parts["runtime_session"],
                compact_builder=parts["compact_builder"],
            )
            self.assertEqual(daemon._resolve_runtime_reachable_files([link]), set())

    def test_unknown_graph_edge_type_is_not_promoted_to_method_call(self):
        builder = WorkspaceGraphBuilder(Path(self.root))
        self.assertIsNone(builder._edge_from_dict({
            "from": "PECS_ID:a", "to": "PECS_ID:b", "type": "unknown_relation"
        }))


if __name__ == "__main__":
    unittest.main()

"""Object-level code-locality relevance.

Covers the CODE LOCALITY contract: identifiers are evidence that *locates*
code, while the projected locality must be a folder -> file -> class ->
method/function object.  Authority must attach to that object, never to a
lexical collision.

All fixtures are small executable Python; expected ownership comes from the
explicit definitions and source-proven edges in the fixture, never from the
projection being asserted about.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

from evidence_correlation.models import EvidenceBreakdown, EvidenceCluster
from execution_graph.graph.workspace_graph import Graph, Node, NodeType
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
from pecs_query.evidence_contract import query_requirement_authority, source_snapshot
from pecs_query.pipeline import PECSQueryPipeline
from integrations.pecs_context_validation import ContextValidityChecker
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


HIGHLIGHT_RAIL = (
    "class HighlightRail:\n"
    "    def reposition(self):\n"
    "        return 1\n"
    "\n"
    "    def mouseMoveEvent(self, event):\n"
    "        return 2\n"
)
RAIL_HELPERS = "class RailHelpers:\n    def clamp(self):\n        return 1\n"
NOTES_WINDOW = "class NotesWindow:\n    def edit(self):\n        return 1\n"


class _Workspace:
    """Minimal synthetic workspace with a producer-shaped locality index."""

    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name).resolve()
        self._write_source("app/highlight_rail.py", HIGHLIGHT_RAIL)
        self._write_source("app/rail_helpers.py", RAIL_HELPERS)
        self._write_source("app/notes_window.py", NOTES_WINDOW)
        self._write_json(
            ".pecs/locality_index.json",
            {
                "PECS_ID:app.highlight_rail": {
                    "file": "app/highlight_rail.py", "class": "HighlightRail",
                    "method": "", "runtime_zone": "general_runtime",
                    "symbols": [
                        {"name": "HighlightRail", "kind": "class",
                         "class": "HighlightRail", "method": "", "line": 1, "end_line": 6},
                        {"name": "HighlightRail.reposition", "kind": "method",
                         "class": "HighlightRail", "method": "reposition",
                         "line": 2, "end_line": 3},
                        {"name": "HighlightRail.mouseMoveEvent", "kind": "method",
                         "class": "HighlightRail", "method": "mouseMoveEvent",
                         "line": 5, "end_line": 6},
                    ],
                },
                "PECS_ID:app.highlight_rail.HighlightRail": {
                    "file": "app/highlight_rail.py", "class": "HighlightRail",
                    "method": "", "runtime_zone": "general_runtime",
                },
                "PECS_ID:app.highlight_rail.HighlightRail.reposition": {
                    "file": "app/highlight_rail.py", "class": "HighlightRail",
                    "method": "reposition", "runtime_zone": "general_runtime",
                },
                "PECS_ID:app.highlight_rail.HighlightRail.mouseMoveEvent": {
                    "file": "app/highlight_rail.py", "class": "HighlightRail",
                    "method": "mouseMoveEvent", "runtime_zone": "general_runtime",
                },
                "PECS_ID:app.rail_helpers": {
                    "file": "app/rail_helpers.py", "class": "RailHelpers",
                    "method": "", "runtime_zone": "general_runtime",
                },
                "PECS_ID:app.rail_helpers.RailHelpers.clamp": {
                    "file": "app/rail_helpers.py", "class": "RailHelpers",
                    "method": "clamp", "runtime_zone": "general_runtime",
                },
                "PECS_ID:app.notes_window.NotesWindow.edit": {
                    "file": "app/notes_window.py", "class": "NotesWindow",
                    "method": "edit", "runtime_zone": "general_runtime",
                },
            },
        )
        self._write_json(
            ".pecs/topology_compact.json",
            {
                "entrypoints": ["PECS_ID:app.highlight_rail"],
                "edges": [
                    {"from": "PECS_ID:app.highlight_rail.HighlightRail",
                     "to": "PECS_ID:app.rail_helpers.RailHelpers", "type": "import"},
                    {"from": "PECS_ID:app.rail_helpers.RailHelpers",
                     "to": "PECS_ID:app.notes_window.NotesWindow.edit", "type": "method_call"},
                ],
                "workspace_metadata": {},
            },
        )

    def cleanup(self) -> None:
        self._temp.cleanup()

    def _write_source(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _write_json(self, rel: str, data: Any) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")


def _cluster(query_text: str, workspace: _Workspace) -> Dict[str, Any]:
    from pecs_query.query_parser import QueryParser

    return PECSQueryPipeline(workspace.root).query(
        terms=QueryParser.parse(query_text).terms,
        max_clusters=3, max_nodes=20, max_depth=1, query_text=query_text,
    )


class PipelineObjectLocalityTests(unittest.TestCase):
    """1, 3, 8: identifiers locate a class/method; locality is the object."""

    def setUp(self) -> None:
        self.ws = _Workspace()
        self.addCleanup(self.ws.cleanup)

    def _nodes_for(self, result: Dict[str, Any], file_path: str) -> Dict[str, Any]:
        nodes = (result.get("navigation_graph") or {}).get("nodes", {})
        return {nid: n for nid, n in nodes.items()
                if isinstance(n, dict) and n.get("file_path") == file_path}

    def test_1_identifier_discovers_class_but_is_not_itself_locality(self) -> None:
        result = _cluster("HighlightRail", self.ws)
        authority = result["query_requirement_authority"]
        self.assertEqual(authority["highlightrail"]["kind"], "identity")
        self.assertEqual(authority["highlightrail"]["reason"], "explicit_symbol")
        self.assertEqual(authority["highlightrail"]["alternatives"],
                         ["app/highlight_rail.py"])

        nodes = self._nodes_for(result, "app/highlight_rail.py")
        self.assertTrue(nodes, "the identifier must discover the owning file")
        # Locality is the code object plus its parent file — never the token.
        for node_id, node in nodes.items():
            self.assertTrue(node_id.startswith("PECS_ID:app.highlight_rail"))
            self.assertEqual(node["metadata"]["class_name"], "HighlightRail")
        self.assertNotIn("highlightrail", {nid.lower() for nid in nodes})

    def test_3_multiple_concepts_preserve_supported_object_localities(self) -> None:
        result = _cluster("HighlightRail mouseMoveEvent", self.ws)
        requirements = result["query_requirements"]
        self.assertEqual(requirements["highlightrail"], ["app/highlight_rail.py"])
        self.assertEqual(requirements["mousemoveevent"], ["app/highlight_rail.py"])

        nodes = self._nodes_for(result, "app/highlight_rail.py")
        self.assertEqual(len(nodes), 3)
        class_node = nodes["PECS_ID:app.highlight_rail.HighlightRail"]
        method_node = nodes["PECS_ID:app.highlight_rail.HighlightRail.mouseMoveEvent"]
        reposition_node = nodes["PECS_ID:app.highlight_rail.HighlightRail.reposition"]
        self.assertEqual(class_node["metadata"]["class_name"], "HighlightRail")
        self.assertEqual(class_node["metadata"]["method_name"], "")
        self.assertEqual(class_node["line_range"], {"start": 1, "end": 6})
        self.assertEqual(method_node["metadata"]["class_name"], "HighlightRail")
        self.assertEqual(method_node["metadata"]["method_name"], "mouseMoveEvent")
        self.assertEqual(method_node["line_range"], {"start": 5, "end": 6})
        self.assertEqual(reposition_node["metadata"]["method_name"], "reposition")
        self.assertEqual(reposition_node["line_range"], {"start": 2, "end": 3})

    def test_8_parent_file_context_survives_method_locality(self) -> None:
        result = _cluster("HighlightRail.reposition", self.ws)
        nodes = self._nodes_for(result, "app/highlight_rail.py")
        node = next(node for node in nodes.values()
                    if node["metadata"].get("method_name") == "reposition")
        self.assertEqual(node["metadata"]["method_name"], "reposition")
        self.assertEqual(node["file_path"], "app/highlight_rail.py")
        self.assertEqual(node["metadata"]["module_path"], "app.highlight_rail")


class ProjectionObjectLocalityTests(unittest.TestCase):
    """2, 7, 8: the consumer envelope carries file -> class -> method."""

    FILE = "app/highlight_rail.py"

    def _projection(self, monkeypatch_result: Dict[str, Any]) -> Dict[str, Any]:
        identity = {"model_name": "test", "model_source": "test", "provider": "test",
                    "profile_class": "medium", "local_vs_frontier": "local",
                    "reasoning_capability_class": "medium"}
        with patch("pecs_query.pipeline.PECSQueryPipeline") as pipeline:
            pipeline.return_value.query.return_value = monkeypatch_result
            return PECSLiteRuntimeAdapter._build_projection_from_pipeline(
                "/tmp/ws", "HighlightRail reposition", identity, "test",
                {"projection_profile": {"profile": "medium_local"}}, True,
            )

    def _result(self) -> Dict[str, Any]:
        return {
            "query_terms": ["highlightrail", "reposition"],
            "query_requirements": {"highlightrail": [self.FILE], "reposition": [self.FILE]},
            "query_requirement_authority": {
                "reposition": {"kind": "identity", "alternatives": [self.FILE],
                               "reason": "indexed_identifier"}},
            "artifact_provenance": {},
            "forensic_trace": {},
            "navigation_graph": {
                "nodes": {
                    "PECS_ID:app.highlight_rail.HighlightRail.reposition": {
                        "file_path": self.FILE, "node_type": "method",
                        "line_range": {"start": 2, "end": 3},
                        "metadata": {
                            "correlation_score": 0.5, "confidence": 0.9,
                            "class_name": "HighlightRail", "method_name": "reposition",
                            "source_sha256": "deadbeef", "resolved_symbol": None,
                            "related_objects": ["HighlightRail", "HighlightRail.mouseMoveEvent"],
                        },
                    }
                },
                "edges": {},
                "metadata": {},
            },
        }

    def test_2_projection_preserves_file_class_method(self) -> None:
        projection = self._projection(self._result())
        self.assertEqual(len(projection["runtime_targets"]), 1)
        target = projection["runtime_targets"][0]
        self.assertEqual(target["file"], self.FILE)
        self.assertEqual(target["probable_file"], self.FILE)
        self.assertEqual(target["probable_class"], "HighlightRail")
        self.assertEqual(target["probable_method"], "reposition")
        self.assertEqual(target["line_range"], {"start": 2, "end": 3})

    def test_7_existing_related_objects_are_surfaced(self) -> None:
        projection = self._projection(self._result())
        related = projection["runtime_targets"][0]["related_objects"]
        self.assertIn("HighlightRail.mouseMoveEvent", related)
        self.assertIn("HighlightRail", related)

    def test_8_parent_file_attached_to_object_locality(self) -> None:
        projection = self._projection(self._result())
        target = projection["runtime_targets"][0]
        self.assertTrue(target["probable_file"].endswith("highlight_rail.py"))
        self.assertEqual(target["probable_class"], "HighlightRail")
        self.assertTrue(projection["pecs_lite_status"]["symbol_resolution_used"])

    def test_source_backed_non_authoritative_node_is_advisory_only(self) -> None:
        result = self._result()
        node_id, node = next(iter(result["navigation_graph"]["nodes"].items()))
        result["query_requirements"] = {"unmatched_requirement": ["app/other.py"]}
        node["metadata"]["candidate_bound_evidence"] = {
            "source_provenance": {
                "source_objects": {
                    node_id: {
                        "state": "available",
                        "source_range": {"start": 2, "end": 3},
                        "current_source_sha256": "deadbeef",
                        "source_currentness": "matches_indexed_source",
                    },
                },
            },
        }

        projection = self._projection(result)

        self.assertEqual(projection["runtime_targets"], [])
        self.assertEqual(projection["locality_assessment"]["state"], "insufficient_locality")
        self.assertEqual(projection["locality_assessment"]["best_relevance_score"], 0.0)
        self.assertEqual(len(projection["advisory_localities"]), 1)
        advisory = projection["advisory_localities"][0]
        self.assertEqual(advisory["file"], self.FILE)
        self.assertEqual(advisory["probable_class"], "HighlightRail")
        self.assertEqual(advisory["probable_method"], "reposition")
        self.assertEqual(advisory["line_range"], {"start": 2, "end": 3})
        self.assertEqual(advisory["source_pointer"]["source_sha256"], "deadbeef")
        self.assertEqual(advisory["authority_type"], "advisory")
        self.assertFalse(advisory["recommendation"])

    def test_advisory_locality_requires_current_source_range(self) -> None:
        result = self._result()
        node_id, node = next(iter(result["navigation_graph"]["nodes"].items()))
        result["query_requirements"] = {"unmatched_requirement": ["app/other.py"]}
        node["metadata"]["candidate_bound_evidence"] = {
            "source_provenance": {
                "source_objects": {
                    node_id: {
                        "state": "available",
                        "source_range": {"start": 9, "end": 10},
                        "current_source_sha256": "deadbeef",
                    },
                },
            },
        }

        projection = self._projection(result)

        self.assertEqual(projection["advisory_localities"], [])
        self.assertEqual(projection["locality_assessment"]["state"], "insufficient_locality")


class FunctionalLocalityRelevanceTests(unittest.TestCase):
    """4, 5, 6, 12: authority follows functional locality, not name collision."""

    @staticmethod
    def _locality() -> Dict[str, Any]:
        return {
            "PECS_ID:app.alpha_tool": {
                "file": "app/alpha_tool.py", "class": "AlphaTool", "method": "",
                "symbols": [{"name": "AlphaTool", "kind": "class"},
                            {"name": "AlphaTool.__init__", "kind": "method"}]},
            "PECS_ID:app.beta_tool": {
                "file": "app/beta_tool.py", "class": "BetaTool", "method": "",
                "symbols": [{"name": "BetaTool", "kind": "class"},
                            {"name": "BetaTool.__init__", "kind": "method"}]},
            "PECS_ID:app.cloud_store": {
                "file": "app/cloud_store.py", "class": "CloudStore", "method": "",
                "symbols": [{"name": "CloudStore", "kind": "class"}]},
            "PECS_ID:app.rail": {
                "file": "app/rail.py", "class": "Rail", "method": "",
                "symbols": [{"name": "Rail", "kind": "class"}]},
            "PECS_ID:app.helpers": {
                "file": "app/helpers.py", "class": "", "method": "",
                "symbols": []},
        }

    def test_4_shared_member_name_is_not_an_ownership_conflict(self) -> None:
        # Two unrelated files both define ``__init__``; the query word "tool"
        # overlaps both file/class names.  A ubiquitous member name must not
        # manufacture an authoritative locality.
        authority = query_requirement_authority("tool", self._locality())
        self.assertEqual(authority["tool"]["kind"], "supporting")
        self.assertEqual(authority["tool"]["reason"], "lexical_word_overlap")

    def test_4b_contested_class_name_does_not_authorize_bare_vocabulary(self) -> None:
        locality = self._locality()
        locality["PECS_ID:app.other_alpha_tool"] = {
            "file": "app/other_alpha_tool.py", "class": "AlphaTool", "method": "",
            "symbols": [{"name": "AlphaTool", "kind": "class"}]}
        authority = query_requirement_authority("tool", locality)
        self.assertEqual(authority["tool"]["kind"], "supporting")
        self.assertEqual(authority["tool"]["alternatives"],
                         ["app/alpha_tool.py", "app/beta_tool.py", "app/other_alpha_tool.py"])

    def test_5_structural_relation_strengthens_a_locality(self) -> None:
        locality = self._locality()
        locality["PECS_ID:app.highlight_rail"] = {
            "file": "app/highlight_rail.py", "class": "HighlightRail", "method": "",
            "symbols": [{"name": "HighlightRail", "kind": "class"}]}
        # Without structural evidence "cloud" is only discovery evidence.
        self.assertEqual(
            query_requirement_authority("HighlightRail cloud", locality)["cloud"]["kind"],
            "supporting")
        # Source-proven adjacency remains separate candidate support.
        adjacency = {frozenset(("app/cloud_store.py", "app/highlight_rail.py"))}
        authority = query_requirement_authority("HighlightRail cloud", locality,
                                                structural_adjacency=adjacency)
        self.assertEqual(authority["highlightrail"]["kind"], "identity")
        self.assertEqual(authority["cloud"]["kind"], "supporting")
        self.assertEqual(authority["cloud"]["coverage_type"], "discovery")
        self.assertTrue(authority["cloud"]["structural_support"])

    def test_12_import_only_locality_is_usable(self) -> None:
        locality = self._locality()
        locality["PECS_ID:app.highlight_rail"] = {
            "file": "app/highlight_rail.py", "class": "HighlightRail", "method": "",
            "symbols": [{"name": "HighlightRail", "kind": "class"}]}
        # "helpers" is only reachable through an import edge from the identity
        # requirement's file.
        adjacency = {frozenset(("app/highlight_rail.py", "app/helpers.py"))}
        authority = query_requirement_authority("HighlightRail helpers", locality,
                                                structural_adjacency=adjacency)
        self.assertEqual(authority["highlightrail"]["kind"], "identity")
        self.assertEqual(authority["helpers"]["kind"], "supporting")
        self.assertTrue(authority["helpers"]["structural_support"])

    def test_6_unrelated_identifiers_do_not_manufacture_coherent_locality(self) -> None:
        locality = self._locality()
        authority = query_requirement_authority("tool cloud", locality)
        self.assertFalse([info for info in authority.values()
                          if info["kind"] == "identity"])
        # Names still resolved (evidence), but they are not locality authority.
        self.assertIn("tool", authority)
        self.assertEqual(set(authority["tool"]["alternatives"]),
                         {"app/alpha_tool.py", "app/beta_tool.py"})


class CoverageContractTests(unittest.TestCase):
    """9, 10: owner ambiguity survives; supporting concepts add no obligation."""

    def _coverage(self, query: str, locality: Dict[str, Any], files: list):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        pecs = root / ".pecs"
        pecs.mkdir(parents=True)
        (pecs / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(json.dumps({"edges": []}), encoding="utf-8")
        for file in files:
            path = root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("class Stub:\n    pass\n", encoding="utf-8")
        checker = ContextValidityChecker(root, query=query)
        return checker._check_coverage({"runtime_targets": [{"file": f} for f in files]})

    def test_9_competing_class_owners_stay_diagnostic(self) -> None:
        locality = {
            "PECS_ID:notes": {"file": "notes.py", "class": "NotesWindow", "method": "",
                              "symbols": [{"name": "NotesWindow", "kind": "class"}]},
            "PECS_ID:old_notes": {"file": "old_notes.py", "class": "NotesWindow", "method": "",
                                  "symbols": [{"name": "NotesWindow", "kind": "class"}]},
        }
        result = self._coverage("NotesWindow", locality, ["notes.py"])
        self.assertIn("noteswindow", result.evidence["ambiguous_requirements"])
        self.assertNotEqual(result.outcome.value, "pass")

    def test_10_supporting_concepts_create_no_coverage_obligation(self) -> None:
        locality = {
            "PECS_ID:app.alpha_tool": {"file": "app/alpha_tool.py", "class": "AlphaTool",
                                       "method": "", "symbols": [{"name": "AlphaTool",
                                                                  "kind": "class"}]},
            "PECS_ID:app.beta_tool": {"file": "app/beta_tool.py", "class": "BetaTool",
                                      "method": "", "symbols": [{"name": "BetaTool",
                                                                 "kind": "class"}]},
        }
        result = self._coverage("tool", locality, ["app/alpha_tool.py"])
        self.assertEqual(result.evidence["authoritative_requirements"], {})
        self.assertIn("tool", result.evidence["supporting_concepts"])
        self.assertEqual(result.evidence["missing_requirements"], [])
        self.assertNotEqual(result.outcome.value, "pass")


class VocabularyTests(unittest.TestCase):
    """11: no domain vocabulary is encoded in production logic."""

    FORBIDDEN = ("kubernetes", "autoscaler", "gpu", "workload", "chlorophyll",
                 "photosynthesis", "electron")

    def test_11_domain_vocabulary_is_absent_from_production_logic(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        packages = ["pecs_query", "evidence_correlation", "navigation_builder",
                    "execution_graph", "integrations", "continuity", "topology",
                    "validation", "exports", "runtime"]
        offenders = []
        for package in packages:
            for path in sorted((repo / package).rglob("*.py")):
                text = path.read_text(encoding="utf-8", errors="ignore").lower()
                for term in self.FORBIDDEN:
                    if term in text:
                        offenders.append(f"{path.relative_to(repo)}:{term}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Object-neighbourhood relevance (P4/P5/P6 repair)
# ---------------------------------------------------------------------------


class _NeighbourhoodFixture:
    """Graph where a container stub carries a child's class/method metadata."""

    def __init__(self, root: Path) -> None:
        source = root / "app" / "mod.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "class Alpha:\n    def alpha_method(self):\n        return 1\n\n"
            "class Beta:\n    def beta_method(self):\n        return 2\n",
            encoding="utf-8")
        self.root = root
        self.graph = Graph(workspace_root=str(root))
        # Container: id declares neither name; class/method belong to a child.
        nodes = [
            ("PECS_ID:app.mod", NodeType.MODULE, "mod", "Alpha", "alpha_method"),
            ("PECS_ID:app.mod.Alpha", NodeType.CLASS, "Alpha", "Alpha", ""),
            ("PECS_ID:app.mod.Alpha.alpha_method", NodeType.METHOD, "alpha_method", "Alpha", "alpha_method"),
            ("PECS_ID:app.mod.Beta", NodeType.CLASS, "Beta", "Beta", ""),
            ("PECS_ID:app.mod.Beta.beta_method", NodeType.METHOD, "beta_method", "Beta", "beta_method"),
        ]
        for node_id, node_type, canonical, class_name, method_name in nodes:
            self.graph.register_node(Node(
                node_id=node_id, node_type=node_type, canonical_name=canonical,
                source_file="app/mod.py", class_name=class_name, method_name=method_name,
                module_path="app.mod"))
        self.graph.update_graph_hash()

    def cluster(self, scores: Dict[str, float]) -> EvidenceCluster:
        return EvidenceCluster(
            cluster_id="ec-app", primary_namespace="app", root_package="app",
            graph_nodes=sorted(scores), evidence_breakdown=EvidenceBreakdown(),
            node_correlation_scores=dict(scores), cumulative_correlation_score=1.0)


class ObjectNeighbourhoodTests(unittest.TestCase):
    """A/B/E/F: which object represents a file, and with what own metadata."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fixture = _NeighbourhoodFixture(Path(self.temp.name).resolve())

    def _build(self, scores, terms=("beta",)):
        return NavigationGraphBuilder(self.fixture.root, self.fixture.graph,
                                      max_nodes=10, max_depth=0).build(
            [self.fixture.cluster(scores)], query_terms=list(terms))

    def test_A_supported_method_survives_projection(self) -> None:
        nav = self._build({"PECS_ID:app.mod": 0.08, "PECS_ID:app.mod.Beta": 0.05,
                           "PECS_ID:app.mod.Beta.beta_method": 0.04})
        # The container stub must not represent the file, so its fabricated
        # child class/method can never be projected as the locality.
        self.assertNotIn("PECS_ID:app.mod", nav.nodes)
        self.assertTrue(
            any(n.metadata.get("class_name") == "Beta" for n in nav.nodes.values()),
            "the supported declared object must be projected in the container's place")

    def test_B_unrelated_method_does_not_win_from_lexical_score(self) -> None:
        # The container's union evidence scores highest of all; it must still
        # not win the file slot and expose Alpha.alpha_method as locality.
        nav = self._build({"PECS_ID:app.mod": 0.9, "PECS_ID:app.mod.Alpha": 0.1,
                           "PECS_ID:app.mod.Alpha.alpha_method": 0.7,
                           "PECS_ID:app.mod.Beta": 0.05})
        self.assertNotIn("PECS_ID:app.mod", nav.nodes)
        # Whatever is projected must be that node's own declared object.
        for node_id, node in nav.nodes.items():
            if node.metadata.get("method_name"):
                self.assertTrue(node_id.endswith("." + node.metadata["method_name"]),
                                f"{node_id} projects a method it does not declare")

    def test_E_container_with_many_children_is_not_an_object_locality(self) -> None:
        # Only the container itself carries query evidence: it stays the file
        # locality, and exposes no fabricated class/method pair.
        nav = self._build({"PECS_ID:app.mod": 0.5}, terms=("mod",))
        container = nav.nodes["PECS_ID:app.mod"]
        self.assertEqual((container.metadata["class_name"], container.metadata["method_name"]),
                         ("", ""))

    def test_F_method_specificity_only_when_supported(self) -> None:
        # Nothing is supported: the file itself stays the locality, not a random object.
        nav = self._build({"PECS_ID:app.mod": 0.02, "PECS_ID:app.mod.Beta": 0.0,
                           "PECS_ID:app.mod.Beta.beta_method": 0.0}, terms=("mod",))
        self.assertIn("PECS_ID:app.mod", nav.nodes)
        self.assertNotIn("PECS_ID:app.mod.Beta.beta_method", nav.nodes)


class ConvergenceDisambiguationTests(unittest.TestCase):
    """C/D/G/H: convergence is pre-projection evidence with explicit provenance."""

    def _locality(self):
        return {
            "PECS_ID:app.overlay": {"file": "app/overlay.py", "class": "RailOverlay",
                                    "method": "", "symbols": [{"name": "RailOverlay", "kind": "class"}]},
            "PECS_ID:app.overlay.RailOverlay": {"file": "app/overlay.py", "class": "RailOverlay",
                                                "method": "", "symbols": [{"name": "RailOverlay", "kind": "class"}]},
            "PECS_ID:app.overlay.RailOverlay": {"file": "app/overlay.py", "class": "RailOverlay",
                                                "method": "", "symbols": [{"name": "RailOverlay", "kind": "class"}]},
            "PECS_ID:app.overlay.PointerBadge": {"file": "app/overlay.py", "class": "PointerBadge",
                                                 "method": "", "symbols": [{"name": "PointerBadge", "kind": "class"}]},
            "PECS_ID:app.other_rail": {"file": "app/other_rail.py", "class": "OtherRail",
                                       "method": "", "symbols": [{"name": "OtherRail", "kind": "class"}]},
            "PECS_ID:app.other_overlay": {"file": "app/other_overlay.py", "class": "RailOverlay",
                                          "method": "", "symbols": [{"name": "RailOverlay", "kind": "class"}]},
            "PECS_ID:app.other_pointer": {"file": "app/other_pointer.py", "class": "PointerBadge",
                                          "method": "", "symbols": [{"name": "PointerBadge", "kind": "class"}]},
            "PECS_ID:app.scattered": {"file": "app/scattered.py", "class": "Widget",
                                      "method": "", "symbols": [{"name": "Widget", "kind": "class"}]},
        }

    def _checker(self, query, locality):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        pecs = root / ".pecs"
        pecs.mkdir(parents=True)
        (pecs / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(json.dumps({"edges": []}), encoding="utf-8")
        return ContextValidityChecker(root, query=query)

    def test_C_convergence_resolves_a_broad_owner_with_provenance(self) -> None:
        checker = self._checker("RailOverlay PointerBadge", self._locality())
        authority = {n: i for n, i in checker.requirement_authority.items()
                 if i["kind"] == "identity"}
        self.assertIn("railoverlay", authority)
        self.assertGreater(len(authority["railoverlay"]["alternatives"]), 1)
        owner = checker._convergent_owner("railoverlay", authority["railoverlay"], authority)
        self.assertEqual(owner, "app/overlay.py")

    def test_D_scattered_identifiers_do_not_manufacture_convergence(self) -> None:
        checker = self._checker("RailOverlay Widget", self._locality())
        authority = {n: i for n, i in checker.requirement_authority.items()
                 if i["kind"] == "identity"}
        self.assertIsNone(checker._convergent_owner("railoverlay", authority["railoverlay"], authority))

    def test_G_coverage_records_provenance_for_a_convergent_owner(self) -> None:
        checker = self._checker("RailOverlay PointerBadge", self._locality())
        result = checker._check_coverage({"runtime_targets": [{"file": "app/overlay.py"}]})
        evidence = result.evidence["owner_disambiguation"]
        self.assertEqual(evidence["railoverlay"]["owner"], "app/overlay.py")
        self.assertEqual(evidence["railoverlay"]["basis"], "class_scope_convergence")
        self.assertNotIn("railoverlay", result.evidence["ambiguous_requirements"])

    def test_H_projection_cannot_self_authorize(self) -> None:
        checker = self._checker("RailOverlay PointerBadge", self._locality())
        empty = checker._check_coverage({"runtime_targets": []})
        populated = checker._check_coverage({"runtime_targets": [{"file": "app/scattered.py"}]})
        self.assertEqual(empty.evidence["owner_disambiguation"],
                         populated.evidence["owner_disambiguation"])
        self.assertNotIn("app/scattered.py",
                         {v["owner"] for v in populated.evidence["owner_disambiguation"].values()})


class RelatedObjectsTests(unittest.TestCase):
    """I: related_objects prefers the responsibility scope over a file dump."""

    def test_I_related_objects_are_the_owning_class_scope(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fixture = _NeighbourhoodFixture(Path(temp.name).resolve())
        nav = NavigationGraphBuilder(fixture.root, fixture.graph, max_nodes=10, max_depth=0).build(
            [fixture.cluster({"PECS_ID:app.mod.Beta": 0.5})], query_terms=["beta"])
        related = nav.nodes["PECS_ID:app.mod.Beta"].metadata["related_objects"]
        self.assertIn("Beta.beta_method", related)
        self.assertNotIn("Alpha.alpha_method", related)


class LiveAcceptanceTests(unittest.TestCase):
    """J/K/L: the immutable grounding fixture against the Auto-TOC workspace.

    Skipped when that workspace is absent, so the suite stays portable.
    """

    WORKSPACE = Path("/Users/example/Projects/Auto-TOC")
    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "query_grounding_contract_v1.json"
    BEHAVIOR_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "autotoc_projection_baseline_v1.json"

    @classmethod
    def setUpClass(cls):
        if not (cls.WORKSPACE / ".pecs" / "locality_index.json").exists():
            raise unittest.SkipTest("Auto-TOC workspace not available")
        # Live acceptance must not append diagnostic records to that workspace.
        cls._forensic_patch = patch(
            "integrations.pecs_lite_runtime_adapter.append_consultation_record",
            return_value={"persisted": False, "record_bytes": 0, "request_id": "test"},
        )
        cls._forensic_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._forensic_patch.stop()

    def _consult(self, case_id):
        cases = json.loads(self.FIXTURE.read_text(encoding="utf-8"))["cases"]
        case = next(c for c in cases if c["id"] == case_id)
        # STRICT_NO_WRITE: live acceptance must not persist telemetry or a
        # forensic record into the reference workspace.
        return case, PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.WORKSPACE), query=case["query"],
            model_name="test", model_source="test", provider="test",
            profile_class="medium", local_vs_frontier="local",
            reasoning_capability_class="medium", query_source="test",
            no_write=True)

    def test_G_d1_d3_remain_discoverable_without_explicit_identity(self) -> None:
        from pecs_query.query_parser import QueryParser

        fixture = json.loads(self.BEHAVIOR_FIXTURE.read_text(encoding="utf-8"))
        cases = [case for case in fixture["queries"] if case["id"] in {"D1", "D2", "D3"}]
        self.assertEqual({case["id"] for case in cases}, {"D1", "D2", "D3"})
        for case in cases:
            with self.subTest(case=case["id"]):
                result = PECSQueryPipeline(self.WORKSPACE).query(
                    QueryParser.parse(case["text"]).terms,
                    query_text=case["text"],
                )
                self.assertTrue(result["forensic_trace"]["initial_ranking"])
                self.assertTrue(result["forensic_trace"]["candidate_universe"]["items"])
                self.assertTrue(result["query_requirements"])
                self.assertFalse(any(
                    item["kind"] == "identity"
                    for item in result["query_requirement_authority"].values()
                ))

    def test_H_d4_lexical_overlap_does_not_create_identity(self) -> None:
        from pecs_query.query_parser import QueryParser

        fixture = json.loads(self.BEHAVIOR_FIXTURE.read_text(encoding="utf-8"))
        case = next(item for item in fixture["queries"] if item["id"] == "D4")
        result = PECSQueryPipeline(self.WORKSPACE).query(
            QueryParser.parse(case["text"]).terms,
            query_text=case["text"],
        )
        authority = result["query_requirement_authority"]
        for name in ("cloud", "cluster", "regions"):
            with self.subTest(requirement=name):
                self.assertEqual(authority[name]["kind"], "supporting")
                self.assertEqual(authority[name]["coverage_type"], "discovery")

    def test_J_D1_current_locality_is_delivered(self) -> None:
        _, projection = self._consult("positive-distinctive-symbol")
        # A current source candidate is distinct from a runtime-reachable target.
        self.assertEqual(projection.get("validation_state"), "read_only")
        candidates = projection.get("source_candidates", [])
        source_index = projection.get("source_index", {})
        self.assertEqual(source_index.get("state"), "matched")
        self.assertEqual(source_index.get("omitted_candidate_count"), 0)
        self.assertEqual(source_index.get("matched_symbol_count"), len(candidates))
        candidate = next(
            (
                item for item in candidates
                if item.get("file") == "Qt/highlight_navigation_overlay.py"
            ),
            None,
        )
        self.assertIsNotNone(candidate)
        identities = {
            (
                item.get("file"),
                item.get("line_range", {}).get("start"),
                item.get("line_range", {}).get("end"),
                item.get("source_sha256"),
            )
            for item in candidates
        }
        self.assertEqual(len(identities), len(candidates))
        candidate = candidate or {}
        self.assertEqual(candidate["file"], "Qt/highlight_navigation_overlay.py")
        self.assertEqual(candidate["probable_class"], "HighlightNavigationRail")
        self.assertEqual(candidate["probable_method"], "")
        self.assertEqual(candidate["candidate_kind"], "current_source")
        self.assertFalse(candidate["advisory"])
        self.assertEqual(candidate["integrity"], "pass")
        self.assertEqual(candidate["runtime_status"], "not_established")
        # The consultation includes both source-index matches and structurally
        # correlated candidates. Successful read-only integrity validation is
        # response status only; it does not establish runtime execution or
        # candidate acceptance.
        self.assertEqual(projection.get("status"), "success")
        self.assertEqual(
            projection.get("locality_assessment", {}).get("acceptance_state"),
            "not_established",
        )
        self.assertFalse(
            projection.get("pecs_context_validation", {}).get("runtime_confirmed")
        )

        current = source_snapshot(self.WORKSPACE, candidate["file"])
        source_symbol = next(
            item for item in current["symbols"]
            if item["name"] == "HighlightNavigationRail"
            and item["kind"] == "class"
        )
        self.assertEqual(
            candidate["line_range"],
            {"start": source_symbol["line"], "end": source_symbol["end_line"]},
        )
        self.assertEqual(candidate["source_sha256"], current["source_sha256"])
        self.assertFalse(any(
            target.get("node_id") == candidate["node_id"]
            for target in projection.get("runtime_targets", [])
        ))

    def test_K_D4_is_advisory_not_authoritative(self) -> None:
        _, projection = self._consult("negative-generic-collision")
        validation = projection["pecs_context_validation"]
        self.assertEqual(validation.get("validation_state"), "read_only")
        # No behavioural authority is asserted for D4.
        self.assertFalse(bool(validation.get("accepted")))

    def test_L_D5_is_advisory_not_authoritative(self) -> None:
        _, projection = self._consult("negative-unrelated-control")
        validation = projection["pecs_context_validation"]
        self.assertEqual(validation.get("validation_state"), "read_only")
        self.assertFalse(bool(validation.get("accepted")))
        coverage = next(c for c in validation["runs"][0]["checks"]
                        if c["code"] == "locality_sufficient")
        self.assertEqual(coverage["evidence"]["authoritative_requirements"], {})

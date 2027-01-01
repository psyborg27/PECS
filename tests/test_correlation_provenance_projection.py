from __future__ import annotations

import unittest
from unittest.mock import patch

from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


class TestCorrelationProvenanceProjection(unittest.TestCase):
    def test_modular_correlation_beats_legacy_generic_confidence(self) -> None:
        navigation_graph = {
            "nodes": {
                "PECS_ID:Qt.notes.interaction_controller": {
                    "file_path": "Qt/notes/interaction_controller.py",
                    "metadata": {
                        "confidence": 1.0,
                        "correlation_score": 0.82,
                    },
                },
                "PECS_ID:Qt.notes_module_v2": {
                    "file_path": "Qt/notes_module_v2.py",
                    "metadata": {
                        "confidence": 1.0,
                        "correlation_score": 0.41,
                        "evidence_type": "active_object",
                    },
                },
            },
        }
        pipeline_result = {
            "query_terms": ["text", "block", "selection"],
            "correlation_cluster_count": 1,
            "selected_cluster_count": 1,
            "navigation_graph": navigation_graph,
        }
        identity = {
            "model_name": "",
            "model_source": "",
            "provider": "",
            "profile_class": "small",
            "local_vs_frontier": "local",
            "reasoning_capability_class": "small",
            "unknown_model_identity": True,
            "missing_fields": [],
        }
        capability_bundle = {
            "projection_profile": {"profile": "small_local"},
            "model_detection": {},
        }

        class FakePipeline:
            def __init__(self, workspace_path):
                self.workspace_path = workspace_path

            def query(self, **kwargs):
                return pipeline_result

        with patch(
            "pecs_query.pipeline.PECSQueryPipeline",
            return_value=FakePipeline(None),
        ):
            projection = PECSLiteRuntimeAdapter._build_projection_from_pipeline(
                workspace_root=".",
                query="Text Block selection",
                identity=identity,
                query_source="test",
                capability_bundle=capability_bundle,
                include_diagnostics=True,
            )

        self.assertIsNotNone(projection)
        self.assertEqual(
            projection["runtime_targets"][0]["file"],
            "Qt/notes/interaction_controller.py",
        )
        self.assertEqual(projection["runtime_targets"][0]["confidence"], 0.82)


if __name__ == "__main__":
    unittest.main()
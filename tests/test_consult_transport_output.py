import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import workspace_bridge_cli
from integrations.consumer_output_v3 import MAX_LOCALITY_CARD_V3_BYTES
from integrations.pecs_service_facade import PECSServiceFacade


class ConsultTransportOutputTests(unittest.TestCase):
    def _args(self, root, **extra):
        values = dict(workspace_root=root, query="keep this query exactly", source="test",
                      profile="medium", model_name="", model_source="", context_window=4096,
                      model_size="medium", provider="", local_vs_frontier="unknown",
                      reasoning_capability_class="unknown", output="", no_write=True,
                      full_response=False)
        values.update(extra)
        return SimpleNamespace(**values)

    def test_cli_default_is_compact_and_query_is_forwarded_unchanged(self):
        prompt = "keep this query exactly"
        raw = {"status": "partial", "canonical_query": {"issue": prompt}, "manifest": "secret" * 1000}
        card = {"status": "partial", "candidates": [], "candidate_coverage": {}, "grounding": {}, "locality_assessment": {}, "history_evidence": {}}
        with tempfile.TemporaryDirectory() as root, \
             patch("integrations.consumer_integration_core.run_external_consultations", return_value=raw) as run, \
             patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            stdout = StringIO()
            with redirect_stdout(stdout):
                workspace_bridge_cli._cmd_consult(self._args(root))
        self.assertEqual(run.call_args.kwargs["query"], prompt)
        text = stdout.getvalue()
        body = json.loads(text)
        self.assertEqual(body["response_view"], "consumer_summary.v1")
        self.assertNotIn(prompt, text)
        self.assertNotIn("manifest", text)
        self.assertLess(len(text.encode()), 1024)

    def test_cli_full_response_is_explicit_compatibility_view(self):
        raw = {"status": "partial", "canonical_query": {"issue": "query"}, "large": "kept"}
        with tempfile.TemporaryDirectory() as root, \
             patch("integrations.consumer_integration_core.run_external_consultations", return_value=raw):
            stdout = StringIO()
            with redirect_stdout(stdout):
                workspace_bridge_cli._cmd_consult(self._args(root, full_response=True))
        self.assertEqual(json.loads(stdout.getvalue()), raw)

    def test_cli_v3_response_view_emits_bounded_readable_card(self):
        prompt = "keep this query exactly"
        raw = {
            "status": "partial",
            "projection_id": "projection-cli-v3",
            "canonical_query": {"issue": prompt},
            "manifest": "secret" * 1000,
        }
        card = {
            "response_view": "locality_card.v3",
            "projection_id": "projection-cli-v3",
            "status": "success",
            "locality_assessment": {
                "state": "candidate", "acceptance_state": "not_established",
            },
            "workspace_evidence_scope": {},
            "producer_currentness": {"state": "current"},
            "grounding": {"state": "sufficient", "weak_match_count": 0},
            "human_readable_projection": (
                "PECS LOCALITY CARD v3\nQuery: keep this query exactly\n"
            ),
            "candidates": [],
            "candidate_routes": {},
            "advisory_matches": {"count": 0, "reasons": []},
            "behavioral_evidence": {},
            "candidate_coverage": {"total": 0, "returned": 0, "omitted": 0},
            "history_evidence": {
                "source_state": "unknown",
                "candidate_linkage": "not_established",
                "episodes": [],
                "cues": [],
            },
        }
        with tempfile.TemporaryDirectory() as root, \
             patch("integrations.consumer_integration_core.run_external_consultations", return_value=raw) as run, \
             patch.object(PECSServiceFacade, "compact_locality_card_v3", return_value=card):
            stdout = StringIO()
            with redirect_stdout(stdout):
                workspace_bridge_cli._cmd_consult(
                    self._args(root, response_view="locality_card.v3")
                )
        self.assertEqual(run.call_args.kwargs["query"], prompt)
        text = stdout.getvalue()
        self.assertIn("PECS LOCALITY v3", text)
        self.assertIn("Query: keep this query exactly", text)
        self.assertIn("Projection ID: projection-cli-v3", text)
        self.assertNotIn("manifest", text)
        self.assertLessEqual(len(text.encode("utf-8")), MAX_LOCALITY_CARD_V3_BYTES)

    def test_cli_rejects_response_view_with_output(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(SystemExit) as raised:
                workspace_bridge_cli._cmd_consult(
                    self._args(
                        root,
                        response_view="locality_card.v3",
                        output=f"{root}/out.json",
                    )
                )
        self.assertEqual(raised.exception.code, 2)

    def test_cli_rejects_full_response_with_response_view(self):
        with tempfile.TemporaryDirectory() as root:
            argv = [
                "pecs", "consult", root, "--query", "query",
                "--full-response", "--response-view", "locality_card.v3",
            ]
            with patch.object(sys, "argv", argv), patch.object(sys, "stderr", StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    workspace_bridge_cli.main()
        self.assertEqual(raised.exception.code, 2)

    def test_cli_rejects_invalid_response_view_choice(self):
        with tempfile.TemporaryDirectory() as root:
            argv = [
                "pecs", "consult", root, "--query", "query",
                "--response-view", "bogus",
            ]
            with patch.object(sys, "argv", argv), patch.object(sys, "stderr", StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    workspace_bridge_cli.main()
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

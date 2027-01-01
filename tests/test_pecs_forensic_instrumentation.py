import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_forensic_logger import append_consultation_record
from pecs_pro.persistence_guard import strict_no_write


class PecsForensicInstrumentationTests(unittest.TestCase):
    def _projection(self):
        return {
            "schema": "test.projection.v1",
            "runtime_targets": [
                {
                    "file": "main_app.py",
                    "node_id": "PECS_ID:main_app",
                    "confidence": 0.8,
                }
            ],
            "secondary_neighbors": [],
            "pecs_lite_status": {"authority_confidence": 0.8},
            "_forensic_trace": {
                "candidate_universe": {
                    "count": 1,
                    "items": ["PECS_ID:main_app"],
                    "truncated": False,
                },
                "evidence_by_candidate": {
                    "PECS_ID:main_app": {"module_file_name": ["main_app.py"]}
                },
                "initial_ranking": [{"cluster_id": "cluster:main", "cumulative_correlation_score": 0.8}],
                "query_task_reranking": {"performed": False, "signals": []},
            },
        }

    def test_consultation_writes_one_reconstructable_correlated_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            request_id = "request-forensic-1"
            with patch.object(
                PECSLiteRuntimeAdapter,
                "_build_projection_inner",
                return_value=self._projection(),
            ):
                response = PECSLiteRuntimeAdapter.build_projection_safe(
                    str(workspace),
                    query="inspect main_app",
                    query_source="copilot",
                    request_id=request_id,
                )

            self.assertNotIn("_forensic_trace", response)
            log_path = workspace / ".pecs" / "logs" / "forensic_query_consultations.jsonl"
            records = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["request_id"], request_id)
            self.assertEqual(record["consumer"], "copilot")
            self.assertEqual(record["query_terms"], ["inspect", "main_app"])
            self.assertIn("candidate_discovery", record)
            self.assertIn("evidence_correlation", record)
            self.assertIn("final_ranking", record)
            self.assertIn("validation", record)
            self.assertIn("recovery", record)
            self.assertIn("final_projection", record)
            self.assertEqual(record["eventual_outcome"]["status"], "unknown")

    def test_strict_no_write_skips_serializing_large_forensic_payload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            record = {"request_id": "request-no-write", "large_trace": {"items": ["x"] * 10000}}
            with strict_no_write(), patch("integrations.pecs_forensic_logger.json.dumps", side_effect=AssertionError("must not serialize")):
                status = append_consultation_record(workspace, record)
            self.assertFalse(status["persisted"])
            self.assertTrue(status["suppressed"])
            self.assertEqual(status["reason"], "strict_no_write")
            self.assertIsNone(status["record_bytes"])
            self.assertFalse((workspace / ".pecs" / "logs").exists())

    def test_repeated_records_are_append_only_and_do_not_claim_user_rejection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            append_consultation_record(workspace, {"request_id": "one", "eventual_outcome": {"status": "unknown"}})
            append_consultation_record(workspace, {"request_id": "two", "eventual_outcome": {"status": "unknown"}})
            log_path = workspace / ".pecs" / "logs" / "forensic_query_consultations.jsonl"
            records = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertEqual([record["request_id"] for record in records], ["one", "two"])
            self.assertTrue(all(record["diagnostic_only"] for record in records))
            self.assertTrue(all(record["eventual_outcome"]["status"] != "rejected" for record in records))


if __name__ == "__main__":
    unittest.main()

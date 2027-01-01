"""Stage 2A — resource-containment regression tests.

All tests use disposable workspaces and isolated forensic destinations; nothing
writes to production history.  They assert that containment does not change
validation/ranking outcomes and does not drop candidate identities, citations
or per-run distinctions.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.pecs_context_validation import (
    ProjectionRecoveryController,
    RunKind,
    RunRecord,
)
from integrations.pecs_forensic_logger import append_consultation_record
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


def _big_trace(node_count: int = 40) -> dict:
    ids = [f"PECS_ID:mod{i}.Class.method" for i in range(node_count)]
    return {
        "query_text": "q",
        "candidate_universe": {
            "count": node_count,
            "items": ids,
            "truncated": node_count > 500,
        },
        "evidence_by_candidate": {i: {"module_file_name": ["x.py"]} for i in ids},
        "initial_ranking": [{"cluster_id": f"c{i}", "evidence_contributions": []} for i in range(30)],
        "selected_initial_ranking": [{"cluster_id": "c0"}],
        "functional_candidate_ranking": [{"cluster_id": "c0"}],
        "discarded_initial_ranking": [{"cluster_id": f"c{i}"} for i in range(1, 30)],
        "query_task_reranking": {"performed": False, "signals": []},
    }


def _projection(targets=None, trace=None) -> dict:
    return {
        "schema": "pecs_lite.runtime_projection.locality_authority.v3",
        "runtime_targets": targets or [
            {"file": "ocr_engine.py", "node_id": "PECS_ID:ocr_engine", "confidence": 0.3,
             "node_type": "method", "line_range": {"start": 2, "end": 5},
             "projection_source_sha256": "abc"},
        ],
        "secondary_neighbors": [],
        "pecs_lite_status": {"authority_confidence": 0.3},
        "_forensic_trace": trace if trace is not None else _big_trace(),
    }


class RunRecordContainmentTests(unittest.TestCase):
    def test_run_record_trace_is_bounded_but_evidence_is_preserved(self):
        record = RunRecord(
            run_index=1, kind=RunKind.INITIAL, attempt="initial", valid=True,
            confidence=0.3, targets=["ocr_engine.py"],
            projection=_projection(),
        )
        serialized = record.to_dict()
        trace = serialized["forensic_trace"]
        # Bounded: counts + reference, not the full maps.
        self.assertEqual(trace["reference"], "internal_forensic_trace")
        self.assertEqual(trace["evidence_by_candidate_count"], 40)
        self.assertEqual(trace["ranking_counts"]["initial_ranking"], 30)
        self.assertTrue(trace["candidate_sample_sha256"])
        self.assertNotIn("evidence_by_candidate", trace)
        # Evidence that must survive containment:
        self.assertEqual(serialized["raw_projection_targets"][0]["file"], "ocr_engine.py")
        self.assertEqual(serialized["run_index"], 1)
        self.assertEqual(serialized["attempt"], "initial")

    def test_distinct_recovery_runs_remain_distinguishable(self):
        controller = ProjectionRecoveryController(
            runner=lambda **kwargs: {}, workspace_root=Path("."),
        )
        controller.runs = [
            RunRecord(run_index=1, kind=RunKind.INITIAL, attempt="initial",
                      valid=False, confidence=0.1, projection=_projection()),
            RunRecord(run_index=2, kind=RunKind.RECOVERY, attempt="recovery_1",
                      valid=True, confidence=0.4, projection=_projection()),
        ]
        payload = controller.to_dict()
        self.assertEqual([r["attempt"] for r in payload["runs"]], ["initial", "recovery_1"])
        self.assertEqual([r["valid"] for r in payload["runs"]], [False, True])
        self.assertEqual([r["confidence"] for r in payload["runs"]], [0.1, 0.4])
        for run in payload["runs"]:
            self.assertEqual(run["forensic_trace"]["reference"], "internal_forensic_trace")


class AdapterDeduplicationTests(unittest.TestCase):
    def test_runs_not_serialized_twice_and_consumer_trace_bounded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            with patch.object(
                PECSLiteRuntimeAdapter, "_build_projection_inner",
                return_value=_projection(),
            ):
                response = PECSLiteRuntimeAdapter.build_projection_safe(
                    str(workspace), query="ocr engine", query_source="copilot",
                    request_id="req-2a",
                )

            # Consumer-visible per-run trace is bounded (reference, not the maps).
            self.assertNotIn("_forensic_trace", response)
            runs = response["pecs_context_validation"]["runs"]
            self.assertTrue(runs)
            self.assertTrue(all(
                r["forensic_trace"].get("reference") == "internal_forensic_trace"
                for r in runs
            ))
            # Candidate identities/citations remain intact in the projection.
            self.assertEqual(response["runtime_targets"][0]["file"], "ocr_engine.py")

            log_path = workspace / ".pecs" / "logs" / "forensic_query_consultations.jsonl"
            record = json.loads(log_path.read_text().splitlines()[-1])
            # recovery.attempts is a bounded summary referencing validation.runs.
            self.assertEqual(record["recovery"]["attempts_ref"], "validation.runs")
            allowed = {"run_index", "kind", "attempt", "valid", "confidence"}
            for attempt in record["recovery"]["attempts"]:
                self.assertTrue(set(attempt).issubset(allowed))
            # Canonical runs still present exactly once under validation.
            self.assertEqual(len(record["validation"]["runs"]), len(runs))


class ForensicLoggerSafetyTests(unittest.TestCase):
    def test_records_are_append_only_and_preserved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            first = append_consultation_record(workspace, {"request_id": "one"})
            second = append_consultation_record(workspace, {"request_id": "two"})
            self.assertTrue(first["persisted"] and second["persisted"])
            self.assertGreater(first["record_bytes"], 0)
            log_path = workspace / ".pecs" / "logs" / "forensic_query_consultations.jsonl"
            records = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertEqual([r["request_id"] for r in records], ["one", "two"])

    def test_concurrent_writers_do_not_corrupt_records(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            errors = []

            def writer(tag):
                for i in range(8):
                    status = append_consultation_record(
                        workspace, {"request_id": f"{tag}-{i}"}
                    )
                    if not status["persisted"]:
                        errors.append((tag, i))

            threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            log_path = workspace / ".pecs" / "logs" / "forensic_query_consultations.jsonl"
            lines = [line for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(len(lines), 32)
            parsed = [json.loads(line) for line in lines]  # every line must be valid JSON
            self.assertEqual(len({r["request_id"] for r in parsed}), 32)

    def test_logging_failure_is_reported_not_falsely_certified(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / ".pecs").mkdir(parents=True, exist_ok=True)
            # Make the log directory path a file so directory creation fails.
            (workspace / ".pecs" / "logs").write_text("not a directory", encoding="utf-8")
            status = append_consultation_record(workspace, {"request_id": "fail"})
            self.assertFalse(status["persisted"])
            self.assertEqual(status["request_id"], "fail")
            self.assertGreater(status["record_bytes"], 0)


if __name__ == "__main__":
    unittest.main()

import unittest

from integrations.consumer_integration_core import (
    projection_is_advisory,
    run_external_consultations,
)


class ExternalConsultationLoopTests(unittest.TestCase):
    def _projection(self, status="success", confidence=0.0):
        ok = status != "failed"
        return {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "validation_state": "read_only",
            "status": status,
            "runtime_targets": [{"file": "runtime/current.py"}] if ok else [],
            "pecs_lite_status": {"authority_confidence": confidence},
            "pecs_context_validation": {
                "validation_state": "read_only",
                "status": status,
                "evidence_validation": {
                    "projection_integrity_valid": ok,
                    "integrity_pass": [{"file": "runtime/current.py"}] if ok else [],
                    "integrity_unknown": [],
                    "integrity_fail": [] if ok else [{"file": "x.py"}],
                },
                "runs": [{"attempt": "initial", "target_states": []}],
            },
        }

    def test_consultation_runs_once(self):
        calls = []

        def consult(**kwargs):
            calls.append(kwargs["query"])
            return self._projection(status="success", confidence=0.9)

        result = run_external_consultations(consult, "original request")

        self.assertEqual(calls, ["original request"])
        self.assertEqual(result["external_consultation"]["consultation_count"], 1)
        self.assertEqual(result["external_consultation"]["selected_attempt"], 1)
        self.assertNotIn("query", result["external_consultation"]["attempts"][0])
        self.assertEqual(
            result["external_consultation"]["attempts"][0]["query_ref"],
            "canonical_query.original_query",
        )

    def test_query_is_never_reformulated_for_optional_evidence(self):
        calls = []

        def consult(**kwargs):
            calls.append(kwargs["query"])
            return self._projection(status="partial", confidence=0.2)

        result = run_external_consultations(consult, "original request")

        # Absence of optional authority evidence does not trigger a retry.
        self.assertEqual(calls, ["original request"])
        self.assertEqual(result["external_consultation"]["attempts"][0]["integrity_valid"], True)

    def test_projection_is_advisory_helper(self):
        self.assertTrue(projection_is_advisory(self._projection(status="success")))
        self.assertTrue(projection_is_advisory(self._projection(status="partial")))
        self.assertFalse(projection_is_advisory(self._projection(status="failed")))


if __name__ == "__main__":
    unittest.main()

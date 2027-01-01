"""Contract tests for the read-only PECS integrity verifier.

Restored contract (see docs/integrations/pecs-lite.md):

* ``build_projection_safe`` emits ``validation_state: read_only`` and a
  ``status``; it never accepts/rejects or certifies behavioural ownership.
* Integrity checks are file/symbol/topology(currentness) and workspace identity.
  A source/artifact conflict is INCONCLUSIVE (freshness not asserted); a missing
  file, an absent explicitly-requested symbol, or a workspace mismatch FAIL.
* Runtime and historical correspondence are OPTIONAL authority evidence:
  absent => UNKNOWN/advisory, never a failure. A prior rejection is experience,
  not a universal rejection.
* Coverage (identity prerequisite, ambiguity, selected-file connectivity) is a
  diagnostic and never gates the projection.
* Bounded recovery occurs only on integrity failure or an empty candidate set.

Required coverage:
* read-only state, no accepted/surrendered gate;
* integrity is separate from the numeric confidence score;
* missing optional runtime/history evidence stays UNKNOWN;
* historical rejection does not invalidate a current candidate;
* connectivity / match coverage are diagnostic only;
* integer-preserving bounded recovery (max 3 runs) on integrity failure.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from integrations.pecs_context_validation import (
    ContextValidityChecker,
    DEFAULT_ACCEPTANCE_THRESHOLD,
    ProjectionRecoveryController,
    ValidationOutcome,
)
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_workspace() -> Path:
    """Create a temp workspace with live files + .pecs continuity artifacts."""
    root = Path(tempfile.mkdtemp(prefix="pecs-gate-"))

    live_files = {
        "runtime/modules/primary_target.py": "class PrimaryTarget:\n    def run(self):\n        pass\n",
        "runtime/modules/helper.py": "class Helper:\n    def assist(self):\n        pass\n",
        "legacy/old_impl.py": "class OldImpl:\n    pass\n",
    }
    shas = {}
    for rel, content in live_files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        shas[rel] = hashlib.sha256(content.encode("utf-8")).hexdigest()

    locality = {
        "PECS_ID:runtime.modules.primary_target": {
            "file": "runtime/modules/primary_target.py",
            "class": "PrimaryTarget",
            "method": "run",
            "runtime_zone": "general_runtime",
            "source_sha256": shas["runtime/modules/primary_target.py"],
        },
        "PECS_ID:runtime.modules.helper": {
            "file": "runtime/modules/helper.py",
            "class": "Helper",
            "method": "assist",
            "runtime_zone": "general_runtime",
            "source_sha256": shas["runtime/modules/helper.py"],
        },
        "PECS_ID:legacy.old_impl": {
            "file": "legacy/old_impl.py",
            "class": "OldImpl",
            "method": "",
            "runtime_zone": "general_runtime",
            "source_sha256": shas["legacy/old_impl.py"],
        },
    }
    _write_json(root / ".pecs/locality_index.json", locality)
    _write_json(
        root / ".pecs/topology_compact.json",
        {
            "entrypoints": ["PECS_ID:runtime.modules.primary_target"],
            "edges": [
                {"from": "PECS_ID:runtime.modules.primary_target",
                 "to": "PECS_ID:runtime.modules.helper", "type": "import"},
                {"from": "PECS_ID:legacy.old_impl",
                 "to": "PECS_ID:runtime.modules.helper", "type": "import"},
            ],
            "edge_count": 2,
            "workspace_metadata": {"workspace_id": "test"},
        },
    )
    _write_json(
        root / ".pecs/continuity/active_topology.json",
        {"active_runtime_zones": ["general_runtime"],
         "active_topology_zone": "general_runtime",
         "runtime_validation": {}},
    )
    # helper is accepted continuity; primary_target carries a prior rejection.
    # That rejection is EXPERIENCE (advisory), not a universal rejection.
    _write_json(
        root / ".pecs/continuity/engineering_continuity_state.json",
        {
            "active_engineering_chains": [
                {
                    "chain_id": "chain-1",
                    "issue": "primary target work",
                    "outcome_source": "user",
                    "query": "primary target work",
                    "accepted_locality": "runtime/modules/helper.py",
                    "attempted_locality": "runtime/modules/primary_target.py",
                    "rejected_locality": ["runtime/modules/primary_target.py"],
                    "continuity_outcome": "rejected",
                    "runtime_effect_confirmed": False,
                    "continuity_confidence": 0.9,
                    "locality_authority_confidence": 0.4,
                }
            ],
            "continuity_reconstruction_confidence": 0.6,
            "historical_continuity_entry_count": 1,
            "updated_at": "2026-01-01T00:00:00Z",
        },
    )
    return root


def _make_projection(
    files: List[str],
    confidence: float = 0.95,
    node_ids: List[str] | None = None,
) -> Dict[str, Any]:
    """Synthetic projection in the v3 schema shape."""
    runtime_targets = []
    for idx, file_path in enumerate(files):
        node_id = node_ids[idx] if node_ids and idx < len(node_ids) else (
            "PECS_ID:" + file_path.replace("/", ".").replace(".py", "")
        )
        runtime_targets.append(
            {
                "file": file_path,
                "confidence": round(confidence, 3),
                "node_id": node_id,
                "node_type": "module",
                "authority_type": "primary" if idx == 0 else "secondary",
                "evidence_type": "graph_topology",
                "locality_proximity": 0,
            }
        )
    return {
        "schema": "pecs_lite.runtime_projection.locality_authority.v3",
        "profile": "medium_local",
        "runtime_targets": runtime_targets,
        "secondary_neighbors": [],
        "metrics": {"locality_breadth_score": 0.2},
        "pecs_lite_status": {"authority_confidence": round(confidence, 3)},
    }


def _checks(checker: ContextValidityChecker, projection: Dict[str, Any]) -> Dict[str, Any]:
    return {c.code: c for c in checker.check(projection)}


# ---------------------------------------------------------------------------
# Integrity semantics
# ---------------------------------------------------------------------------


class TestIntegrityChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = _make_workspace()

    def test_five_check_codes_present(self):
        self.assertEqual(
            ContextValidityChecker.CHECK_CODES,
            [
                "code_file_correspondence",
                "symbol_correspondence",
                "topology_correspondence",
                "runtime_authority_correspondence",
                "historical_continuity_validity",
            ],
        )

    def test_missing_file_fails_integrity(self):
        projection = _make_projection(files=["does/not/exist.py"])
        checker = ContextValidityChecker(workspace_root=self.workspace)
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["code_file_correspondence"].outcome, ValidationOutcome.FAIL
        )
        self.assertEqual(checker.classify_targets(projection)[0]["integrity"], "fail")
        valid, _ = checker.validated(projection)
        self.assertFalse(valid)

    def test_requested_symbol_absent_fails_integrity(self):
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        checker = ContextValidityChecker(
            workspace_root=self.workspace, query="runtime Missing_Symbol"
        )
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["symbol_correspondence"].outcome, ValidationOutcome.FAIL
        )
        self.assertEqual(checker.classify_targets(projection)[0]["integrity"], "fail")

    def test_orphaned_topology_membership_is_inconclusive(self):
        (self.workspace / "runtime/modules/orphan.py").write_text(
            "class Orphan:\n    pass\n", encoding="utf-8"
        )
        projection = _make_projection(files=["runtime/modules/orphan.py"])
        checker = ContextValidityChecker(workspace_root=self.workspace)
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["topology_correspondence"].outcome, ValidationOutcome.INCONCLUSIVE
        )
        self.assertEqual(checker.classify_targets(projection)[0]["integrity"], "unknown")

    def test_unresolved_query_alignment_is_inconclusive_not_failure(self):
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        checker = ContextValidityChecker(
            workspace_root=self.workspace, query="photosynthesis chlorophyll"
        )
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["code_file_correspondence"].outcome, ValidationOutcome.INCONCLUSIVE
        )
        # Not a failure: the candidate remains an advisory (integrity-unknown) result.
        self.assertFalse(checks["code_file_correspondence"].passed)
        valid, _ = checker.validated(projection)
        self.assertTrue(valid)

    def test_workspace_mismatch_fails_integrity(self):
        root = _make_workspace()
        _write_json(
            root / ".pecs/topology_compact.json",
            {
                "entrypoints": ["PECS_ID:runtime.modules.primary_target"],
                "edges": [
                    {"from": "PECS_ID:runtime.modules.primary_target",
                     "to": "PECS_ID:runtime.modules.helper", "type": "import"},
                ],
                "workspace_metadata": {"workspace_root": "/some/other/workspace"},
            },
        )
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        checks = _checks(ContextValidityChecker(workspace_root=root), projection)
        self.assertEqual(
            checks["topology_correspondence"].outcome, ValidationOutcome.FAIL
        )

    def test_proven_source_change_fails_integrity(self):
        root = _make_workspace()
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        # A recorded source revision that differs from current is a PROVEN
        # currentness contradiction -> integrity failure (never merely unknown).
        projection["runtime_targets"][0]["projection_source_sha256"] = "stale-revision"
        checker = ContextValidityChecker(workspace_root=root)
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["topology_correspondence"].outcome, ValidationOutcome.FAIL
        )
        self.assertEqual(checker.classify_targets(projection)[0]["integrity"], "fail")
        valid, _ = checker.validated(projection)
        self.assertFalse(valid)

    def test_missing_currentness_evidence_is_unknown_not_failure(self):
        # A locality entry with no recorded source hash cannot assert freshness:
        # it is UNKNOWN and must never become a failure.
        root = _make_workspace()
        loc_path = root / ".pecs/locality_index.json"
        locality = json.loads(loc_path.read_text())
        for value in locality.values():
            value.pop("source_sha256", None)
        loc_path.write_text(json.dumps(locality))
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        checker = ContextValidityChecker(workspace_root=root)
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["topology_correspondence"].outcome, ValidationOutcome.INCONCLUSIVE
        )
        self.assertNotEqual(checker.classify_targets(projection)[0]["integrity"], "fail")
        valid, _ = checker.validated(projection)
        self.assertTrue(valid)


# ---------------------------------------------------------------------------
# Optional authority evidence is advisory
# ---------------------------------------------------------------------------


class TestOptionalAuthorityAdvisory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = _make_workspace()

    def test_runtime_missing_is_unknown_not_failure(self):
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        checker = ContextValidityChecker(
            workspace_root=self.workspace,
            query="live runtime assist helper",
            runtime_available=False,
        )
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["runtime_authority_correspondence"].outcome,
            ValidationOutcome.INCONCLUSIVE,
        )
        # Absence of runtime evidence is UNKNOWN; it neither fails nor is required.
        valid, _ = checker.validated(projection)
        self.assertTrue(valid)

    def test_historical_rejection_is_advisory_not_invalidation(self):
        projection = _make_projection(
            files=["runtime/modules/primary_target.py"],
            confidence=0.99,
            node_ids=["PECS_ID:runtime.modules.primary_target"],
        )
        checker = ContextValidityChecker(
            workspace_root=self.workspace,
            query="primary target work",
        )
        checks = _checks(checker, projection)
        self.assertEqual(
            checks["historical_continuity_validity"].outcome, ValidationOutcome.PASS
        )
        state = checker.classify_targets(projection)[0]
        self.assertIn("advisory", state["reasons"]["historical_continuity_validity"])
        # A prior failure/rejection does not fail or invalidate the target.
        self.assertEqual(state["integrity"], "pass")
        valid, _ = checker.validated(projection)
        self.assertTrue(valid)

    def test_high_confidence_does_not_override_integrity_failure(self):
        projection = _make_projection(files=["does/not/exist.py"], confidence=1.0)
        checker = ContextValidityChecker(
            workspace_root=self.workspace, query="missing module work"
        )
        valid, _ = checker.validated(projection)
        self.assertFalse(valid)


# ---------------------------------------------------------------------------
# Coverage / connectivity are diagnostic
# ---------------------------------------------------------------------------


class TestCoverageDiagnostic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = _make_workspace()

    def test_identity_free_query_is_not_gated(self):
        projection = _make_projection(
            files=["runtime/modules/helper.py"],
            node_ids=["PECS_ID:runtime.modules.helper"],
        )
        checker = ContextValidityChecker(
            workspace_root=self.workspace, query="runtime assist helper module"
        )
        checks = _checks(checker, projection)
        coverage = checks["locality_sufficient"]
        # No explicit identity => no authoritative requirements, yet no gate.
        self.assertEqual(coverage.evidence["authoritative_requirements"], {})
        valid, _ = checker.validated(projection)
        self.assertTrue(valid)

    def test_connectivity_is_diagnostic(self):
        (self.workspace / "runtime/modules/orphan.py").write_text(
            "class Orphan:\n    pass\n", encoding="utf-8"
        )
        projection = _make_projection(
            files=["runtime/modules/helper.py", "runtime/modules/orphan.py"],
            node_ids=["PECS_ID:runtime.modules.helper", "PECS_ID:runtime.modules.orphan"],
        )
        checker = ContextValidityChecker(
            workspace_root=self.workspace, query="trace helper module wiring"
        )
        checks = _checks(checker, projection)
        coverage = checks["locality_sufficient"]
        self.assertIn("connected_selected_files", coverage.evidence)
        # Connectivity (or its absence) never invalidates an advisory projection.
        valid, _ = checker.validated(projection)
        self.assertTrue(valid)


# ---------------------------------------------------------------------------
# Read-only projection state
# ---------------------------------------------------------------------------


class TestReadOnlyProjectionState(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = _make_workspace()

    def _run(self, projection: Dict[str, Any]) -> Dict[str, Any]:
        controller = ProjectionRecoveryController(
            runner=lambda **_: projection,
            workspace_root=self.workspace,
            query="runtime assist helper module",
        )
        return controller.execute()

    def test_state_is_read_only_not_accept_reject(self):
        result = self._run(_make_projection(files=["runtime/modules/helper.py"]))
        pcv = result["pecs_context_validation"]
        self.assertEqual(result["validation_state"], "read_only")
        self.assertEqual(pcv["validation_state"], "read_only")
        self.assertIn(pcv["status"], {"success", "partial", "failed"})
        # The accept/surrender authority gate is gone.
        self.assertNotIn("accepted", pcv)
        self.assertNotIn("final_state", pcv)
        self.assertNotIn("surrender_reason", pcv)

    def test_targets_carry_integrity_and_optional_authority(self):
        result = self._run(_make_projection(files=["runtime/modules/helper.py"]))
        target = result["runtime_targets"][0]
        self.assertIn(target["integrity"], {"pass", "unknown", "fail"})
        self.assertIn("optional_authority", target)
        self.assertEqual(target["optional_authority"]["historical"], "advisory")
        self.assertIn(target["optional_authority"]["runtime"], {"confirmed", "unavailable"})

    def test_integrity_failure_reports_failed_status(self):
        result = self._run(_make_projection(files=["does/not/exist.py"]))
        self.assertEqual(result["pecs_context_validation"]["status"], "failed")
        self.assertEqual(result["runtime_targets"][0]["integrity"], "fail")
        ev = result["pecs_context_validation"]["evidence_validation"]
        self.assertIn("does/not/exist.py",
                      [c["file"] for c in ev["integrity_fail"]])

    def test_evidence_validation_uses_integrity_buckets(self):
        result = self._run(
            _make_projection(
                files=["runtime/modules/helper.py", "does/not/exist.py"],
                node_ids=["PECS_ID:runtime.modules.helper", "PECS_ID:does.not.exist"],
            )
        )
        ev = result["pecs_context_validation"]["evidence_validation"]
        self.assertIn("runtime/modules/helper.py",
                      [c["file"] for c in ev["integrity_pass"]])
        self.assertIn("does/not/exist.py",
                      [c["file"] for c in ev["integrity_fail"]])
        self.assertIn("projection_integrity_valid", ev)


# ---------------------------------------------------------------------------
# Bounded recovery (integrity-only)
# ---------------------------------------------------------------------------


class TestIntegrityRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = _make_workspace()

    def test_recovery_only_on_integrity_failure_max_three(self):
        calls: List[Dict[str, Any]] = []

        def runner(**kwargs: Any) -> Dict[str, Any]:
            calls.append(_make_projection(files=["does/not/exist.py"]))
            return calls[-1]

        controller = ProjectionRecoveryController(
            runner=runner, workspace_root=self.workspace, query="missing module work"
        )
        result = controller.execute()
        self.assertEqual(len(calls), 3, "initial + 2 recovery runs maximum")
        self.assertEqual(controller.recovery_count, 2)
        self.assertEqual(result["pecs_context_validation"]["status"], "failed")

    def test_no_recovery_for_optional_evidence_absence(self):
        calls: List[Dict[str, Any]] = []

        def runner(**kwargs: Any) -> Dict[str, Any]:
            calls.append(_make_projection(
                files=["runtime/modules/helper.py"],
                node_ids=["PECS_ID:runtime.modules.helper"],
            ))
            return calls[-1]

        controller = ProjectionRecoveryController(
            runner=runner, workspace_root=self.workspace,
            query="runtime assist helper module",
        )
        result = controller.execute()
        # Integrity is satisfied; optional runtime/history absence never recovers.
        self.assertEqual(len(calls), 1)
        self.assertEqual(controller.recovery_count, 0)

    def test_recovery_counter_does_not_reset(self):
        calls: List[Dict[str, Any]] = []

        def runner(**kwargs: Any) -> Dict[str, Any]:
            calls.append(_make_projection(files=["does/not/exist.py"]))
            return calls[-1]

        controller = ProjectionRecoveryController(
            runner=runner, workspace_root=self.workspace, query="missing module work"
        )
        controller.execute()
        self.assertEqual(controller.recovery_count, 2)
        controller.execute()
        self.assertEqual(controller.recovery_count, 2)
        self.assertEqual(len(calls), 6)

    def test_quarantine_is_integrity_driven(self):
        received: List[List[str]] = []

        def runner(**kwargs: Any) -> Dict[str, Any]:
            received.append(list(kwargs.get("quarantine", [])))
            return _make_projection(files=["does/not/exist.py"])

        controller = ProjectionRecoveryController(
            runner=runner, workspace_root=self.workspace, query="missing module work"
        )
        controller.execute()
        self.assertEqual(received[0], [])
        self.assertIn("does/not/exist.py", received[1])
        self.assertIn("does/not/exist.py", controller.quarantined)

    def test_recovery_after_proven_currentness_failure(self):
        calls: List[Dict[str, Any]] = []

        def runner(**kwargs: Any) -> Dict[str, Any]:
            projection = _make_projection(
                files=["runtime/modules/helper.py"],
                node_ids=["PECS_ID:runtime.modules.helper"],
            )
            projection["runtime_targets"][0]["projection_source_sha256"] = "stale-revision"
            calls.append(projection)
            return projection

        controller = ProjectionRecoveryController(
            runner=runner, workspace_root=self.workspace,
            query="runtime assist helper module",
        )
        result = controller.execute()
        # A proven currentness failure is repairable -> bounded recovery runs.
        self.assertEqual(len(calls), 3)
        self.assertEqual(controller.recovery_count, 2)
        self.assertEqual(result["pecs_context_validation"]["status"], "failed")
        self.assertIn("runtime/modules/helper.py", controller.quarantined)

    def test_no_recovery_for_unknown_currentness(self):
        workspace = _make_workspace()
        loc_path = workspace / ".pecs/locality_index.json"
        locality = json.loads(loc_path.read_text())
        for value in locality.values():
            value.pop("source_sha256", None)
        loc_path.write_text(json.dumps(locality))
        calls: List[Dict[str, Any]] = []

        def runner(**kwargs: Any) -> Dict[str, Any]:
            calls.append(_make_projection(
                files=["runtime/modules/helper.py"],
                node_ids=["PECS_ID:runtime.modules.helper"],
            ))
            return calls[-1]

        controller = ProjectionRecoveryController(
            runner=runner, workspace_root=workspace,
            query="runtime assist helper module",
        )
        controller.execute()
        # UNKNOWN currentness must not trigger recovery to manufacture certainty.
        self.assertEqual(len(calls), 1)
        self.assertEqual(controller.recovery_count, 0)

    def test_default_acceptance_threshold_constant_is_retained(self):
        self.assertEqual(DEFAULT_ACCEPTANCE_THRESHOLD, 0.70)


class TestAdapterReadOnlyDelivery(unittest.TestCase):
    def test_build_projection_safe_is_read_only(self):
        with patch(
            "integrations.pecs_lite_runtime_adapter.append_consultation_record",
            return_value={"persisted": False, "record_bytes": 0, "request_id": "test"},
        ):
            result = PECSLiteRuntimeAdapter.build_projection_safe(
                workspace_root=".",
                query="evidence correlator workspace graph builder commandcode",
                model_size="medium",
                profile_class="medium",
                query_source="test_read_only",
            )
        self.assertIn("forensic_diagnostic", result)
        self.assertTrue(
            str(result.get("schema", "")).startswith("pecs_lite.runtime_projection")
        )
        pcv = result.get("pecs_context_validation", {})
        self.assertEqual(result.get("validation_state"), "read_only")
        self.assertEqual(pcv.get("validation_state"), "read_only")
        self.assertIn(pcv.get("status"), {"success", "partial", "failed", "source_only"})
        self.assertNotIn("accepted", pcv)


if __name__ == "__main__":
    unittest.main()

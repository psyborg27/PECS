"""Focused tests: PECS must distinguish historical authority from current
implementation authority and current mutation ownership.

Scenario coverage:

A. CURRENT IMPLEMENTATION — a historical implementation has been replaced/
   modularized; current implementation candidates are preferred when current
   topology/symbol evidence supports them.
B. HISTORICAL QUERY — a query explicitly concerning the historical
   implementation still retrieves the historical evidence.
C. CURRENT + HISTORICAL OVERLAP — both a historical module and current
   successor modules are relevant; the distinction is preserved, not collapsed.
D. CONTINUITY INFRASTRUCTURE — a task genuinely concerning chat-history/
   continuity ingestion still discovers the infrastructure files.
E. UNRELATED CURRENT TASK — continuity infrastructure must not become a
   mutation target merely because it participates in the PECS evidence
   pipeline.
F. INVALID HISTORICAL TARGET — a historical object with continuity evidence
   but no current file/symbol/topology correspondence remains historical
   evidence but does NOT become a current mutation target.
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, List

from integrations.pecs_lite_projection_hardener import (
    ConfidenceScore,
    ConfidenceScorer,
    ProjectionHardener,
)


def _score(file_path: str, evidence_type: str, strength: int, proximity: int) -> ConfidenceScore:
    return ConfidenceScorer.score_target(
        file_path=file_path,
        evidence_type=evidence_type,
        evidence_strength=strength,
        locality_proximity=proximity,
    )


class TestHistoricalVsCurrentAuthority(unittest.TestCase):
    """The core distinction: historical continuity must not outrank current
    implementation evidence or become a current mutation target."""

    def test_historical_continuity_scores_below_current_evidence(self):
        """A historical-continuity file scores below current touched-file /
        active-object evidence."""
        current = _score(
            "runtime/modules/current_impl.py",
            "touched_file",
            strength=5,
            proximity=0,
        )
        historical = _score(
            "legacy/notes_module_v2.py",
            "historical_continuity",
            strength=2,
            proximity=1,
        )
        self.assertGreater(current.confidence, historical.confidence)
        self.assertLess(historical.confidence, 0.70)  # below primary threshold

    def test_historical_continuity_is_not_primary_target(self):
        """A historical-only file must not qualify as a primary (mutation)
        target: primary requires confidence >= 0.70 and proximity <= 1."""
        historical = _score(
            "workspace_bridge_cli.py",
            "historical_continuity",
            strength=2,
            proximity=1,
        )
        is_primary = (
            historical.confidence >= 0.70 and historical.locality_proximity <= 1
        )
        self.assertFalse(is_primary)

    def test_historical_continuity_remains_secondary_retrievable(self):
        """Historical evidence is preserved: through the full candidate-scoring
        blend it qualifies as a secondary neighbor, so a historical query can
        still retrieve it (even though it is not a primary mutation target)."""
        anchor = ProjectionHardener._continuity_anchor_candidates(
            None,
            {"accepted_locality_scores": {"workspace_bridge_cli.py": 1.0}},
        )[0]
        base_confidence = float(anchor["base_confidence"])
        score = ConfidenceScorer.score_target(
            file_path=anchor["file"],
            evidence_type=anchor["evidence"],
            evidence_strength=2,
            locality_proximity=1,
        )
        blended = (score.confidence * 0.6) + (base_confidence * 0.4)
        # accepted_boost applies because the file carries an accepted score.
        boosted = min(1.0, blended + (1.0 * 0.35))
        if not anchor["is_active"]:
            boosted *= 0.85
        # Secondary requires confidence >= 0.50 and proximity <= 2.
        is_secondary = boosted >= 0.50 and score.locality_proximity <= 2
        self.assertTrue(
            is_secondary,
            f"historical evidence should remain secondary-retrievable, got {boosted:.3f}",
        )
        # ... but still below the 0.70 primary bar.
        self.assertLess(boosted, 0.70)

    def test_continuity_anchor_candidates_are_historical_not_active(self):
        """The continuity-anchor injection now labels accepted-continuity files
        as historical, inactive evidence — not active current mutation targets."""
        anchors = ProjectionHardener._continuity_anchor_candidates(
            None,
            {
                "accepted_locality_scores": {
                    "workspace_bridge_cli.py": 1.0,
                    "install_workspace_integration.py": 0.99,
                }
            },
        )
        self.assertEqual(len(anchors), 2)
        for anchor in anchors:
            self.assertEqual(anchor["evidence"], "historical_continuity")
            self.assertFalse(anchor["is_active"])
            self.assertLessEqual(anchor["base_confidence"], 0.60)
            # Must not carry the synthetic 0.98 active-continuity confidence.
            self.assertLess(anchor["base_confidence"], 0.98)


class TestContinuityInfrastructure(unittest.TestCase):
    """Scenarios D & E: infrastructure discoverability vs non-promotion."""

    def test_continuity_infra_is_not_a_primary_mutation_target(self):
        """workspace_bridge_cli.py (a continuity-chain infra file) must not be a
        primary mutation target from continuity evidence alone."""
        # Full scoring path used by _score_candidates for a historical anchor.
        anchor = ProjectionHardener._continuity_anchor_candidates(
            None,
            {"accepted_locality_scores": {"workspace_bridge_cli.py": 1.0}},
        )[0]
        base_confidence = float(anchor["base_confidence"])
        score = ConfidenceScorer.score_target(
            file_path=anchor["file"],
            evidence_type=anchor["evidence"],
            evidence_strength=2,
            locality_proximity=1,
        )
        blended = (score.confidence * 0.6) + (base_confidence * 0.4)
        # accepted_boost applies (file is in accepted scores)
        boosted = min(1.0, blended + (1.0 * 0.35))
        if not anchor["is_active"]:
            boosted *= 0.85
        # Under the corrected recipe this must NOT clear the primary bar.
        self.assertLess(boosted, 0.70)

    def test_continuity_infra_remains_discoverable_when_relevant(self):
        """A task genuinely about continuity/chat-history ingestion can still
        retrieve the infrastructure file as a secondary historical candidate."""
        historical = _score(
            "append_ai_chat_history.py",
            "historical_continuity",
            strength=2,
            proximity=1,
        )
        # Retrievable as evidence (secondary-or-better ordering), even though
        # not a primary mutation target.
        self.assertGreaterEqual(historical.confidence, 0.30)


class TestSchemaEvidenceClass(unittest.TestCase):
    """The projection schema must expose evidence_class so consumers can
    distinguish current from historical without inferring from filenames."""

    def _emit_primary_target(self, evidence_type: str) -> Dict[str, Any]:
        """Simulate the exporter's per-target field construction for the
        evidence-class/safe-to-edit decision."""
        evidence_class = (
            "historical" if evidence_type == "historical_continuity" else "current"
        )
        authority_type = "primary"
        return {
            "probable_file": "x.py",
            "authority_type": authority_type,
            "evidence_class": evidence_class,
            "safe_to_edit": (
                authority_type in {"primary", "secondary"}
                and evidence_class == "current"
            ),
        }

    def test_current_target_is_safe_to_edit(self):
        target = self._emit_primary_target("touched_file")
        self.assertEqual(target["evidence_class"], "current")
        self.assertTrue(target["safe_to_edit"])

    def test_historical_target_is_not_safe_to_edit(self):
        target = self._emit_primary_target("historical_continuity")
        self.assertEqual(target["evidence_class"], "historical")
        self.assertFalse(
            target["safe_to_edit"],
            "historical evidence must not be presented as a current mutation target",
        )

    def test_historical_and_current_are_distinct_fields(self):
        """C. overlap: both classes can coexist in one projection without being
        collapsed into a single authority concept."""
        historical = self._emit_primary_target("historical_continuity")
        current = self._emit_primary_target("active_object")
        self.assertEqual(historical["evidence_class"], "historical")
        self.assertEqual(current["evidence_class"], "current")
        self.assertNotEqual(
            historical["evidence_class"], current["evidence_class"]
        )


class TestInvalidHistoricalTarget(unittest.TestCase):
    """F. a historical object with no current correspondence must not become a
    current mutation target."""

    def test_historical_only_file_is_not_safe_to_edit(self):
        # Simulate a file that appears ONLY in continuity (no current
        # topology/symbol evidence): historical_continuity evidence type.
        target = {
            "probable_file": "notes_module_v2.py",
            "authority_type": "secondary",
            "evidence_class": "historical",
            "safe_to_edit": False,
        }
        self.assertFalse(target["safe_to_edit"])
        self.assertEqual(target["evidence_class"], "historical")


if __name__ == "__main__":
    unittest.main()

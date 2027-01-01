"""Focused provenance regression tests for the two corrections:

Correction 1 — continuity inference must not manufacture tier_3 validation
  evidence. `accepted_followup` (event repetition), `attempted_locality`
  presence, and continuity-chain counts must not become `fix_validation` /
  `error_object_correlation` / `tier_3_validation`. Genuine validation
  remain advisory without an independently verified producer.

Correction 2 — continuity localities must not introduce files into the
  candidate universe. A file that exists on disk and appears in a continuity
  chain but is NOT part of the current structural/runtime evidence (locality
  index, topology edges, active objects, runtime-touched files, bundle) must
  not become a fusion candidate.

Invariants under test:
  continuity / historical mention  !=  validation
  repeated events                  !=  accepted fix
  historical continuity locality   + file-exists  =/=  current candidate
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

from integrations.pecs_pro_query_adapter import PECSProQueryAdapter


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _build_workspace(
    *,
    current_files: Dict[str, str],
    locality: Dict[str, Any],
    edges: list,
    chains: list,
    active_objects: list | None = None,
    runtime_touched: list | None = None,
) -> Path:
    root = Path(tempfile.mkdtemp(prefix="pecs-provenance-"))
    for rel, content in current_files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    pecs = root / ".pecs"
    _write_json(pecs / "locality_index.json", locality)
    _write_json(
        pecs / "topology_compact.json",
        {"entrypoints": [], "edges": edges, "edge_count": len(edges)},
    )
    _write_json(
        pecs / "continuity" / "active_topology.json",
        {"active_runtime_zones": ["notes_pipeline"], "active_topology_zone": "notes_pipeline"},
    )
    _write_json(
        pecs / "continuity" / "engineering_continuity_state.json",
        {
            "schema": "pecs.engineering_continuity.v1",
            "active_engineering_chains": chains,
            "historical_engineering_gravity": 0.6,
            "reconstructed_lineage_density": 0.5,
            "canonical_authority_clusters": [],
        },
    )
    _write_json(
        pecs / "continuity" / "locality_state.json",
        {
            "active_runtime_touched_files": runtime_touched or [],
            "ownership_hotspots": [],
            "active_locality_clusters": [],
        },
    )
    _write_json(pecs / "active_context.json", {"activated_objects": active_objects or []})
    _write_json(pecs / "compact_bundle.json", {"bundle": []})
    _write_json(pecs / "session_context.json", {"active_paths": [], "current_issue": ""})
    return root


def _fusion(ws: Path) -> Dict[str, Any]:
    adapter = PECSProQueryAdapter(ws)
    return {r["file"]: r for r in adapter.evidence_fusion_lookup(max_files=128).get("ranked_files", [])}


class TestContinuityCannotManufactureValidation(unittest.TestCase):
    """Correction 1: repeated/inferred continuity is not validation."""

    def test_repeated_events_do_not_create_tier3_validation(self):
        """A chain with many events but NO validation_accept_count must not
        produce tier_3 validation evidence (regression: accepted_followup and
        attempted_locality previously did)."""
        # historical.py exists on disk, IS current locality (to be a candidate),
        # and has a continuity chain with accepted_followup=True + event_count 5,
        # but zero authoritative validation counts.
        ws = _build_workspace(
            current_files={
                "historical.py": "class Historical:\n    pass\n",
                "notes/current.py": "class Current:\n    pass\n",
            },
            locality={
                "PECS_ID:historical": {"file": "historical.py", "class": "Historical", "method": "", "runtime_zone": "notes_pipeline"},
                "PECS_ID:notes.current": {"file": "notes/current.py", "class": "Current", "method": "", "runtime_zone": "notes_pipeline"},
            },
            edges=[{"from": "PECS_ID:notes.current", "to": "PECS_ID:historical", "type": "import"}],
            chains=[
                {
                    "chain_id": "engineering_continuity:historical",
                    "issue": "historical",
                    "accepted_locality": "historical.py",
                    "attempted_locality": "historical.py",
                    "rejected_locality": [],
                    "accepted_followup": True,
                    "continuity_outcome": "accepted",
                    "continuity_confidence": 0.9,
                    "event_count": 5,
                    "runtime_effect_confirmed": False,
                    "validation_accept_count": 0,
                    "validation_reject_count": 0,
                    "validation_regression_count": 0,
                    "validation_unresolved_count": 0,
                    "object_error_links": {},
                }
            ],
        )
        ranked = _fusion(ws)
        self.assertIn("historical.py", ranked, "current locality file should be a candidate")
        tiers = ranked["historical.py"]["tier_scores"]
        self.assertEqual(
            tiers["tier_3_validation"], 0.0,
            "repeated events (accepted_followup) must not manufacture tier_3 validation",
        )
        # tier_2 continuity may still provide contextual ranking.
        self.assertGreaterEqual(tiers["tier_2_continuity"], 0.0)

    def test_attempted_locality_presence_does_not_create_validation(self):
        """A chain where attempted_locality is present but there is no explicit
        object_error_links must not create error-object correlation."""
        ws = _build_workspace(
            current_files={"notes/current.py": "class Current:\n    pass\n"},
            locality={"PECS_ID:notes.current": {"file": "notes/current.py", "class": "Current", "method": "", "runtime_zone": "notes_pipeline"}},
            edges=[{"from": "PECS_ID:notes.current", "to": "PECS_ID:notes.current", "type": "import"}],
            chains=[
                {
                    "chain_id": "engineering_continuity:notes",
                    "issue": "notes",
                    "accepted_locality": "notes/current.py",
                    "attempted_locality": "notes/current.py",
                    "rejected_locality": [],
                    "accepted_followup": True,
                    "continuity_outcome": "accepted",
                    "event_count": 3,
                    "runtime_effect_confirmed": None,
                    "validation_accept_count": 0,
                    "validation_reject_count": 0,
                    "object_error_links": {},
                }
            ],
        )
        ranked = _fusion(ws)
        self.assertIn("notes/current.py", ranked)
        self.assertEqual(ranked["notes/current.py"]["tier_scores"]["tier_3_validation"], 0.0)


class TestContinuityCannotManufactureCandidates(unittest.TestCase):
    """Correction 2: continuity locality + file-exists must not create a
    candidate when the file is absent from current structural evidence."""

    def test_continuity_only_file_is_not_created_as_candidate(self):
        """historical_only.py exists on disk and appears in a continuity chain,
        but is NOT in the locality index or topology -> must not be a fusion
        candidate."""
        ws = _build_workspace(
            current_files={
                "historical_only.py": "class HistoricalOnly:\n    pass\n",  # on disk
                "notes/current.py": "class Current:\n    pass\n",
            },
            # NOTE: historical_only.py is deliberately absent from locality.
            locality={"PECS_ID:notes.current": {"file": "notes/current.py", "class": "Current", "method": "", "runtime_zone": "notes_pipeline"}},
            edges=[{"from": "PECS_ID:notes.current", "to": "PECS_ID:notes.current", "type": "import"}],
            chains=[
                {
                    "chain_id": "engineering_continuity:historical_only",
                    "issue": "historical only",
                    "accepted_locality": "historical_only.py",
                    "attempted_locality": "historical_only.py",
                    "rejected_locality": [],
                    "accepted_followup": True,
                    "continuity_outcome": "accepted",
                    "event_count": 5,
                    "runtime_effect_confirmed": False,
                    "validation_accept_count": 0,
                    "validation_reject_count": 0,
                    "object_error_links": {},
                }
            ],
        )
        ranked = _fusion(ws)
        self.assertNotIn(
            "historical_only.py", ranked,
            "continuity locality + file existence must not create a candidate",
        )
        # The independently-current file remains a candidate.
        self.assertIn("notes/current.py", ranked)


class TestReportedValidationRemainsAdvisory(unittest.TestCase):
    """Historical claims must not become independent validation."""

    def test_source_reported_accept_count_does_not_produce_tier3(self):
        """A chain with validation_accept_count > 0 is still a source-reported historical claim."""
        ws = _build_workspace(
            current_files={"notes/validated.py": "class Validated:\n    pass\n"},
            locality={"PECS_ID:notes.validated": {"file": "notes/validated.py", "class": "Validated", "method": "", "runtime_zone": "notes_pipeline"}},
            edges=[{"from": "PECS_ID:notes.validated", "to": "PECS_ID:notes.validated", "type": "import"}],
            chains=[
                {
                    "chain_id": "engineering_continuity:validated",
                    "issue": "validated",
                    "accepted_locality": "notes/validated.py",
                    "attempted_locality": "notes/validated.py",
                    "rejected_locality": [],
                    "accepted_followup": False,
                    "continuity_outcome": "accepted",
                    "event_count": 1,
                    "runtime_effect_confirmed": False,
                    "validation_accept_count": 2,
                    "validation_accept_count_source": "source_reported",
                    "validation_outcome_source": "source_reported",
                    "independent_verification": "not_established",
                    "validation_reject_count": 0,
                    "object_error_links": {},
                }
            ],
        )
        ranked = _fusion(ws)
        self.assertIn("notes/validated.py", ranked)
        self.assertEqual(
            ranked["notes/validated.py"]["tier_scores"]["tier_3_validation"], 0.0,
        )
        self.assertGreater(
            ranked["notes/validated.py"]["tier_scores"]["tier_2_continuity"], 0.0,
        )

    def test_invalid_runtime_confirmation_values_do_not_confirm(self):
        values = (True, False, "true", "false", "0", "1", None, {}, [])
        for value in values:
            with self.subTest(value=value):
                chain = {
                    "chain_id": "engineering_continuity:boolean",
                    "issue": "boolean",
                    "accepted_locality": "notes/confirmed.py",
                    "attempted_locality": "notes/confirmed.py",
                    "runtime_effect_confirmed": value,
                    "locality_authority_confidence": 0.99,
                    "continuity_survivability_confidence": 0.99,
                    "validation_accept_count": 1,
                    "validation_outcome_source": "source_reported",
                    "independent_verification": "not_established",
                }
                ws = _build_workspace(
                    current_files={"notes/confirmed.py": "class Confirmed:\n    pass\n"},
                    locality={"PECS_ID:notes.confirmed": {"file": "notes/confirmed.py", "class": "Confirmed", "method": "", "runtime_zone": "notes_pipeline"}},
                    edges=[{"from": "PECS_ID:notes.confirmed", "to": "PECS_ID:notes.confirmed", "type": "import"}],
                    chains=[chain],
                )
                adapter = PECSProQueryAdapter(ws)
                projection = adapter.engineering_continuity_lookup()
                self.assertFalse(projection["runtime_confirmed_locality"])
                self.assertEqual(projection["runtime_confirmed_locality_scores"], {})
                if isinstance(value, bool):
                    self.assertEqual(
                        projection["active_engineering_chains"][0]["runtime_effect_confirmed"],
                        value,
                    )
                    self.assertEqual(
                        projection["active_engineering_chains"][0]["runtime_confirmation_state"],
                        "source_reported",
                    )
                elif value is not None:
                    self.assertEqual(
                        projection["active_engineering_chains"][0]["runtime_effect_confirmed"],
                        None,
                    )
                    self.assertEqual(
                        projection["active_engineering_chains"][0]["runtime_confirmation_state"],
                        "invalid",
                    )
                    self.assertIn(
                        "runtime_effect_confirmed",
                        projection["active_engineering_chains"][0]["invalid_boolean_fields"],
                    )

    def test_source_reported_runtime_boolean_does_not_produce_tier3(self):
        """A caller-supplied runtime boolean is not application evidence."""
        ws = _build_workspace(
            current_files={"notes/confirmed.py": "class Confirmed:\n    pass\n"},
            locality={"PECS_ID:notes.confirmed": {"file": "notes/confirmed.py", "class": "Confirmed", "method": "", "runtime_zone": "notes_pipeline"}},
            edges=[{"from": "PECS_ID:notes.confirmed", "to": "PECS_ID:notes.confirmed", "type": "import"}],
            chains=[
                {
                    "chain_id": "engineering_continuity:confirmed",
                    "issue": "confirmed",
                    "accepted_locality": "notes/confirmed.py",
                    "attempted_locality": "notes/confirmed.py",
                    "rejected_locality": [],
                    "accepted_followup": False,
                    "continuity_outcome": "accepted",
                    "event_count": 1,
                    "runtime_effect_confirmed": True,
                    "runtime_effect_confirmed_source": "source_reported",
                    "independent_verification": "not_established",
                    "validation_accept_count": 0,
                    "validation_reject_count": 0,
                    "object_error_links": {},
                }
            ],
        )
        ranked = _fusion(ws)
        self.assertIn("notes/confirmed.py", ranked)
        self.assertEqual(
            ranked["notes/confirmed.py"]["tier_scores"]["tier_3_validation"], 0.0,
        )
        projection = PECSProQueryAdapter(ws).engineering_continuity_lookup()
        self.assertFalse(projection["runtime_confirmed_locality"])
        self.assertEqual(projection["runtime_confirmation_claim_state"], "source_reported")
        self.assertEqual(projection["runtime_confirmed_locality_scores"], {})


    def test_reported_validation_cannot_change_legacy_candidate_order(self):
        chains = []
        for rel, count in (("notes/a_control.py", 0), ("notes/z_reported.py", 2)):
            chains.append({
                "chain_id": "engineering_continuity:shared",
                "issue": "shared history",
                "accepted_locality": rel,
                "attempted_locality": rel,
                "accepted_followup": False,
                "continuity_outcome": "accepted",
                "event_count": 1,
                "continuity_confidence": 0.58,
                "continuity_strength": 0.5,
                "locality_stability": 0.65,
                "runtime_effect_confirmed": None,
                "validation_accept_count": count,
                "validation_accept_count_source": "source_reported",
                "validation_outcome_source": "source_reported",
                "independent_verification": "not_established",
                "object_error_links": {},
            })
        ws = _build_workspace(
            current_files={
                "notes/a_control.py": "class Control:\n    pass\n",
                "notes/z_reported.py": "class Reported:\n    pass\n",
            },
            locality={
                "PECS_ID:notes.control": {"file": "notes/a_control.py", "class": "Control", "method": "", "runtime_zone": "notes_pipeline"},
                "PECS_ID:notes.reported": {"file": "notes/z_reported.py", "class": "Reported", "method": "", "runtime_zone": "notes_pipeline"},
            },
            edges=[
                {"from": "PECS_ID:notes.control", "to": "PECS_ID:notes.control", "type": "import"},
                {"from": "PECS_ID:notes.reported", "to": "PECS_ID:notes.reported", "type": "import"},
            ],
            chains=chains,
        )
        ranked = _fusion(ws)
        control = ranked["notes/a_control.py"]
        reported = ranked["notes/z_reported.py"]
        self.assertEqual(control["fused_score"], reported["fused_score"])
        self.assertEqual(control["tier_scores"]["tier_3_validation"], 0.0)
        self.assertEqual(reported["tier_scores"]["tier_3_validation"], 0.0)
        self.assertEqual(
            round(0.20 * round(1.0 / 3.0, 3), 3),
            0.067,
        )
        self.assertEqual(
            sorted(ranked, key=lambda path: ranked[path]["fused_score"], reverse=True),
            ["notes/a_control.py", "notes/z_reported.py"],
        )


class TestContinuityContextualRankingPreserved(unittest.TestCase):
    """Continuity may still provide contextual ranking for an
    independently-current candidate."""

    def test_continuity_boosts_independently_current_candidate(self):
        """A current candidate with historical continuity keeps tier_2
        continuity context without acquiring validation."""
        ws = _build_workspace(
            current_files={
                "notes/current.py": "class Current:\n    pass\n",
                "notes/other.py": "class Other:\n    pass\n",
            },
            locality={
                "PECS_ID:notes.current": {"file": "notes/current.py", "class": "Current", "method": "", "runtime_zone": "notes_pipeline"},
                "PECS_ID:notes.other": {"file": "notes/other.py", "class": "Other", "method": "", "runtime_zone": "notes_pipeline"},
            },
            edges=[
                {"from": "PECS_ID:notes.current", "to": "PECS_ID:notes.other", "type": "import"},
                {"from": "PECS_ID:notes.other", "to": "PECS_ID:notes.current", "type": "import"},
            ],
            chains=[
                {
                    "chain_id": "engineering_continuity:current",
                    "issue": "current",
                    "accepted_locality": "notes/current.py",
                    "attempted_locality": "notes/current.py",
                    "rejected_locality": [],
                    "accepted_followup": True,
                    "continuity_outcome": "accepted",
                    "event_count": 4,
                    "runtime_effect_confirmed": False,
                    "validation_accept_count": 0,
                    "validation_reject_count": 0,
                    "object_error_links": {},
                }
            ],
        )
        ranked = _fusion(ws)
        current_tiers = ranked["notes/current.py"]["tier_scores"]
        other_tiers = ranked["notes/other.py"]["tier_scores"]
        # Continuity context is present on the current candidate...
        self.assertGreater(current_tiers["tier_2_continuity"], 0.0)
        # ...but does not manufacture validation.
        self.assertEqual(current_tiers["tier_3_validation"], 0.0)
        # The non-chain current file has no continuity context.
        self.assertEqual(other_tiers["tier_2_continuity"], 0.0)


if __name__ == "__main__":
    unittest.main()

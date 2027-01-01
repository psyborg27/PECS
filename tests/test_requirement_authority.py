"""Requirement identity authority is distinct from discovery evidence."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pecs_query.evidence_contract import query_requirement_authority


def _locality():
    return {
        "PECS_ID:app.correlator": {
            "file": "app/correlator.py", "class": "Correlator", "method": "",
            "symbols": [{"name": "Correlator"}, {"name": "Correlator.build_index"}],
        },
        "PECS_ID:app.runtime": {
            "file": "app/runtime.py", "class": "Runtime", "method": "",
            "symbols": [{"name": "Runtime"}],
        },
        "PECS_ID:app.cloud_storage_utils": {
            "file": "app/cloud_storage_utils.py", "class": "CloudStore", "method": "",
            "symbols": [{"name": "CloudStore"}],
        },
        "PECS_ID:app.payload_util": {"file": "app/payload_util.py", "class": "", "method": "", "symbols": []},
        "PECS_ID:app.text_util": {"file": "app/text_util.py", "class": "", "method": "", "symbols": []},
        "PECS_ID:app.image_util": {"file": "app/image_util.py", "class": "", "method": "", "symbols": []},
    }


class RequirementAuthorityTests(unittest.TestCase):
    def test_1_explicit_file_is_identity(self):
        authority = query_requirement_authority("app/correlator.py", _locality())
        identities = [i for i in authority.values() if i["kind"] == "identity"]
        self.assertTrue(identities)
        self.assertTrue(any(i["reason"] == "explicit_file" for i in identities))

    def test_explicit_file_does_not_discard_other_discovery_terms(self):
        authority = query_requirement_authority("app/correlator.py cloud", _locality())
        self.assertEqual(authority["app/correlator.py"]["kind"], "identity")
        self.assertEqual(authority["cloud"]["kind"], "supporting")
        self.assertEqual(authority["cloud"]["alternatives"], ["app/cloud_storage_utils.py"])

    def test_2_bare_indexed_identifier_is_discovery(self):
        authority = query_requirement_authority("Correlator", _locality())
        self.assertEqual(authority.get("correlator", {}).get("kind"), "supporting")
        self.assertEqual(authority["correlator"]["reason"], "indexed_identifier")

    def test_3_structural_edge_support_does_not_promote_discovery(self):
        adjacency = {frozenset(("app/cloud_storage_utils.py", "app/correlator.py"))}
        edge = {"edge_id": "e1", "type": "method_call", "source_file": "app/cloud_storage_utils.py",
                "target_file": "app/correlator.py", "confidence": 0.9, "verified": True}
        authority = query_requirement_authority(
            "Correlator.build_index cloud", _locality(),
            structural_adjacency=adjacency, structural_evidence=[edge])
        self.assertEqual(authority["correlator.build_index"]["kind"], "identity")
        self.assertEqual(authority["cloud"]["kind"], "supporting")
        self.assertEqual(authority["cloud"]["coverage_type"], "discovery")
        self.assertEqual(authority["cloud"]["structural_support"][0]["edges"], [edge])

    def test_3b_without_structural_evidence_concept_stays_supporting(self):
        authority = query_requirement_authority("Correlator cloud", _locality())
        self.assertEqual(authority["cloud"]["kind"], "supporting")

    def test_4_file_stem_overlap_without_evidence_is_supporting(self):
        authority = query_requirement_authority("cloud", _locality())
        self.assertEqual(authority["cloud"]["kind"], "supporting")
        self.assertEqual(authority["cloud"]["reason"], "lexical_word_overlap")

    def test_4b_classification_is_not_keyword_based(self):
        authority = query_requirement_authority("CloudStore cloud", _locality())
        self.assertEqual(authority["cloudstore"]["kind"], "identity")
        self.assertEqual(authority["cloud"]["kind"], "supporting")

    def test_5_supporting_concept_may_resolve_to_many_files(self):
        authority = query_requirement_authority("util", _locality())
        self.assertEqual(authority["util"]["kind"], "supporting")
        self.assertGreater(len(authority["util"]["alternatives"]), 1)

    def test_5b_provenance_and_alternatives_are_preserved(self):
        authority = query_requirement_authority("Correlator", _locality())
        info = authority["correlator"]
        self.assertIn("alternatives", info)
        self.assertIn("reason", info)
        self.assertIn("app/correlator.py", info["alternatives"])

    def test_9_generic_vocabulary_has_no_authoritative_requirement(self):
        authority = query_requirement_authority("kubernetes cluster gpu regions", _locality())
        self.assertFalse([i for i in authority.values() if i["kind"] == "identity"])

    def test_10_indexed_phrase_is_discovery(self):
        authority = query_requirement_authority("CloudStore Util", _locality())
        phrases = [k for k in authority if " " in k]
        if phrases:
            self.assertEqual(authority[phrases[0]]["kind"], "supporting")


def _notes_locality():
    """Two files exposing the same concrete identity (competing owners)."""
    return {
        "PECS_ID:notes": {"file": "notes.py", "class": "NotesWindow", "method": "",
                          "symbols": [{"name": "NotesWindow"}]},
        "PECS_ID:old_notes": {"file": "old_notes.py", "class": "NotesWindow", "method": "",
                              "symbols": [{"name": "NotesWindow"}]},
    }


class DuplicateOwnerClassificationTests(unittest.TestCase):
    def test_bare_duplicate_name_does_not_become_identity(self):
        authority = query_requirement_authority("notes", _notes_locality())
        self.assertEqual(authority["notes"]["kind"], "supporting")
        self.assertEqual(authority["notes"]["alternatives"], ["notes.py", "old_notes.py"])

    def test_explicit_duplicate_symbol_retains_all_owners(self):
        authority = query_requirement_authority("NotesWindow", _notes_locality())
        self.assertEqual(authority["noteswindow"]["kind"], "identity")
        self.assertEqual(authority["noteswindow"]["alternatives"], ["notes.py", "old_notes.py"])


class AuthoritativeCoverageTests(unittest.TestCase):
    def _coverage(self, query, locality, topology, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        pecs = root / ".pecs"
        pecs.mkdir(parents=True)
        (pecs / "locality_index.json").write_text(json.dumps(locality), encoding="utf-8")
        (pecs / "topology_compact.json").write_text(json.dumps(topology), encoding="utf-8")
        from integrations.pecs_context_validation import ContextValidityChecker
        checker = ContextValidityChecker(root, query=query)
        return checker._check_coverage({"runtime_targets": [{"file": f} for f in files]})

    def test_supporting_never_creates_a_coverage_obligation(self):
        result = self._coverage("Correlator cloud", _locality(), {"edges": []}, ["app/correlator.py"])
        self.assertEqual(result.evidence["missing_requirements"], [])
        self.assertIn("cloud", result.evidence["supporting_concepts"])
        self.assertEqual(result.evidence["explicit_identity_requirements"], [])
        self.assertIn("cloud", result.evidence["discovery_requirements"])
        self.assertNotEqual(result.outcome.value, "pass")

    def test_missing_identity_fails_coverage(self):
        result = self._coverage("Correlator.build_index", _locality(), {"edges": []}, ["app/payload_util.py"])
        self.assertIn("correlator.build_index", result.evidence["missing_requirements"])
        self.assertNotEqual(result.outcome.value, "pass")

    def test_generic_vocabulary_is_not_authoritative(self):
        result = self._coverage("cloud util", _locality(), {"edges": []}, ["app/payload_util.py"])
        self.assertEqual(result.evidence["authoritative_requirements"], {})
        self.assertNotEqual(result.outcome.value, "pass")

    def test_competing_owners_without_independent_authority_are_inconclusive(self):
        result = self._coverage("NotesWindow", _notes_locality(), {"edges": []}, ["notes.py"])
        self.assertIn("noteswindow", result.evidence["ambiguous_requirements"])
        self.assertNotEqual(result.outcome.value, "pass")

    def test_owner_to_owner_edge_does_not_disambiguate(self):
        topology = {"edges": [{"from": "PECS_ID:notes", "to": "PECS_ID:old_notes", "type": "ownership"}]}
        result = self._coverage("NotesWindow", _notes_locality(), topology, ["notes.py"])
        self.assertIn("noteswindow", result.evidence["ambiguous_requirements"])
        self.assertNotEqual(result.outcome.value, "pass")

    def test_specific_indexed_identity_disambiguates_owners(self):
        locality = _locality()
        locality["PECS_ID:app.other_correlator"] = {
            "file": "app/other_correlator.py", "class": "PayloadStore", "symbols": []}
        result = self._coverage("Correlator.build_index", locality, {"edges": []},
                                ["app/correlator.py", "app/other_correlator.py"])
        self.assertNotIn("correlator.build_index", result.evidence["ambiguous_requirements"])

    def test_structural_anchor_to_another_grounded_identity_disambiguates(self):
        locality = _locality()
        # Same duplicate identity on both correlator files -> no specificity.
        locality["PECS_ID:app.other_correlator"] = {
            "file": "app/other_correlator.py", "class": "Correlator",
            "symbols": [{"name": "Correlator.build_index", "kind": "method"}]}
        topology = {"edges": [
            {"from": "PECS_ID:app.correlator", "to": "PECS_ID:app.cloud_storage_utils",
             "type": "method_call"}]}
        result = self._coverage("CloudStore Correlator.build_index", locality, topology,
                                ["app/correlator.py", "app/other_correlator.py",
                                 "app/cloud_storage_utils.py"])
        self.assertNotIn("correlator.build_index", result.evidence["ambiguous_requirements"])


if __name__ == "__main__":
    unittest.main()

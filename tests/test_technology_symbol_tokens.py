"""Regression coverage for CamelCase technology tokens used as discovery terms.

CamelCase tokens remain eligible for exact source lookup, but only a resolved
indexed code identity is a hard symbol obligation. Unresolved terms such as
``OpenCV`` must not invalidate every otherwise relevant candidate.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pecs_query.evidence_contract import (
    explicit_symbols,
    query_requirement_authority,
)

SOURCE = (
    "class NotesModuleWindow:\n"
    "    def send_to_notes_payload(self):\n"
    "        return 'sent'\n"
)

AUTOTOC_QUERY = (
    "notes send to note annotation manager OpenCV CAMLT v5 wireframe "
    "whitespace detector fallback dispatch workflow controller"
)


def _locality() -> dict:
    return {
        "PECS_ID:notes_module.NotesModuleWindow.send_to_notes_payload": {
            "file": "notes_module.py",
            "class": "NotesModuleWindow",
            "method": "send_to_notes_payload",
        }
    }


class TechnologyTokenBehaviour(unittest.TestCase):
    def test_camelcase_technology_name_remains_a_discovery_term(self):
        # Shape can aid exact lookup; it does not establish user intent.
        self.assertIn("OpenCV", explicit_symbols(AUTOTOC_QUERY))

    def test_technology_name_is_only_supporting_authority_not_identity(self):
        # Requirement authority never promotes it to an identity requirement.
        # With a minimal index the term may not even resolve; either way it must
        # never appear as ``identity``.
        authority = query_requirement_authority(AUTOTOC_QUERY, _locality())
        opencv = authority.get("opencv")
        if opencv is not None:
            self.assertEqual(opencv["kind"], "supporting")
            self.assertFalse(opencv["explicit_identity"])
        identity = [k for k, v in authority.items() if v["kind"] == "identity"]
        self.assertNotIn("opencv", identity)

    def test_identity_requirements_are_empty_for_pure_discovery_query(self):
        authority = query_requirement_authority(AUTOTOC_QUERY, _locality())
        identity = [k for k, v in authority.items() if v["kind"] == "identity"]
        self.assertEqual(identity, [])

    def test_technology_term_does_not_fail_symbol_correspondence(self):
        from integrations.pecs_context_validation import ContextValidityChecker

        root = Path(tempfile.mkdtemp(prefix="pecs-techsym-"))
        (root / "notes_module.py").write_text(SOURCE, encoding="utf-8")
        pecs = root / ".pecs"
        (pecs / "continuity").mkdir(parents=True)
        (pecs / "locality_index.json").write_text(
            '{"PECS_ID:notes_module.NotesModuleWindow.send_to_notes_payload":'
            '{"file":"notes_module.py","class":"NotesModuleWindow",'
            '"method":"send_to_notes_payload"}}',
            encoding="utf-8",
        )
        (pecs / "topology_compact.json").write_text(
            '{"entrypoints":[],"edges":[],"workspace_metadata":{}}', encoding="utf-8"
        )
        checker = ContextValidityChecker(root, query=AUTOTOC_QUERY)
        projection = {
            "runtime_targets": [{
                "file": "notes_module.py",
                "node_id": "PECS_ID:notes_module.NotesModuleWindow.send_to_notes_payload",
                "probable_class": "NotesModuleWindow",
                "probable_method": "send_to_notes_payload",
            }]
        }
        states = checker.classify_targets(projection)
        self.assertEqual(
            states[0]["checks"]["symbol_correspondence"], "pass",
        )


class SymbolObligationConsistencyTests(unittest.TestCase):
    """Regression coverage for the resolved-identity symbol-check fix.

    ``_per_target_check_outcomes`` builds its obligation from
    ``explicit_symbols(query)``, which is a *shape* test (underscore,
    camel-case, or dotted).  ``query_requirement_authority`` -- the authority
    the same checker already computes in ``__init__`` -- separately decides
    whether a token actually resolved to an indexed code identity.

    Historically, the two disagreed for every token that is code-shaped but is not an indexed
    identity:

    * ``detect_bands`` (a real indexed symbol) -> ``kind=identity`` /
      ``reason=explicit_symbol``.
    * ``OpenCV``, ``CommandCode``, ``object_ids`` -> no identity authority at
      all (they never resolve against the index).

    The old shape-only obligation ignored that distinction, so a camel-shaped technology
    or tool name becomes a required symbol on every candidate, and
    ``symbol_correspondence`` failed all of them. The regression below verifies
    that it no longer does so.
    """

    def test_real_symbol_becomes_identity_requirement(self):
        locality = {
            **_locality(),
            "PECS_ID:pdf_band_detector_v5_integration.detect_bands": {
                "file": "pdf_band_detector_v5_integration.py",
                "class": "",
                "method": "detect_bands",
            },
        }
        authority = query_requirement_authority("detect_bands", locality)
        self.assertEqual(authority["detect_bands"]["kind"], "identity")
        self.assertEqual(authority["detect_bands"]["reason"], "explicit_symbol")

    def test_code_shaped_non_symbol_has_no_identity_authority(self):
        for query, token in (
            ("the OpenCV table detector", "opencv"),
            ("CommandCode and object_ids", "commandcode"),
            ("CommandCode and object_ids", "objectids"),
        ):
            authority = query_requirement_authority(query, _locality())
            self.assertNotIn(
                token,
                [k for k, v in authority.items() if v["kind"] == "identity"],
                f"{token} must not be an identity requirement",
            )

    def test_unresolved_camelcase_token_is_not_a_hard_obligation(self):
        """The precise inconsistency: shaped token vs resolved identity."""
        query = "the OpenCV table detector"
        self.assertIn("OpenCV", explicit_symbols(query))
        authority = query_requirement_authority(query, _locality())
        identity = [k for k, v in authority.items() if v["kind"] == "identity"]
        self.assertEqual(identity, [])
        # The token has search shape but no resolved symbol authority.
        self.assertTrue(explicit_symbols(query) and not identity)


if __name__ == "__main__":
    unittest.main()

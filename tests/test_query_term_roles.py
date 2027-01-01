import unittest
import hashlib
import tempfile
from pathlib import Path

from pecs_query.query_parser import QueryParser, query_term_roles
from pecs_query.evidence_contract import (
    current_callable_source_calls,
    query_term_groups,
)


class QueryTermRoleTests(unittest.TestCase):
    def test_identifier_word_split_preserves_joined_acronym_tokens(self):
        from pecs_query.evidence_contract import words

        self.assertEqual(words("PDFViewer"), {"pdfviewer"})
        self.assertTrue({
            "pdf", "viewer", "pdfviewer",
        }.issubset(words("PDFViewer", split_acronym_titlecase=True)))
        self.assertEqual(words("HighlightNavigationRail"), {
            "highlight", "navigation", "rail",
        })
        self.assertEqual(words("OpenCV"), {"open", "cv"})

    def test_function_action_and_feature_concept_are_separated_from_module_noise(self):
        parsed = QueryParser.parse(
            "In the Notes module, find the function that adds an annotation."
        )
        self.assertEqual(query_term_roles(parsed.terms), {
            "concepts": ["annotation"],
            "actions": ["add"],
            "context_terms": [],
            "functional_subjects": ["annotation"],
            "negative_existence": False,
            "negated_subjects": [],
            "positive_functional_subjects": ["annotation"],
            "requires_functional_grounding": True,
        })

    def test_ownership_lookup_implementation_word_is_not_an_app_action(self):
        from pecs_query.query_parser import (
            query_requests_callable_locality,
            query_requests_component_ownership,
        )

        for query in (
            "Where is the PDF viewer implemented?",
            "Find where the PDF viewer is implemented",
            "Locate the PDF viewer implementation",
        ):
            parsed = QueryParser.parse(query)
            roles = query_term_roles(parsed.terms, raw_query=query)
            self.assertTrue(query_requests_component_ownership(query))
            self.assertNotIn("implement", roles["actions"])
            self.assertFalse(query_requests_callable_locality(query))
            self.assertIn("viewer", roles["positive_functional_subjects"])

    def test_imperative_implementation_request_keeps_implement_action(self):
        from pecs_query.query_parser import query_requests_component_ownership

        query = "Implement the PDF viewer feature"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertFalse(query_requests_component_ownership(query))
        self.assertIn("implement", roles["actions"])
        self.assertTrue(roles["requires_functional_grounding"])

    def test_action_inflection_is_normalized_without_synonym_inference(self):
        parsed = QueryParser.parse("The annotation was added to Notes")
        roles = query_term_roles(parsed.terms)
        self.assertIn("add", roles["actions"])
        self.assertIn("annotation", roles["concepts"])
        self.assertNotIn("create", roles["actions"])

    def test_paste_and_insert_are_actions_and_selected_object_is_not_select_action(self):
        from pecs_query.evidence_contract import query_functional_action_groups

        for query, expected in (
            ("paste a selected annotation into a note", "paste"),
            ("insert a selected annotation into a note", "insert"),
            ("Where is the annotation inserted into Notes?", "insert"),
        ):
            parsed = QueryParser.parse(query)
            roles = query_term_roles(parsed.terms, raw_query=query)
            self.assertIn(expected, roles["actions"])
            self.assertNotIn("select", roles["actions"])
            self.assertNotIn("select", roles["concepts"])
            self.assertNotIn("select", roles["positive_functional_subjects"])
            self.assertIn("annotation", roles["positive_functional_subjects"])
            self.assertIn(expected, {
                label for label, _aliases in query_functional_action_groups(
                    parsed.terms, raw_query=query,
                )
            })

        actual_selection = "We selected an annotation for the Notes canvas."
        parsed = QueryParser.parse(actual_selection)
        roles = query_term_roles(parsed.terms, raw_query=actual_selection)
        self.assertIn("select", roles["actions"])

    def test_validator_and_sanitizer_forms_map_to_their_callable_actions(self):
        from pecs_query.evidence_contract import (
            callable_evidence_terms,
            query_functional_action_groups,
        )
        from pecs_query.query_parser import query_requests_callable_locality

        query = "Locate the sequence validator and page-token sanitizer"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)

        self.assertIn("validate", roles["actions"])
        self.assertIn("sanitize", roles["actions"])
        self.assertTrue(query_requests_callable_locality(query))
        self.assertEqual(
            {label for label, _aliases in query_functional_action_groups(
                parsed.terms, raw_query=query,
            )},
            {"validate", "sanitize"},
        )

        validator_terms, _ = callable_evidence_terms({
            "symbol_name": "_validate_page_sequence",
            "probable_method": "_validate_page_sequence",
        })
        sanitizer_terms, _ = callable_evidence_terms({
            "symbol_name": "_sanitize_page_token",
            "probable_method": "_sanitize_page_token",
        })
        action_groups = dict(query_functional_action_groups(
            parsed.terms, raw_query=query,
        ))
        self.assertTrue(action_groups["validate"].intersection(validator_terms))
        self.assertTrue(action_groups["sanitize"].intersection(sanitizer_terms))

    def test_complete_inflections_are_recognized_as_an_action(self):
        parsed = QueryParser.parse("Completes the pending task")
        self.assertEqual(parsed.terms[0], "complete")
        self.assertIn("complete", query_term_roles(parsed.terms)["actions"])

    def test_enqueue_is_an_explicit_action_without_synonym_expansion(self):
        parsed = QueryParser.parse("enqueue the OCR job")
        roles = query_term_roles(parsed.terms)
        self.assertIn("enqueue", roles["actions"])
        self.assertNotIn("add", roles["actions"])

    def test_current_callable_source_calls_require_matching_hash_and_skip_nested_functions(self):
        source = (
            "class WorkspaceMode:\n"
            "    def start(self, queue):\n"
            "        queue.enqueue('ocr')\n"
            "        def deferred():\n"
            "            queue.consume()\n"
            "        return deferred\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            path = root / "workspace.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            candidate = {
                "node_id": "candidate-start",
                "probable_method": "start",
                "source_pointer": {
                    "workspace_root": str(root),
                    "file": "workspace.py",
                    "line_range": {"start": 2, "end": 6},
                    "source_sha256": digest,
                },
            }
            calls = current_callable_source_calls(candidate)
            self.assertIn("enqueue", calls)
            self.assertNotIn("consume", calls)
            candidate["source_pointer"]["source_sha256"] = "0" * 64
            self.assertEqual(current_callable_source_calls(candidate), set())

    def test_action_nominals_alias_callable_words_without_becoming_actions(self):
        parsed = QueryParser.parse("The extraction is broken")
        roles = query_term_roles(parsed.terms)
        groups = dict(query_term_groups(parsed.terms))
        self.assertIn("extraction", groups)
        self.assertEqual(groups["extraction"], {"extraction", "extract"})
        self.assertNotIn("extract", roles["actions"])
        self.assertIn("extraction", roles["positive_functional_subjects"])

    def test_acronym_compound_stays_atomic_but_natural_pdf_viewer_stays_compositional(self):
        from pecs_query.evidence_contract import query_term_groups

        paddle_groups = dict(query_term_groups(
            QueryParser.parse("PaddleOCR").terms,
            atomic_acronym_compounds=True,
        ))
        self.assertEqual(paddle_groups["paddleocr"], {"paddleocr"})
        opencv_groups = dict(query_term_groups(
            QueryParser.parse("OpenCV").terms,
            atomic_acronym_compounds=True,
        ))
        self.assertEqual(opencv_groups["opencv"], {"opencv"})

        natural_groups = dict(query_term_groups(QueryParser.parse("PDF viewer").terms))
        self.assertEqual(natural_groups["pdf"], {"pdf"})
        self.assertEqual(natural_groups["viewer"], {"viewer"})

        identifier_groups = dict(
            query_term_groups(QueryParser.parse("HighlightNavigationRail").terms)
        )
        self.assertIn("highlight", identifier_groups["highlightnavigationrail"])
        self.assertIn("navigation", identifier_groups["highlightnavigationrail"])
        self.assertIn("rail", identifier_groups["highlightnavigationrail"])

    def test_live_workspace_and_operating_system_phrases_are_context_only(self):
        query = (
            "PaddleOCR OCR processing pipeline main OCR and live workspace OCR on Windows"
        )
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertTrue({"live", "workspace", "windows"}.issubset(
            set(roles["context_terms"])
        ))
        self.assertFalse({"live", "workspace", "windows"}.intersection(
            roles["positive_functional_subjects"]
        ))
        self.assertTrue({"paddleocr", "ocr"}.issubset(
            set(roles["positive_functional_subjects"])
        ))

    def test_negated_nonexistent_action_nominal_stays_negated_subject(self):
        query = "The graphical table extraction does not exist"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertTrue(roles["negative_existence"])
        self.assertIn("extraction", roles["negated_subjects"])
        self.assertEqual(roles["actions"], [])
        self.assertEqual(roles["positive_functional_subjects"], [])

    def test_scope_and_source_lookup_are_context_only_in_query_phrases(self):
        query = (
            "Find the source for an imaginary unicorn telemetry pipeline "
            "that does not exist anywhere in this workspace"
        )
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertEqual(set(roles["context_terms"]), {"source", "workspace", "exist", "anywhere"})
        self.assertTrue({"unicorn", "telemetry", "pipeline"}.issubset(
            set(roles["functional_subjects"])
        ))
        self.assertTrue(roles["negative_existence"])
        self.assertTrue({"unicorn", "telemetry", "pipeline"}.issubset(
            set(roles["negated_subjects"])
        ))
        self.assertEqual(roles["positive_functional_subjects"], [])
        self.assertFalse(roles["requires_functional_grounding"])

    def test_negative_existence_does_not_suppress_requested_action(self):
        query = "The annotation feature does not exist, so implement annotation support"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertTrue(roles["negative_existence"])
        self.assertIn("annotation", roles["negated_subjects"])
        self.assertIn("implement", roles["actions"])
        self.assertTrue(roles["requires_functional_grounding"])

    def test_nonexistence_of_behavior_is_not_negative_existence(self):
        query = "The annotation does not work in the Notes module"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertFalse(roles["negative_existence"])
        self.assertEqual(roles["negated_subjects"], [])

    def test_core_source_and_workspace_terms_are_preserved_outside_scope_phrases(self):
        query = "Build the workspace source pipeline for telemetry ingestion"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertEqual(roles["context_terms"], [])
        self.assertTrue({"workspace", "source", "pipeline"}.issubset(
            set(roles["functional_subjects"])
        ))

    def test_page_correction_actions_are_grounded_but_comparison_is_not_an_action(self):
        from pecs_query.evidence_contract import query_functional_action_groups

        query = (
            "Which code path corrects a misread page number by comparing it "
            "with the preceding Arabic-number sequence?"
        )
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertEqual(roles["actions"], ["correct"])
        self.assertIn("comparing", roles["concepts"])
        self.assertTrue({"page", "number", "sequence"}.issubset(
            set(roles["positive_functional_subjects"])
        ))
        groups = dict(query_functional_action_groups(parsed.terms, raw_query=query))
        self.assertIn("correct", groups)
        self.assertIn("contextual page correction", groups)
        self.assertIn("comparing", roles["concepts"])
        self.assertNotIn("comparing", roles["actions"])

    def test_printed_to_physical_page_mapping_intent_is_contextual(self):
        from pecs_query.evidence_contract import query_functional_action_groups

        query = (
            "In Beta 2 table-of-contents correction, where does the user map "
            "printed page values to physical PDF pages, and which method returns "
            "the selected mappings?"
        )
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        groups = dict(query_functional_action_groups(parsed.terms, raw_query=query))
        self.assertIn("map", roles["actions"])
        self.assertIn("printed-to-physical page mapping", groups)
        self.assertIn("return selected page mappings", groups)
        self.assertIn("copy", groups["printed-to-physical page mapping"])
        self.assertIn("get", groups["return selected page mappings"])

        for unrelated in (
            "Map the page widget to the main window.",
            "Return the selected rows from the table.",
        ):
            with self.subTest(query=unrelated):
                other = QueryParser.parse(unrelated)
                other_roles = query_term_roles(other.terms, raw_query=unrelated)
                other_groups = dict(query_functional_action_groups(
                    other.terms, raw_query=unrelated,
                ))
                self.assertNotIn("map", other_roles["actions"])
                self.assertNotIn("printed-to-physical page mapping", other_groups)
                self.assertNotIn("return selected page mappings", other_groups)

    def test_comparison_and_extraction_only_do_not_request_page_correction(self):
        from pecs_query.evidence_contract import query_functional_action_groups

        for query in (
            "Compare the page number with the preceding sequence.",
            "Extract page numbers from the table of contents.",
            "Correct the page number without using a previous sequence.",
            "Correct an unrelated invoice amount using the prior total.",
        ):
            with self.subTest(query=query):
                parsed = QueryParser.parse(query)
                actions = dict(query_functional_action_groups(
                    parsed.terms, raw_query=query,
                ))
                self.assertNotIn("contextual page correction", actions)

    def test_functional_scan_action_is_separate_from_source_scope(self):
        query = "Scan source files in the workspace for OCR tables"
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertIn("scan", roles["actions"])
        self.assertIn("source", roles["functional_subjects"])
        self.assertIn("workspace", roles["context_terms"])

    def test_notes_module_scope_does_not_replace_annotation_subject(self):
        query = "In the Notes module, find the function that adds an annotation."
        parsed = QueryParser.parse(query)
        roles = query_term_roles(parsed.terms, raw_query=query)
        self.assertIn("notes", roles["context_terms"])
        self.assertEqual(roles["functional_subjects"], ["annotation"])
        self.assertEqual(roles["actions"], ["add"])


if __name__ == "__main__":
    unittest.main()

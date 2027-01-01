from __future__ import annotations

import ast
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pecs_query.behavior_grounding import (
    CurrentSourceBehaviorRequestCache,
    behavior_terms,
    contextual_page_transform_candidate,
    contextual_page_transform_evidence,
    current_source_callable_behavior,
    query_behavior,
    supported_behavior,
)
from pecs_query.evidence_contract import callable_evidence_terms, words


class BehaviorGroundingTests(unittest.TestCase):
    def test_request_cache_matches_legacy_facts_and_keeps_file_wide_call_evidence(self):
        source = (
            "def normalize_page(value, previous_pages):\n"
            "    return f'{previous_pages[-1] + 1}-{value}'\n\n"
            "def route_page(value):\n"
            "    return normalize_page(value, [1, 2])\n\n"
            + "\n".join(f"normalize_page({index}, [])" for index in range(10))
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            nodes = [node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)]
            cache = CurrentSourceBehaviorRequestCache()
            for node in nodes:
                candidate = {
                    "file": path.name, "probable_method": node.name,
                    "line_range": {"start": node.lineno, "end": node.end_lineno},
                    "source_sha256": digest,
                }
                self.assertEqual(
                    current_source_callable_behavior(candidate, root, cache),
                    current_source_callable_behavior(candidate, root),
                )
            call_candidate = {
                "file": path.name, "probable_method": "normalize_page",
                "line_range": {"start": nodes[0].lineno, "end": nodes[0].end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(call_candidate, root, cache)
            self.assertEqual(facts["source_observed_call_count"], 11)
            self.assertEqual(len(facts["source_observed_call_lines"]), 8)

    def test_request_cache_parses_one_snapshot_and_rejects_stale_hash_after_edit(self):
        source = (
            "def first_page(value, previous_pages):\n"
            "    return previous_pages[-1] + value\n\n"
            "def second_page(value, previous_pages):\n"
            "    return previous_pages[-1] - value\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            nodes = [node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)]
            candidates = [
                {
                    "file": path.name, "probable_method": node.name,
                    "line_range": {"start": node.lineno, "end": node.end_lineno},
                    "source_sha256": digest,
                }
                for node in nodes
            ]
            cache = CurrentSourceBehaviorRequestCache()
            with patch("pecs_query.behavior_grounding.ast.parse", wraps=ast.parse) as parse:
                for candidate in candidates:
                    self.assertTrue(current_source_callable_behavior(candidate, root, cache))
                self.assertEqual(parse.call_count, 1)

            path.write_text(source + "\n# current revision changed\n", encoding="utf-8")
            self.assertEqual(current_source_callable_behavior(candidates[0], root, cache), {})
            fresh_digest = hashlib.sha256(path.read_bytes()).hexdigest()
            candidates[0]["source_sha256"] = fresh_digest
            candidates[0]["line_range"] = {
                "start": nodes[0].lineno, "end": nodes[0].end_lineno,
            }
            self.assertTrue(current_source_callable_behavior(candidates[0], root, cache))

    def test_request_cache_evicts_old_file_snapshots_at_file_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidates = []
            for name in ("first", "second"):
                path = root / f"{name}.py"
                source = f"def {name}(value):\n    return value + 1\n"
                path.write_text(source, encoding="utf-8")
                node = ast.parse(source).body[0]
                candidates.append({
                    "file": path.name, "probable_method": name,
                    "line_range": {"start": node.lineno, "end": node.end_lineno},
                    "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                })
            cache = CurrentSourceBehaviorRequestCache(max_files=1)
            with patch("pecs_query.behavior_grounding.ast.parse", wraps=ast.parse) as parse:
                for candidate in (candidates[0], candidates[1], candidates[0]):
                    self.assertTrue(current_source_callable_behavior(candidate, root, cache))
                self.assertEqual(parse.call_count, 3)
            self.assertEqual(len(cache._entries), 1)

    def test_mapped_pdf_page_navigation_is_a_toc_mapping_operation(self):
        query = "Where does clicking a TOC entry read its mapped PDF page and navigate to that page?"
        requirements, _ = query_behavior(query)
        self.assertEqual(set(requirements), {"navigate to mapped TOC pages"})
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_get_pdf_page_count")]), [],
        )
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_on_toc_entry_clicked mapped_item show_page")]),
            ["navigate to mapped TOC pages"],
        )

    def test_page_mapping_application_and_navigation_require_contextual_source_support(self):
        query = (
            "In Beta 2, where does the manual table-of-contents page-mapping "
            "workflow write selected physical PDF page numbers back to TOC "
            "entries, and how does the UI navigate to those mapped pages?"
        )
        requirements, _ = query_behavior(query)
        self.assertEqual(
            set(requirements),
            {
                "apply page mapping to TOC entries",
                "navigate to mapped TOC pages",
            },
        )
        apply_source = behavior_terms(
            "dialog = ManualPageMappingDialog(); mapping = dialog.get_mapping(); "
            "for entry, mapped in zip(entries, mapping): "
            "entry['mapped_page'] = mapped; self.mapping_completed = True; "
            "self.map_button.setEnabled(True)"
        )
        navigation_source = behavior_terms(
            "indexes = self.toc_table.selectedIndexes(); "
            "entry = entries[row]; mapped_page = entry.get('mapped_page'); "
            "self.show_page(mapped_page - 1)"
        )
        generic_acceptance = behavior_terms(
            "def accept_entry(serial, description, page_text): "
            "return {'status': 'complete'}"
        )
        self.assertEqual(
            supported_behavior(requirements, [apply_source]),
            ["apply page mapping to TOC entries"],
        )
        generic_page_mapping = behavior_terms(
            "mapping = self._on_physical_page_mapping(page); "
            "for entry, mapped in zip(entries, mapping): entry['mapped_page'] = mapped"
        )
        self.assertEqual(
            supported_behavior(requirements, [generic_page_mapping]), []
        )
        self.assertEqual(
            supported_behavior(requirements, [navigation_source]),
            ["navigate to mapped TOC pages"],
        )
        self.assertEqual(supported_behavior(requirements, [generic_acceptance]), [])

    def test_return_mapping_request_is_independent_but_toc_anchored(self):
        query = (
            "Which callable returns the selected mappings from the TOC "
            "page mapping dialog?"
        )
        requirements, _ = query_behavior(query)
        self.assertEqual(set(requirements), {"return selected page mappings"})
        self.assertEqual(
            supported_behavior(requirements, [set().union(*callable_evidence_terms({
                "probable_class": "ManualPageMappingDialog",
                "probable_method": "get_mapping",
            }))]),
            ["return selected page mappings"],
        )
        self.assertEqual(
            supported_behavior(requirements, [set().union(*callable_evidence_terms({
                "probable_class": "ColumnAssignmentDialog",
                "probable_method": "get_mapping",
            }))]),
            [],
        )
        for unrelated in (
            "Which UI helper returns the selected rows from the table?",
            "Which PDF callable returns the selected page?",
            "Which callable selects the TOC page mapping dialog?",
        ):
            with self.subTest(query=unrelated):
                other, _ = query_behavior(unrelated)
                self.assertNotIn("return selected page mappings", other)

    def test_page_value_mapping_and_returned_mapping_require_contextual_objects(self):
        query = (
            "In Beta 2 table-of-contents correction, where does the user map "
            "printed page values to physical PDF pages, and which method returns "
            "the selected mappings?"
        )
        requirements, _ = query_behavior(query)
        self.assertIn("printed page value mapping", requirements)
        self.assertIn("return selected page mappings", requirements)
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_copy_printed_values")]),
            ["printed page value mapping"],
        )
        self.assertEqual(
            supported_behavior(requirements, [set().union(*callable_evidence_terms({
                "probable_class": "ManualPageMappingDialog",
                "probable_method": "get_mapping",
            }))]),
            ["return selected page mappings"],
        )
        for unrelated in (
            "_map_selected_bookmarks_to_current_page",
            "_copy_selected_pages",
            "_update_preview",
        ):
            with self.subTest(candidate=unrelated):
                self.assertEqual(
                    supported_behavior(requirements, [behavior_terms(unrelated)]),
                    [],
                )

    def test_add_annotation_requires_positive_effect_and_annotation_object(self):
        query = "In the Notes module, find the function that adds an annotation."
        requirements, excluded = query_behavior(query)
        self.assertEqual(excluded, set())
        self.assertIn("add annotation", requirements)
        self.assertEqual(
            supported_behavior(requirements, [words("add_annotation")]),
            ["add annotation"],
        )
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_paste_pending_annotations_at")]),
            [],
        )
        self.assertEqual(
            supported_behavior(requirements, [words("_reject_annotation_drop")]),
            [],
        )
        self.assertEqual(
            supported_behavior(requirements, [words("add_list_style_menu")]),
            [],
        )

    def test_rejection_intent_wins_when_add_is_negated_or_contrastive(self):
        for query in (
            "where do we reject a drop instead of adding an annotation?",
            "do not add an annotation; find the rejection guard",
        ):
            with self.subTest(query=query):
                requirements, _ = query_behavior(query)
                self.assertNotIn("add annotation", requirements)
                self.assertTrue(any(label.startswith("reject annotation") for label in requirements))
                self.assertTrue(
                    supported_behavior(requirements, [words("_reject_annotation_drop")])
                )

    def test_invalid_drop_rejection_query_requires_rejection_route(self):
        query = "Where is dropping an annotation onto an invalid Notes canvas destination rejected?"
        requirements, _ = query_behavior(query)
        self.assertIn("reject annotation drop", requirements)
        self.assertEqual(
            supported_behavior(requirements, [words("_reject_annotation_drop")]),
            ["reject annotation drop"],
        )
        self.assertEqual(
            supported_behavior(requirements, [words("_invalidate_object_layout")]),
            [],
        )
        self.assertEqual(
            supported_behavior(requirements, [words("notes_hyperlink_destination")]),
            [],
        )

    def test_identifier_mentions_of_add_do_not_prove_add_effect(self):
        requirements, _ = query_behavior("add an annotation to Notes")
        self.assertEqual(
            supported_behavior(requirements, [words("cannot_add_annotation")]),
            [],
        )
        self.assertEqual(
            supported_behavior(requirements, [words("validate_add_annotation")]),
            [],
        )

    def test_explicit_paste_annotation_query_requires_annotation_object(self):
        requirements, _ = query_behavior("paste a selected annotation into a note")
        self.assertNotIn("add annotation", requirements)
        self.assertIn("paste annotation", requirements)
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_paste_pending_annotations_at")]),
            ["paste annotation"],
        )
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_paste_pages_at_position")]),
            [],
        )
        self.assertEqual(
            supported_behavior(requirements, [behavior_terms("_paste_mixed_text_selection")]),
            [],
        )

    def test_paste_annotation_operation_does_not_cross_negation_or_task_clause(self):
        for query in (
            "Do not paste pending annotations into Notes.",
            "Paste pages and inspect annotations.",
            "Where is annotation paste rejection validated?",
        ):
            with self.subTest(query=query):
                requirements, _ = query_behavior(query)
                self.assertNotIn("paste annotation", requirements)

    def test_explicit_rejection_query_remains_distinct_from_add(self):
        requirements, _ = query_behavior("Why is an annotation drop rejected in Notes?")
        self.assertNotIn("add annotation", requirements)
        self.assertIn("reject annotation drop", requirements)

    def test_effect_and_object_must_be_supported_by_same_callable_or_call(self):
        requirements, _ = query_behavior("add an annotation to Notes")
        self.assertEqual(
            supported_behavior(
                requirements,
                [words("add_list_style_menu"), words("reject_annotation_drop")],
            ),
            [],
        )


    def test_contextual_transform_prefilter_is_cheap_and_rejects_checks(self):
        query = (
            "Where does page-label normalization use the surrounding sequence?"
        )
        self.assertTrue(contextual_page_transform_candidate(
            query, {"probable_method": "_sanitize_page_token"}, {"page", "sequence"},
        ))
        self.assertTrue(contextual_page_transform_candidate(
            query, {"probable_method": "normalize_page_token"}, {"page"},
        ))
        self.assertFalse(contextual_page_transform_candidate(
            query, {"probable_method": "_validate_page_sequence"}, {"page", "sequence"},
        ))
        self.assertFalse(contextual_page_transform_candidate(
            "Where is a PDF viewer opened?", {"probable_method": "open_viewer"}, {"page"},
        ))

    def test_current_source_distinguishes_contextual_transform_from_check_and_cleanup(self):
        query = (
            "Where does page-label normalization or inference use the surrounding sequence?"
        )
        source = (
            "def transform_page_range(value, preceding_entries):\n"
            "    \"Repair a page range from the previous page sequence.\"\n"
            "    if preceding_entries:\n"
            "        return f'{preceding_entries[-1] + 1}-{value}'\n"
            "    return value\n"
            "\n"
            "def check_page_order(value, previous_entries):\n"
            "    \"Validate the page sequence.\"\n"
            "    return value > previous_entries[-1]\n"
            "\n"
            "def normalize_page_token(value):\n"
            "    \"Normalize punctuation in a page token.\"\n"
            "    return value.strip()\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "sample.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            tree = ast.parse(source)
            candidates = {
                node.name: {
                    "file": "sample.py",
                    "probable_method": node.name,
                    "line_range": {"start": node.lineno, "end": node.end_lineno},
                    "source_sha256": digest,
                }
                for node in tree.body if isinstance(node, ast.FunctionDef)
            }
            transform = current_source_callable_behavior(candidates["transform_page_range"], root)
            check = current_source_callable_behavior(candidates["check_page_order"], root)
            normalize = current_source_callable_behavior(candidates["normalize_page_token"], root)

            evidence = contextual_page_transform_evidence(query, transform)
            self.assertEqual(evidence["effect"], "context_parameter_in_computed_return")
            self.assertIn("operation_terms_are_heuristic", evidence["basis"])
            self.assertEqual(evidence["source_pointer"]["source_sha256"], digest)
            self.assertEqual(evidence["runtime_execution"], "not_established")
            self.assertEqual(contextual_page_transform_evidence(query, check), {})
            self.assertEqual(contextual_page_transform_evidence(query, normalize), {})

    def test_direct_context_dependency_is_reported_with_source_spans(self):
        query = "Where is page label correction inferred from the preceding sequence?"
        source = """def normalize_page_label(page_label, history_rows):
    '''Repair a page label using the prior sequence.'''
    if history_rows:
        return f'{history_rows[-1] + 1}-{page_label}'
    return page_label
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "renamed.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": "renamed.py",
                "probable_method": "normalize_page_label",
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            evidence = contextual_page_transform_evidence(query, facts)
            self.assertEqual(evidence.get("state"), "supported")
            self.assertEqual(evidence["source_context_terms"], ["history"])
            self.assertEqual(evidence["dataflow_spans"], [{
                "dependency_start": 4, "dependency_end": 4,
                "return_start": 4, "return_end": 4,
            }])

    def test_one_local_assignment_requires_context_to_flow_to_return(self):
        query = "Where is page label normalization inferred from the previous sequence?"
        source = """def normalize_page_label(page_label, previous_sequence):
    corrected = infer_page_label(page_label, previous_sequence)
    return corrected
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": "source.py", "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            evidence = contextual_page_transform_evidence(query, facts)
            self.assertEqual(evidence.get("state"), "supported")
            self.assertEqual(evidence["dataflow_spans"], [{
                "dependency_start": 2, "dependency_end": 2,
                "return_start": 3, "return_end": 3,
            }])

    def test_correction_and_comparison_query_grounds_hash_verified_page_transform(self):
        query = (
            "Which Auto-Toc code path corrects a misread page number in an "
            "extracted table of contents by comparing it with the preceding "
            "Arabic-number sequence?"
        )
        source = """def sanitize_page_token(page_val, prev_pages):
    fixes = []
    last_end = None
    for previous in reversed(prev_pages):
        match = parse_page_range(previous)
        if match:
            last_end = int(match.group(2))
            break
    if last_end is not None:
        candidate = last_end + 1
        fixes.append((\"from_previous\", candidate))
    if fixes:
        reason, new_start = fixes[0]
        return f\"{new_start}-{page_val}\", reason
    return page_val, None
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "page_tokens.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": path.name, "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            evidence = contextual_page_transform_evidence(query, facts)
            self.assertEqual(evidence["state"], "supported")
            self.assertEqual(evidence["runtime_execution"], "not_established")
            self.assertEqual(evidence["source_pointer"]["source_sha256"], digest)
            self.assertTrue(evidence["dataflow_spans"])

    def test_comparison_only_extraction_only_and_unrelated_correction_do_not_ground(self):
        source = """def sanitize_page_token(page_val, prev_pages):
    fixes = []
    last_end = previous_page_end(prev_pages)
    if last_end is not None:
        candidate = last_end + 1
        fixes.append((\"from_previous\", candidate))
    if fixes:
        reason, new_start = fixes[0]
        return f\"{new_start}-{page_val}\", reason
    return page_val, None
"""
        queries = (
            "Compare the page number with the preceding sequence.",
            "Extract page numbers from a table of contents.",
            "Correct an invoice amount by comparing it with the prior total.",
            "Correct the page number without a preceding sequence.",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "page_tokens.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": path.name, "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            for query in queries:
                with self.subTest(query=query):
                    self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_context_read_and_misleading_prose_do_not_prove_return_dependency(self):
        query = "Where does page-label normalization use the preceding sequence?"
        source = """def normalize_page_token(value, previous_pages):
    '''Normalize a page label using the preceding sequence.'''
    hint = "normalize page label from preceding sequence"
    if previous_pages:
        pass
    return calculate_page_offset(value)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": "source.py", "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_branch_condition_reassignment_and_mutation_remain_unproven(self):
        query = "Where does page-label normalization use the previous sequence?"
        sources = (
            """def normalize_page_label(page_label, previous_sequence):
    corrected = infer_page_label(page_label, previous_sequence)
    if previous_sequence:
        return corrected
    return page_label
""",
            """def normalize_page_label(page_label, previous_sequence):
    corrected = infer_page_label(page_label, previous_sequence)
    if page_label:
        corrected = fallback_page_label(page_label)
    return corrected
""",
            """def normalize_page_label(page_label, previous_sequence):
    previous_sequence.append(page_label)
    return normalize(page_label, previous_sequence)
""",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index, source in enumerate(sources):
                with self.subTest(index=index):
                    path = root / f"source_{index}.py"
                    path.write_text(source, encoding="utf-8")
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    node = ast.parse(source).body[0]
                    candidate = {
                        "file": path.name, "probable_method": node.name,
                        "line_range": {"start": node.lineno, "end": node.end_lineno},
                        "source_sha256": digest,
                    }
                    facts = current_source_callable_behavior(candidate, root)
                    self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_docstring_and_literal_alone_do_not_supply_behavior_terms(self):
        query = "Where does page-label normalization use the previous sequence?"
        source = """def process(value, prior_rows):
    '''Normalize page labels from the preceding sequence.'''
    note = "normalize page range with previous values"
    return build_value(value, prior_rows)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": "source.py", "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_contextual_conditional_expression_is_not_proven_from_predicate(self):
        query = "Where does page-label normalization use the previous sequence?"
        source = """def normalize_page_label(page_label, previous_sequence):
    return page_label.strip() if previous_sequence else page_label.strip()
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": "source.py", "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_literal_list_append_select_unpack_tracks_sequence_derived_page_token(self):
        source = """def sanitize_page_token(page_token, previous_pages):
    match = parse_page_range(page_token)
    end = int(match.group(2))
    fixes = []
    last_end = None
    for previous in reversed(previous_pages):
        parsed_previous = parse_page_range(previous)
        if parsed_previous:
            last_end = int(parsed_previous.group(2))
            break
    if last_end is not None:
        candidate = last_end + 1
        if candidate <= end:
            fixes.append((\"from_previous\", candidate))
    if fixes:
        reason, new_start = fixes[0]
        return f\"{new_start}-{end}\", reason
    return page_token, None
"""
        query_cases = (
            "Normalize page tokens from the Arabic page sequence.",
            "Page token normalization uses the preceding page sequence.",
            "Derive a page label from the preceding Arabic sequence.",
            "Revise the page label using the preceding Arabic-number order.",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "page_tokens.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": path.name, "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertTrue(facts["contextual_value_flow"])
            evidence_spans = facts["contextual_dependency_spans"]
            self.assertEqual(len(evidence_spans), 1)
            self.assertEqual(evidence_spans[0]["dependency_start"], 12)
            self.assertEqual(evidence_spans[0]["return_start"], 17)
            for query in query_cases:
                with self.subTest(query=query):
                    evidence = contextual_page_transform_evidence(query, facts)
                    self.assertEqual(evidence["state"], "supported")
                    self.assertEqual(evidence["runtime_execution"], "not_established")
                    self.assertEqual(evidence["source_pointer"]["source_sha256"], digest)

    def test_literal_list_flow_fails_closed_for_ambiguous_patterns(self):
        query = "Normalize page tokens from the previous page sequence."
        prefix = "def sanitize_page_token(page_token, previous_pages):\n    fixes = []\n"
        accepted_tail = (
            "    candidate = calculate_page_label(page_token, previous_pages)\n"
            "    fixes.append((\"sequence\", candidate))\n"
            "    if fixes:\n"
            "        reason, selected = fixes[INDEX]\n"
            "        return f\"{selected}-{page_token}\", reason\n"
            "    return page_token, None\n"
        )
        sources = {
            "unrelated_append": prefix + (
                "    if previous_pages:\n"
                "        pass\n"
                "    fixes.append((\"unrelated\", calculate_page_label(page_token)))\n"
                "    if fixes:\n"
                "        reason, selected = fixes[0]\n"
                "        return f\"{selected}-{page_token}\", reason\n"
                "    return page_token, None\n"
            ),
            "dynamic_index": prefix + accepted_tail.replace("INDEX", "index"),
            "wrong_index": prefix + accepted_tail.replace("INDEX", "1"),
            "alias_escape": prefix + accepted_tail.replace(
                "    if fixes:\n", "    alias = fixes\n    if alias:\n"
            ).replace("fixes[INDEX]", "alias[0]"),
            "list_mutation": prefix + accepted_tail.replace(
                "    if fixes:\n", "    fixes.extend([])\n    if fixes:\n"
            ),
            "list_escape": prefix + accepted_tail.replace(
                "    if fixes:\n", "    consume(fixes)\n    if fixes:\n"
            ),
            "selected_value_reassigned": prefix + accepted_tail.replace(
                "    if fixes:\n", "    if fixes:\n"
            ).replace(
                "        reason, selected = fixes[INDEX]\n",
                "        reason, selected = fixes[INDEX]\n        selected = fallback(page_token)\n",
            ),
            "nested_scope": prefix + (
                "    def nested():\n"
                "        fixes.append((\"sequence\", calculate_page_label(page_token, previous_pages)))\n"
                "    if fixes:\n"
                "        reason, selected = fixes[0]\n"
                "        return f\"{selected}-{page_token}\", reason\n"
                "    return page_token, None\n"
            ),
            "shadowed_context": """def sanitize_page_token(page_token, previous_pages):
    previous_pages = []
    fixes = []
    candidate = calculate_page_label(page_token, previous_pages)
    fixes.append((\"sequence\", candidate))
    if fixes:
        reason, selected = fixes[0]
        return f\"{selected}-{page_token}\", reason
    return page_token, None
""",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, source in sources.items():
                with self.subTest(name=name):
                    path = root / f"{name}.py"
                    path.write_text(source, encoding="utf-8")
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    node = ast.parse(source).body[0]
                    candidate = {
                        "file": path.name, "probable_method": node.name,
                        "line_range": {"start": node.lineno, "end": node.end_lineno},
                        "source_sha256": digest,
                    }
                    facts = current_source_callable_behavior(candidate, root)
                    self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_contextual_list_fix_does_not_promote_boolean_validator(self):
        source = """def validate_page_sequence(page_token, previous_pages):
    fixes = []
    if previous_pages:
        fixes.append((\"sequence\", compare_page_order(page_token, previous_pages)))
    if fixes:
        reason, is_valid = fixes[0]
        return bool(is_valid), reason
    return True, \"\"
"""
        query = "Normalize page tokens from the previous page sequence."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "validator.py"
            path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            node = ast.parse(source).body[0]
            candidate = {
                "file": path.name, "probable_method": node.name,
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": digest,
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertFalse(facts.get("contextual_value_flow"))
            self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_oversized_source_fails_closed_before_ast_parsing(self):
        query = "Where does page-label normalization use the previous sequence?"
        source = " " * (2 * 1024 * 1024 + 1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "large.py"
            path.write_text(source, encoding="utf-8")
            candidate = {
                "file": "large.py", "probable_method": "normalize_page_label",
                "line_range": {"start": 1, "end": 1},
                "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertEqual(facts, {})
            self.assertEqual(contextual_page_transform_evidence(query, facts), {})

    def test_contextual_transform_requires_current_hash_and_exact_source_span(self):
        query = "Where does page normalization use the previous sequence?"
        source = (
            "def rewrite(value, previous_pages):\n"
            "    \"Fix a page range from prior entries.\"\n"
            "    return f'{previous_pages[-1] + 1}-{value}'\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "source.py"
            path.write_text(source, encoding="utf-8")
            node = ast.parse(source).body[0]
            candidate = {
                "file": "source.py",
                "probable_method": "rewrite",
                "line_range": {"start": node.lineno, "end": node.end_lineno},
                "source_sha256": "0" * 64,
            }
            facts = current_source_callable_behavior(candidate, root)
            self.assertEqual(facts, {})
            self.assertEqual(contextual_page_transform_evidence(query, facts), {})


if __name__ == "__main__":
    unittest.main()

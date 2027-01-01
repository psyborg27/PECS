from __future__ import annotations

import hashlib
import re
import unittest
from unittest.mock import patch

import integrations.conversation_episodes as conversation_episodes
from integrations.conversation_episodes import (
    _acceptance_hits,
    _reaction_attribution,
    _reaction_dimensions,
    _reaction_signals,
    _user_feedback_text,
    build_conversation_episodes,
)
from integrations.conversation_history import build_index, lookup_history


def _index(messages, complete=True):
    entries = []
    for i, item in enumerate(messages):
        entries.append({
            "event_type": "conversation_turn",
            "event_id": f"event-{i}",
            "source": "test-conversation-reader",
            "thread_id": "thread-auto-toc",
            "title": "Auto-TOC table regression investigation",
            "turn_id": f"turn-{i}",
            "message_id": f"message-{i}",
            "reply_to_message_id": item.get("reply_to_message_id", ""),
            "role": item["role"],
            "message": item["text"],
            "ts": float(i),
            "source_complete": complete,
            "source_turn_count": len(messages),
            "correlation": item.get("correlation", {}),
        })
    return build_index(entries)


def _legacy_acceptance_hits(text):
    folded = str(text or "").casefold()
    phrases = (
        "works now", "working now", "fixed", "confirmed working", "looks good",
        "that works", "accepted", "works",
    )
    hits = []
    for phrase in phrases:
        matcher = r"(?<![\w])" + re.escape(phrase) + r"(?![\w])"
        for match in re.finditer(matcher, folded):
            prefix = folded[:match.start()]
            prefix = re.split(
                r"[.!?;\n]|\b(?:but|however|although|though|yet|whereas)\b",
                prefix,
            )[-1]
            if conversation_episodes._ACCEPTANCE_INQUIRY_PREFIX.search(prefix):
                continue
            if conversation_episodes._NEGATED_ACCEPTANCE_PREFIX.search(prefix):
                continue
            if phrase == "fixed" and conversation_episodes._FIX_REQUEST_PREFIX.search(prefix):
                continue
            suffix = folded[match.end():]
            if phrase == "accepted" and re.match(
                r"\s+(?:(?:only|just)\s+)?(?:if|when|unless|provided(?:\s+that)?)\b",
                suffix,
            ):
                continue
            hits.append(phrase)
            break
    return hits


class ConversationEpisodeTests(unittest.TestCase):
    def test_exact_no_reaction_turn_skips_discarded_neighbor_similarity_scan(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": f"event-{i}",
                "source": "test-conversation-reader", "thread_id": "thread-cache",
                "title": "Annotation panel investigation", "turn_id": turn,
                "message_id": f"message-{i}", "role": role, "message": text,
                "ts": float(i), "source_complete": True, "source_turn_count": 3,
            }
            for i, (turn, role, text) in enumerate((
                ("turn-pair", "user", "Please inspect the annotation panel."),
                ("turn-pair", "assistant", "I inspected the annotation panel."),
                ("turn-later", "assistant", "A later unrelated notes update."),
            ))
        ])
        calls = []
        original = conversation_episodes.SemanticSimilarityEngine.similarity

        def counted(engine, left, right):
            calls.append((left, right))
            return original(engine, left, right)

        with patch.object(
            conversation_episodes.SemanticSimilarityEngine,
            "similarity",
            counted,
        ):
            result = build_conversation_episodes(
                index, query="annotation panel", limit=None,
            )

        self.assertEqual(result["episode_candidate_count"], 1)
        self.assertEqual(
            result["episodes"][0]["pairing"]["basis"],
            "explicit_reply_or_same_turn",
        )
        self.assertNotIn(
            ("Please inspect the annotation panel.", "A later unrelated notes update."),
            calls,
        )

    def test_repeated_user_reaction_is_classified_once_without_output_aliasing(self):
        entries = [
            {
                "event_type": "conversation_turn", "event_id": f"event-{index}",
                "source": "test-conversation-reader",
                "thread_id": "thread-cache", "turn_id": turn_id,
                "title": "Notes persistence implementation",
                "message_id": f"message-{index}", "role": role,
                "message": text, "ts": float(index), "source_complete": True,
                "source_turn_count": 3,
            }
            for index, (turn_id, role, text) in enumerate((
                ("turn-user", "user", "The notes panel is broken again."),
                ("turn-user", "assistant", "I changed the notes panel."),
                ("turn-followup", "assistant", "I adjusted notes persistence."),
            ))
        ]
        index = build_index(entries)
        original = conversation_episodes._reaction_signals
        user_calls = []

        def counted(event, **kwargs):
            if event.get("role") == "user":
                user_calls.append(event.get("message_id"))
            return original(event, **kwargs)

        with patch.object(conversation_episodes, "_reaction_signals", counted):
            episodes = build_conversation_episodes(index, query="notes panel regression", limit=None)["episodes"]

        user_event_views = [
            event for episode in episodes for event in episode["events"]
            if event.get("role") == "user"
        ]
        self.assertEqual(len(user_calls), 1)
        self.assertGreaterEqual(len(user_event_views), 2)
        original_phrases = list(user_event_views[1]["reaction_signals"][0]["matched_phrases"])
        user_event_views[0]["reaction_signals"][0]["matched_phrases"].append("mutated")
        self.assertEqual(user_event_views[1]["reaction_signals"][0]["matched_phrases"], original_phrases)

    def test_acceptance_hit_clause_index_matches_legacy_results(self):
        messages = [
            "The OCR route works now.",
            "I am checking whether the page table is working now? It is not accepted yet.",
            "It did not work before, but the grid works now; the note is fixed.",
            "A candidate was only accepted if the surrounding Arabic rows were valid.",
            "We need to fix this. The UI is working now, although the export remains rough.",
            "Café notes: confirmed working! A separate branch is accepted.",
            ("The pipeline was incomplete. " * 120) + "However, the OCR works now.",
            "Quoted report: ‘the feature works now’ but the user asks whether it works.",
        ]
        for message in messages:
            with self.subTest(message=message[:80]):
                self.assertEqual(_acceptance_hits(message), _legacy_acceptance_hits(message))

    def test_explicit_regression_report_pairs_with_ai_attempt_and_keeps_uncertainty(self):
        index = _index([
            {"role": "assistant", "text": "I changed Auto-TOC table extraction and adjusted the regression detector."},
            {"role": "user", "text": "The regression is back. This broke table extraction that worked earlier.",
             "reply_to_message_id": "message-0",
             "correlation": {"object_ids": ["PECS_ID:Qt.auto_toc_camlt"]}},
            {"role": "assistant", "text": "I will restore the earlier extraction path and test it."},
        ], complete=False)

        result = build_conversation_episodes(index, query="Auto-TOC extraction regression")

        self.assertEqual(result["schema"], "pecs.conversation_episodes.v1")
        self.assertEqual(result["source_state"], "ingested")
        self.assertEqual(result["semantic_backend"], "tfidf_synonym_fallback")
        self.assertGreaterEqual(result["episode_candidate_count"], 1)
        episode = next(e for e in result["episodes"]
                       if e["causality_assessment"]["state"] == "user_reported_regression")
        self.assertEqual(episode["pairing"]["basis"], "explicit_reply_or_same_turn")
        self.assertEqual(episode["candidate_binding"]["object_ids"], ["PECS_ID:Qt.auto_toc_camlt"])
        self.assertEqual(episode["candidate_binding"]["state"], "exact_object_ids_present")
        self.assertEqual(episode["candidate_binding"]["revision_state"], "unavailable")
        self.assertEqual(episode["candidate_binding"]["object_revisions"], [])
        self.assertEqual(episode["causality_assessment"]["claim_status"],
                         "source_reported_not_independently_verified")
        self.assertEqual(episode["causality_assessment"]["implementation_causality"],
                         "not_established")
        self.assertEqual(episode["thread_coverage"], "partial")
        self.assertIn("regression_report", [s["type"] for s in episode["reaction_signals"]])
        self.assertEqual(episode["events"][0]["source_pointer"]["artifact"],
                         ".pecs/continuity/conversation_history_index.json")

    def test_exact_revision_binding_requires_authoritative_object_hash_pair(self):
        index = _index([
            {"role": "assistant", "text": "Updated the table detector."},
            {"role": "user", "text": "The table detector is broken again.",
             "reply_to_message_id": "message-0",
             "correlation": {
                 "object_ids": ["PECS_ID:src.table.Detector"],
                 "source_hashes": {"PECS_ID:src.table.Detector": "sha256:abc"},
             }},
        ])

        result = build_conversation_episodes(index, query="table detector")
        episode = result["episodes"][0]

        self.assertEqual(episode["candidate_binding"]["state"], "exact_object_ids_present")
        self.assertEqual(episode["candidate_binding"]["revision_state"], "exact_source_hash_present")
        self.assertEqual(
            episode["candidate_binding"]["object_revisions"],
            [("PECS_ID:src.table.Detector", "sha256:abc")],
        )

    def test_semantic_pair_without_reply_link_is_only_an_association(self):
        index = _index([
            {"role": "assistant", "text": "I adjusted the graphical table grid detector."},
            {"role": "user", "text": "The graphical table detection is broken again; it used to work."},
        ])
        result = build_conversation_episodes(index, query="graphical table detection")
        self.assertTrue(result["episodes"])
        episode = next(e for e in result["episodes"]
                       if e["causality_assessment"]["state"] == "user_reported_regression")
        self.assertIn(episode["pairing"]["basis"], {
            "same_thread_semantic_similarity_and_proximity",
            "adjacent_transcript_context_only",
        })
        self.assertEqual(episode["candidate_binding"]["state"], "unbound")
        self.assertTrue(episode["candidate_binding"]["semantic_similarity_is_not_locality_attribution"])
        self.assertEqual(episode["causality_assessment"]["implementation_causality"], "not_established")

    def test_user_acceptance_is_source_report_not_verified_outcome(self):
        index = _index([
            {"role": "assistant", "text": "I restored the earlier Auto-TOC behavior."},
            {"role": "user", "text": "The Auto-TOC extraction works now, thanks.",
             "reply_to_message_id": "message-0"},
        ])
        result = build_conversation_episodes(index, query="Auto-TOC extraction")
        episode = result["episodes"][0]
        self.assertIn("acceptance_report", [s["type"] for s in episode["reaction_signals"]])
        self.assertEqual(episode["causality_assessment"]["state"], "user_reported_acceptance")
        self.assertEqual(episode["causality_assessment"]["reported_outcome"], "acceptance_report")
        self.assertEqual(episode["causality_assessment"]["independent_verification"], "not_established")

    def test_structured_pasted_report_does_not_turn_technical_rejection_into_user_feedback(self):
        pasted_report = (
            "Done. Everything stayed inside the experimental boundary.\n\n"
            "1. Files changed\n- activity model and tests\n\n"
            "2. Final architecture\nEpisodes link to shared concepts.\n\n"
            "3. Actual retrieved candidate episodes\nAll 13 episodes are candidates.\n\n"
            "4. Convergence/rejection traces — E1–E4 converge on the activity node.\n\n"
            "5. Successful vs failed use — successes retrieved E1 and E4; failures E2 and E3.\n\n"
            "9. Adversarial tests — 19 passed.\n"
        ) + ("Detailed retrieved route evidence and candidate traces. " * 24)
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "report-user",
                "thread_id": "thread-structured-report", "turn_id": "turn-1",
                "message_id": "message-user", "role": "user", "source": "reader",
                "title": "Project status", "message": pasted_report, "ts": 1.0,
                "source_complete": True, "source_turn_count": 1,
            },
            {
                "event_type": "conversation_turn", "event_id": "report-assistant",
                "thread_id": "thread-structured-report", "turn_id": "turn-1",
                "message_id": "message-assistant", "role": "assistant", "source": "reader",
                "title": "Project status",
                "message": "This belongs to another project; preserve it as a report.", "ts": 1.1,
                "source_complete": True, "source_turn_count": 1,
            },
        ])
        episode = build_conversation_episodes(
            index, query="activity episode history", limit=None,
        )["episodes"][0]
        self.assertEqual(episode["reaction_signals"], [])
        self.assertEqual(episode["reaction_dimensions"]["dimensions"], [])
        self.assertEqual(
            episode["reaction_attribution"]["state"],
            "user_preface_before_embedded_material",
        )
        self.assertEqual(episode["causality_assessment"]["state"], "association_only")
        self.assertEqual(
            episode["causality_assessment"]["implementation_causality"],
            "not_established",
        )

    def test_project_binding_quote_boundary_keeps_plan_words_out_of_user_reaction(self):
        quoted_plan = (
            "The save is broken again. Plan for approval follows.\n\n"
            "> **PROJECT BINDING — READ FIRST.** This plan belongs to the Auto-TOC Mapper project.\n"
            "> The plan discusses a regression, a rejected attempt, and restoring the prior route.\n"
            "> ## Verification\n"
            "> Confirm the implementation only after the regression checks pass.\n"
        )
        index = _index([
            {"role": "assistant", "text": "I prepared the Auto-TOC approval plan."},
            {"role": "user", "text": quoted_plan},
        ])
        stored = index["threads"]["thread-auto-toc"]["events"][1]
        self.assertEqual(stored["text"], quoted_plan)
        self.assertEqual(
            stored["sha256"],
            hashlib.sha256(quoted_plan.encode("utf-8")).hexdigest(),
        )

        attribution = _reaction_attribution({"role": "user", "text": quoted_plan})
        signals = _reaction_signals({"role": "user", "text": quoted_plan})
        self.assertEqual(
            attribution["state"],
            "user_preface_before_embedded_material",
        )
        self.assertEqual([signal["type"] for signal in signals], ["regression_report"])
        self.assertEqual(signals[0]["matched_phrases"], ["broken"])
        history = lookup_history(index, thread_ids=["thread-auto-toc"], full_text=True)
        source_event = next(row for row in history["events"] if row["role"] == "user")
        self.assertEqual(source_event["message_id"], "message-1")
        self.assertEqual(source_event["text"], quoted_plan)
        self.assertEqual(
            source_event["sha256"], stored["sha256"],
        )

    def test_project_binding_boundary_with_inline_description_preserves_preface_only(self):
        message = (
            "The save is broken again. Plan for approval follows.\n\n"
            "> **PROJECT BINDING — READ FIRST.** This plan belongs to the Auto-TOC Mapper project.\n"
            "> This quoted plan mentions regression, rejection, and restore as requirements.\n"
        )
        event = {"role": "user", "text": message}
        self.assertEqual(
            _reaction_attribution(event)["state"],
            "user_preface_before_embedded_material",
        )
        signals = _reaction_signals(event)
        self.assertEqual([signal["type"] for signal in signals], ["regression_report"])
        self.assertEqual(signals[0]["matched_phrases"], ["broken"])

    def test_project_binding_plan_without_user_feedback_does_not_emit_reaction(self):
        # Mirrors the real same-line marker and trailing description without
        # copying the source message. Outcome words belong to quoted plan text.
        message = (
            "plan for approval\n\n"
            "> **PROJECT BINDING — READ FIRST.** This plan belongs to the Auto-TOC Mapper project.\n"
            "> The plan describes a regression, a rejected attempt, and restoring the prior route.\n"
            "> ## Verification\n"
            "> Confirm the implementation only after the regression checks pass.\n"
        )
        index = _index([
            {"role": "assistant", "text": "I prepared the approval plan."},
            {"role": "user", "text": message},
        ])
        stored = index["threads"]["thread-auto-toc"]["events"][1]
        self.assertEqual(stored["text"], message)
        self.assertEqual(stored["sha256"], hashlib.sha256(message.encode("utf-8")).hexdigest())
        self.assertEqual(
            _reaction_attribution({"role": "user", "text": message})["state"],
            "user_preface_before_embedded_material",
        )
        self.assertEqual(_reaction_signals({"role": "user", "text": message}), [])
        self.assertEqual(
            _reaction_dimensions({"role": "user", "text": message}, [])["dimensions"],
            [],
        )
        history = lookup_history(index, thread_ids=["thread-auto-toc"], full_text=True)
        source_event = next(row for row in history["events"] if row["role"] == "user")
        self.assertEqual(source_event["text"], message)
        self.assertEqual(source_event["sha256"], stored["sha256"])

    def test_forensic_result_heading_keeps_reported_rejection_unattributed(self):
        event = {
            "role": "user",
            "text": (
                "## Forensic result: Vol. 1.pdf\n\n"
                "### 1. Stage-level outcome\n"
                "The graphical grid was detected and the TOC candidate was accepted.\n\n"
                "### 2. What this means\n"
                "This is not an OpenCV grid failure. It is not the case that the table "
                "was subsequently rejected because PAGE data was unavailable.\n"
            ),
        }
        self.assertEqual(_reaction_attribution(event)["state"],
                         "embedded_material_unattributed")
        self.assertEqual(_reaction_signals(event), [])
        self.assertEqual(_reaction_dimensions(event, [])["dimensions"], [])
    def test_pasted_completion_report_does_not_become_user_reaction(self):
        event = {
            "role": "user",
            "text": """Completion status
No prior partial work for this specific prompt was found. I completed the
investigation and wrote an evidence-only report. No code was modified.

Key findings
Item\tResult
A. Detection assignments\tSix locations in the source file.
B. Runtime state transition\tOpenCV detects grids, strict content validation
rejects both candidates, and V2 accepts pages 1 and 2.
C. Fallback condition\tThe fallback executes only when earlier routes returned
nothing; the validation path can reject a detected candidate.
D. Source precedence\tOpenCV → V5 → V2. First detector with pages wins and
returns immediately. No merge.
E. Initial vs refresh\tThe initial path and refresh path use different fallback
settings and produced different observed sources.
F. Metadata\tMetadata from one detector cannot coexist with another source label.
G. Root cause\tThe user's premise is not reproduced by the code trace.
H. Smallest fix\tNo change required in the implementation module.
I. Regression risk\tNo change is lowest risk; storing rejected detector
metadata has a risk of false-positive routing.

The detailed trace and exact line references are in the report file. These
technical uses of rejects, accepts, and regression describe the report and are
not the user's feedback on an implementation.
""",
        }
        self.assertEqual(
            _reaction_attribution(event)["state"],
            "embedded_material_unattributed",
        )
        self.assertEqual(_reaction_signals(event), [])
        self.assertEqual(_reaction_dimensions(event, [])["dimensions"], [])
    def test_mixed_preface_and_pasted_camlt_audit_does_not_become_regression(self):
        event = {
            "role": "user",
            "text": "now some tabs are missing see screenshot\nthis is the camlt audit\n"
            "Thought for 14 seconds [ctrl+o to expand]\n"
            "Audit Report: TOC Detection & Extraction Pipeline\n"
            "Execution Graph\nThe regression point is the validation layer.\n"
            "Recommendation for Repair\nThe fix target is get_detected_toc_pages().\n"
            "The detailed trace and exact line references are in the report file.\n\n"
            "plz leave the camlt script; i dont want u to go into the implimentation. "
            "focus on getting the ocr missing tabs and controls back.",
        }
        feedback, state = _user_feedback_text(event)
        self.assertEqual(state, "user_text_around_embedded_report")
        self.assertIn("now some tabs are missing", feedback)
        self.assertIn("focus on getting the ocr", feedback)
        self.assertNotIn("The regression point", feedback)
        self.assertNotIn(
            "regression_report", [signal["type"] for signal in _reaction_signals(event)]
        )

        # Exercise the real episode builder, not only the feedback classifier:
        # pasted report language must not turn this scope change into an
        # OpenCV regression episode for a later locality query.
        index = _index([
            {
                "role": "assistant",
                "text": "I investigated CAMLT graphical table extraction and summarized the findings.",
            },
            {
                "role": "user",
                "text": event["text"],
                "reply_to_message_id": "message-0",
            },
        ])
        episodes = build_conversation_episodes(
            index,
            query="OpenCV graphical table grid extraction",
            limit=None,
        )["episodes"]
        self.assertFalse(any(
            episode.get("causality_assessment", {}).get("reported_outcome")
            == "regression_report"
            for episode in episodes
        ))

    def test_structured_worker_report_is_not_attributed_as_user_reaction(self):
        report = (
            "AUTO-TOC BETA 2 — NATIVE GUI VISUAL ACCEPTANCE + CLOUD-FILE WORKSPACE FREEZE AUDIT\n"
            "Implementation Agent: CommandCode\n"
            "Repository: /workspace/auto-toc-beta\n"
            "Date: 2025-11-03\n"
            "Scope: Notes, touch mode, regressions, workspace freeze\n\n"
            "1) Application Launch & Environment\n"
            "Notes regressions: Implemented and verified.\n"
            "All 14 acceptance groups pass. The cloud-file issue remains blocked.\n"
            "No fix applied. Do not declare full application acceptance."
        )
        event = {"role": "user", "text": report}
        feedback, state = _user_feedback_text(event)
        self.assertEqual(feedback, "")
        self.assertEqual(state, "embedded_material_unattributed")
        self.assertEqual(_reaction_signals(event), [])

        index = _index([
            {"role": "assistant", "text": "I completed the Beta 2 GUI acceptance audit."},
            {"role": "user", "text": report, "reply_to_message_id": "message-0"},
        ])
        for event in index["threads"]["thread-auto-toc"]["events"]:
            event["turn_id"] = "shared-report-turn"
        result = build_conversation_episodes(
            index,
            query="Beta 2 Notes regression visual acceptance",
        )
        self.assertTrue(result["episodes"])
        episode = result["episodes"][0]
        self.assertEqual(episode["causality_assessment"]["reported_outcome"], "none_classified")
        self.assertEqual(episode["causality_assessment"]["implementation_causality"], "not_established")
        self.assertEqual(episode["candidate_binding"]["state"], "unbound")

    def test_pasted_assistant_tool_transcript_without_footer_is_not_user_reaction(self):
        transcript = (
            "Thought for 18 seconds [ctrl+o to expand]\n"
            "⠶ I found the invisible-text regression and the cause.\n\n"
            "SHELL  [cd project && run checks]\n│ result\n"
            "SEARCH  [\"regression\" in OCR files]\n"
            "The previous fix was rejected; tests now work.\n"
            "EDIT  [Qt/ocr_workspace_panes.py]\n"
            "Updated pane colors."
        )
        event = {"role": "user", "text": transcript}
        feedback, state = _user_feedback_text(event)
        self.assertEqual(feedback, "")
        self.assertEqual(state, "embedded_material_unattributed")
        self.assertEqual(_reaction_signals(event), [])

        index = _index([
            {"role": "assistant", "text": "I investigated the OCR visible-text regression."},
            {"role": "user", "text": transcript, "reply_to_message_id": "message-0"},
        ])
        for indexed_event in index["threads"]["thread-auto-toc"]["events"]:
            indexed_event["turn_id"] = "shared-transcript-turn"
        result = build_conversation_episodes(
            index, query="OCR invisible text regression", limit=None,
        )
        self.assertTrue(result["episodes"])
        episode = result["episodes"][0]
        self.assertEqual(episode["causality_assessment"]["reported_outcome"], "none_classified")
        self.assertEqual(episode["candidate_binding"]["state"], "unbound")

    def test_technical_acceptance_condition_is_not_user_acceptance(self):
        message = (
            "Compacted conversation\n\nAnswer\n"
            "Yes — the historical implementation did require page-token evidence. "
            "A graphical TOC candidate was only accepted if it had enough page-token entries."
        )
        event = {"role": "user", "text": message}
        self.assertNotIn(
            "acceptance_report",
            [signal["type"] for signal in _reaction_signals(event)],
        )
        result = build_conversation_episodes(
            _index([
                {"role": "assistant", "text": "I compared the historical page-token gate for the graphical TOC candidate."},
                {"role": "user", "text": message,
                 "reply_to_message_id": "message-0"},
            ]),
            query="historical graphical TOC page-token gate",
        )
        self.assertEqual(result["episodes"], [])

    def test_structured_forensic_task_terms_are_not_reaction_or_quality_evidence(self):
        prompt = """# P0 — COMPARE CURRENT OPENCV GATE WITH KNOWN-GOOD CAMLT
# NO CODE CHANGES / NO TUNING / NO RESTORATION

## MANDATORY FILE-SCOPE / MODULE BOUNDARY

FORENSIC COMPARISON ONLY.
DO NOT MODIFY ANY PRODUCTION FILE.
DO NOT CHANGE ANYTHING.

## OBJECTIVE

The latest forensic run shows the current OpenCV path is not currently broken.
Determine whether the historical gate required page-token evidence to accept a
graphical TOC candidate or whether a table could be accepted without page data.

# 1. CURRENT DETECTION GATE

Trace the gate completely. List every condition that causes a table to be
ACCEPTED or REJECTED, including whether missing page data makes it fail.

# 2. HISTORICAL COMPARISON

Compare the actual historical code. Do not infer from comments or assumptions.
Report whether the historical implementation accepted candidates without page
references. Stop after the report.
"""
        event = {"role": "user", "text": prompt}
        signals = _reaction_signals(event)
        kinds = [signal["type"] for signal in signals]
        self.assertIn("architectural_constraint", kinds)
        self.assertNotIn("regression_report", kinds)
        self.assertNotIn("rejection", kinds)
        self.assertNotIn("acceptance_report", kinds)
        self.assertEqual(_reaction_dimensions(event, signals)["dimensions"], [])

        index = _index([
            {"role": "assistant", "text": "I compared the current OpenCV table gate."},
            {"role": "user", "text": prompt, "reply_to_message_id": "message-0"},
        ])
        episode = build_conversation_episodes(
            index, query="OpenCV historical page-token gate",
        )["episodes"][0]
        self.assertEqual(
            episode["causality_assessment"]["state"],
            "user_stated_architectural_constraint",
        )
        self.assertEqual(
            episode["causality_assessment"]["implementation_causality"],
            "not_established",
        )
        self.assertEqual(
            episode["reaction_attribution"]["basis"],
            "structured_user_task_prompt",
        )

    def test_objective_task_prompt_does_not_turn_tooling_prohibitions_into_rejection(self):
        prompt = """objective: Annotation implementation fix with PECS testing
This is a set of issues found while testing annotation. Split the work into four
consumer prompts based on context limits and report every edited file.

important rules:
DO NOT USE PECS REFERENCES.
DO NOT USE ANY PECS RELATED JARGON.
DO NOT INSTRUCT ANY OF THE LLMS TO QUERY PECS.
Plan dependencies before editing and preserve existing implementations.

1. Inspect the annotation workflow and identify the responsible code.
2. Describe a safe implementation plan and avoid duplicate implementations.
3. Apply only the agreed changes and report exact files and line ranges.
4. Verify the result and explain remaining limitations.
"""
        event = {"role": "user", "text": prompt}
        kinds = [signal["type"] for signal in _reaction_signals(event)]
        self.assertNotIn("rejection", kinds)
        self.assertNotIn("acceptance_report", kinds)
        self.assertNotIn("regression_report", kinds)
        self.assertEqual(
            _reaction_attribution(event)["basis"], "structured_user_task_prompt",
        )

    def test_prose_objective_rules_prompt_without_numbered_sections_is_not_rejection(self):
        prompt = """objective: Annotation implementation fix with PECS testing:
This is a set of issues found while testing annotation. They affect core PDF
reader behavior. Break them into four consumer prompts based on their context
limits. This will test the installation after it is correctly upgraded.

important rules:
DO NOT USE PECS REFERENCES.
DO NOT USE ANY PECS RELATED JARGON.
DO NOT INSTRUCT ANY MODEL TO QUERY OR REPORT PECS OUTPUT.
Ensure each prompt gives a dependency-aware plan before editing. Existing code
must not be orphaned or made redundant. At the end, report edited files, line
locations, reasons and actual changes. Avoid duplicate implementations and
protect all unrelated working modules. The customer must review the plan before
any changes are applied. Add any checks needed for data and behavior safety.

The separate issues include annotation export/import matching, navigation,
deleted annotation residue, and selection behavior during scrolling. These are
work requests for future prompts, not reports that any implementation has been
accepted, rejected, broken or fixed.
"""
        event = {"role": "user", "text": prompt}
        self.assertEqual(
            _reaction_attribution(event)["basis"], "structured_user_task_prompt",
        )
        kinds = [signal["type"] for signal in _reaction_signals(event)]
        self.assertNotIn("regression_report", kinds)
        self.assertNotIn("rejection", kinds)
        self.assertNotIn("acceptance_report", kinds)

    def test_direct_feedback_with_same_terms_remains_a_reaction(self):
        event = {
            "role": "user",
            "text": "The OpenCV implementation is broken and I reject this fix.",
        }
        kinds = [signal["type"] for signal in _reaction_signals(event)]
        self.assertIn("regression_report", kinds)
        self.assertIn("rejection", kinds)

    def test_investigative_working_now_is_not_misclassified_as_acceptance(self):
        event = {
            "role": "user",
            "text": (
                "The extraction script needs to be seen to determine how its working "
                "now, but the OpenCV cell-bounds path was failing anyways."
            ),
        }
        signals = _reaction_signals(event)
        signal_types = [signal["type"] for signal in signals]
        positive_working = [
            dimension for dimension in _reaction_dimensions(event, signals)["dimensions"]
            if dimension.get("quality") == "working_or_accepted"
            and dimension.get("polarity") == "positive"
        ]
        self.assertNotIn("acceptance_report", signal_types)
        self.assertEqual(positive_working, [])

    def test_testing_and_requested_repair_are_not_acceptance(self):
        text = (
            "I am testing after restoration to see if V5 works. The old samples "
            "need review, and the main app logger needs to get fixed when the "
            "module closes."
        )
        event = {"role": "user", "text": text}
        signals = _reaction_signals(event)
        dimensions = _reaction_dimensions(event, signals)["dimensions"]
        self.assertNotIn("acceptance_report", [signal["type"] for signal in signals])
        self.assertNotIn(
            "working_or_accepted",
            [dimension["quality"] for dimension in dimensions
             if dimension.get("polarity") == "positive"],
        )

    def test_workspace_substring_is_not_a_working_report(self):
        event = {
            "role": "user",
            "text": (
                "The explicit OpenCV file is not present in the current workspace, "
                "so it cannot be compared. I am preparing the summary; it did not "
                "seem to have created the report as expected."
            ),
        }
        signals = _reaction_signals(event)
        dimensions = _reaction_dimensions(event, signals)["dimensions"]
        self.assertNotIn("acceptance_report", [signal["type"] for signal in signals])
        self.assertNotIn(
            "working_or_accepted",
            [dimension["quality"] for dimension in dimensions
             if dimension.get("polarity") == "positive"],
        )

    def test_bare_positive_outcome_is_still_reported(self):
        event = {"role": "user", "text": "The grid extractor works."}
        self.assertIn(
            "acceptance_report",
            [signal["type"] for signal in _reaction_signals(event)],
        )

    def test_requested_or_expected_fix_is_not_reported_as_acceptance(self):
        for text in (
            "The OCR controls were to be fixed in the earlier pass, but still fail.",
            "The annotation bug was supposed to be fixed, but it remains broken.",
            "The OCR controls were not attempted to be fixed in the earlier pass.",
            "The toolbar is expected to be fixed in the next update.",
        ):
            with self.subTest(text=text):
                kinds = [
                    signal["type"] for signal in _reaction_signals(
                        {"role": "user", "text": text}
                    )
                ]
                self.assertNotIn("acceptance_report", kinds)
        self.assertIn(
            "acceptance_report",
            [signal["type"] for signal in _reaction_signals({
                "role": "user", "text": "The toolbar was fixed and works now."
            })],
        )

    def test_rejection_and_architectural_constraint_remain_user_attributed(self):
        index = _index([
            {"role": "assistant", "text": "I moved the Auto-TOC detection logic."},
            {"role": "user", "text": "Reject this change. Never modify the existing grid detector."},
        ])
        result = build_conversation_episodes(index, query="Auto-TOC grid detector")
        episode = result["episodes"][0]
        kinds = [signal["type"] for signal in episode["reaction_signals"]]
        self.assertIn("rejection", kinds)
        self.assertIn("architectural_constraint", kinds)
        self.assertEqual(episode["causality_assessment"]["state"], "user_reported_rejection")
        self.assertEqual(episode["causality_assessment"]["implementation_causality"], "not_established")

    def test_no_reaction_or_assistant_only_messages_do_not_create_reaction_episode(self):
        index = _index([
            {"role": "assistant", "text": "I changed the Auto-TOC table detector."},
            {"role": "assistant", "text": "The tests pass."},
        ])
        self.assertEqual(build_conversation_episodes(index, query="table detector")["episodes"], [])

    def test_exact_same_turn_prompt_response_is_an_episode_without_an_outcome(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "response-event",
                "source": "continue_dev_data", "thread_id": "thread-1",
                "title": "Highlight navigation", "turn_id": "adapter-turn-1",
                "message_id": "adapter-msg-1-a", "role": "assistant",
                "message": "I updated the HighlightNavigationRail.",
                "ts": 1.0, "source_complete": True, "source_turn_count": 1,
            },
            {
                "event_type": "conversation_turn", "event_id": "prompt-event",
                "source": "continue_dev_data", "thread_id": "thread-1",
                "title": "Highlight navigation", "turn_id": "adapter-turn-1",
                "message_id": "adapter-msg-1-u", "role": "user",
                "message": "Find the HighlightNavigationRail implementation.",
                "ts": 1.0, "source_complete": True, "source_turn_count": 1,
            },
        ])

        self.assertEqual(
            [event["role"] for event in index["threads"]["thread-1"]["events"]],
            ["user", "assistant"],
        )
        result = build_conversation_episodes(index, query="HighlightNavigationRail")

        self.assertEqual(result["episode_candidate_count"], 1)
        episode = result["episodes"][0]
        self.assertEqual(
            [event["role"] for event in episode["events"]],
            ["user", "assistant"],
        )
        self.assertEqual(
            [event["source_pointer"]["message_id"] for event in episode["events"]],
            ["adapter-msg-1-u", "adapter-msg-1-a"],
        )
        self.assertEqual(episode["reaction_signals"], [])
        self.assertEqual(episode["causality_assessment"]["state"], "association_only")
        self.assertEqual(
            episode["causality_assessment"]["reported_outcome"],
            "none_classified",
        )
        self.assertEqual(
            episode["causality_assessment"]["independent_verification"],
            "not_established",
        )

    def test_exact_same_turn_pair_preserves_explicit_user_regression_feedback(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "assistant-event",
                "source": "continue_dev_data", "thread_id": "thread-grid",
                "title": "OpenCV grid extraction", "turn_id": "paired-turn",
                "message_id": "assistant-message", "role": "assistant",
                "message": "I changed the OpenCV grid extraction.",
                "ts": 1.0, "source_complete": True, "source_turn_count": 1,
            },
            {
                "event_type": "conversation_turn", "event_id": "user-event",
                "source": "continue_dev_data", "thread_id": "thread-grid",
                "title": "OpenCV grid extraction", "turn_id": "paired-turn",
                "message_id": "user-message", "role": "user",
                "message": "The OpenCV grid extraction broke again.",
                "ts": 1.0, "source_complete": True, "source_turn_count": 1,
            },
        ])
        result = build_conversation_episodes(index, query="OpenCV grid extraction")
        episode = result["episodes"][0]
        self.assertEqual(
            episode["causality_assessment"]["state"],
            "user_reported_regression",
        )
        self.assertIn("regression_report", [
            signal["type"] for signal in episode["reaction_signals"]
        ])
        self.assertEqual(
            episode["causality_assessment"]["implementation_causality"],
            "not_established",
        )

    def test_timestamped_log_is_excluded_and_current_failure_is_not_called_regression(self):
        report = (
            "see this auto-toc log and image; determine why OpenCV fails to detect "
            "and extract the graphical TOC entry\n"
            "16:49:26 - stdout - INFO - Complete extraction report: failed to detect page."
        )
        event = {"role": "user", "text": report}
        signals = _reaction_signals(event)
        self.assertEqual([signal["type"] for signal in signals], ["failure_report"])
        dimensions = _reaction_dimensions(event, signals)
        self.assertIn(
            {"quality": "reported_failure", "polarity": "negative",
             "target": "unspecified", "basis": "reaction_label",
             "source_term": "failure_report", "source_reported": True,
             "causal_attribution": "not_established"},
            dimensions["dimensions"],
        )
        self.assertNotIn("adjective:complete", {
            item.get("quality") for item in dimensions["dimensions"]
        })
        self.assertEqual(
            _reaction_attribution(event)["state"],
            "user_preface_before_embedded_material",
        )

        index = _index([
            {"role": "assistant", "text": "I inspected the OpenCV grid extractor."},
            {"role": "user", "text": report, "reply_to_message_id": "message-0"},
        ])
        episode = build_conversation_episodes(
            index, query="OpenCV graphical TOC extraction",
        )["episodes"][0]
        self.assertEqual(
            episode["causality_assessment"]["state"],
            "user_reported_failure",
        )
        self.assertEqual(
            episode["causality_assessment"]["reported_outcome"],
            "failure_report",
        )
        self.assertEqual(
            episode["causality_assessment"]["implementation_causality"],
            "not_established",
        )
        self.assertEqual(episode["candidate_binding"]["state"], "unbound")

    def test_uncertain_failure_question_is_not_a_reported_failure(self):
        event = {
            "role": "user",
            "text": "Please determine whether OpenCV fails to detect the TOC grid.",
        }
        self.assertNotIn("failure_report", {
            signal["type"] for signal in _reaction_signals(event)
        })

    def test_report_only_user_turn_is_not_misread_as_feedback(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "pasted-report",
                "source": "chatgpt_thread_reader", "thread_id": "thread-pasted-report",
                "title": "Auto-TOC logger investigation", "turn_id": "turn-1",
                "message_id": "user-report", "role": "user",
                "message": (
                    "## Report\n\n"
                    "The close path calls `reject` and the response came through.\n\n"
                    "### Next step\n\n"
                    "The fix should be minimal: restore these two symbols."
                ),
                "ts": 1.0, "source_complete": True, "source_turn_count": 1,
            },
            {
                "event_type": "conversation_turn", "event_id": "assistant-response",
                "source": "chatgpt_thread_reader", "thread_id": "thread-pasted-report",
                "title": "Auto-TOC logger investigation", "turn_id": "turn-1",
                "message_id": "assistant-response", "role": "assistant",
                "message": "I will inspect the current imports.", "ts": 1.1,
                "source_complete": True, "source_turn_count": 1,
            },
        ])

        episode = build_conversation_episodes(
            index, query="Auto-TOC logger investigation", limit=None,
        )["episodes"][0]
        self.assertEqual(episode["reaction_signals"], [])
        self.assertEqual(episode["progress_cues"], [])
        self.assertEqual(episode["reaction_dimensions"]["dimensions"], [])
        self.assertEqual(
            episode["reaction_attribution"]["state"], "embedded_material_unattributed",
        )
        self.assertEqual(
            episode["causality_assessment"]["state"], "association_only",
        )

    def test_words_inside_larger_words_do_not_trigger_feedback(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "through",
                "source": "reader", "thread_id": "thread-through",
                "title": "Response delivery", "turn_id": "turn-1",
                "message_id": "user-through", "role": "user",
                "message": "The response came through the logger.", "ts": 1.0,
                "source_complete": True, "source_turn_count": 1,
            },
            {
                "event_type": "conversation_turn", "event_id": "response",
                "source": "reader", "thread_id": "thread-through",
                "title": "Response delivery", "turn_id": "turn-1",
                "message_id": "assistant-through", "role": "assistant",
                "message": "I will check the logging path.", "ts": 1.1,
                "source_complete": True, "source_turn_count": 1,
            },
        ])

        episode = build_conversation_episodes(
            index, query="Response delivery", limit=None,
        )["episodes"][0]
        self.assertEqual(episode["reaction_signals"], [])
        self.assertEqual(episode["reaction_dimensions"]["dimensions"], [])

    def test_assistant_authored_rejection_wording_never_becomes_user_feedback(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "prompt",
                "source": "chatgpt_thread_reader", "thread_id": "thread-assistant-rejection",
                "title": "Navigation implementation", "turn_id": "turn-1",
                "message_id": "user-message", "role": "user",
                "message": "Review the navigation implementation.", "ts": 1.0,
                "source_complete": True, "source_turn_count": 1,
            },
            {
                "event_type": "conversation_turn", "event_id": "response",
                "source": "chatgpt_thread_reader", "thread_id": "thread-assistant-rejection",
                "title": "Navigation implementation", "turn_id": "turn-1",
                "message_id": "assistant-message", "role": "assistant",
                "message": "The previous implementation was rejected as incomplete.", "ts": 1.1,
                "source_complete": True, "source_turn_count": 1,
            },
        ])

        episode = build_conversation_episodes(
            index, query="navigation implementation", limit=None,
        )["episodes"][0]
        self.assertEqual(episode["reaction_signals"], [])
        self.assertEqual(
            episode["causality_assessment"]["state"], "association_only",
        )
        self.assertEqual(
            episode["causality_assessment"]["reported_outcome"], "none_classified",
        )
        self.assertEqual(
            {event["role"] for event in episode["events"]}, {"user", "assistant"},
        )

    def test_proximity_alone_does_not_create_an_interaction_pair(self):
        index = _index([
            {"role": "user", "text": "Find the HighlightNavigationRail implementation."},
            {"role": "assistant", "text": "I updated the HighlightNavigationRail."},
        ])

        self.assertEqual(
            build_conversation_episodes(index, query="HighlightNavigationRail")["episodes"],
            [],
        )

    def test_next_turn_reaction_is_retained_in_its_prompt_response_pair(self):
        index = build_index([
            {
                "event_type": "conversation_turn", "event_id": "prompt-1",
                "source": "continue_dev_data", "thread_id": "thread-1",
                "title": "Highlight navigation", "turn_id": "turn-1",
                "message_id": "message-1-u", "role": "user",
                "message": "Find the HighlightNavigationRail implementation.",
                "ts": 1.0, "source_complete": True, "source_turn_count": 2,
            },
            {
                "event_type": "conversation_turn", "event_id": "response-1",
                "source": "continue_dev_data", "thread_id": "thread-1",
                "title": "Highlight navigation", "turn_id": "turn-1",
                "message_id": "message-1-a", "role": "assistant",
                "message": "I updated the HighlightNavigationRail.",
                "ts": 1.0, "source_complete": True, "source_turn_count": 2,
            },
            {
                "event_type": "conversation_turn", "event_id": "reaction-2",
                "source": "continue_dev_data", "thread_id": "thread-1",
                "title": "Highlight navigation", "turn_id": "turn-2",
                "message_id": "message-2-u", "reply_to_message_id": "message-1-a",
                "role": "user",
                "message": "The HighlightNavigationRail regression is back.",
                "ts": 2.0, "source_complete": True, "source_turn_count": 2,
            },
            {
                "event_type": "conversation_turn", "event_id": "response-2",
                "source": "continue_dev_data", "thread_id": "thread-1",
                "title": "Highlight navigation", "turn_id": "turn-2",
                "message_id": "message-2-a", "role": "assistant",
                "message": "I will correct the HighlightNavigationRail regression.",
                "ts": 2.0, "source_complete": True, "source_turn_count": 2,
            },
        ])

        result = build_conversation_episodes(index, query="HighlightNavigationRail")
        repeated = build_conversation_episodes(index, query="HighlightNavigationRail")
        self.assertEqual(
            [episode["episode_id"] for episode in result["episodes"]],
            [episode["episode_id"] for episode in repeated["episodes"]],
        )

        current_pair = next(
            episode for episode in result["episodes"]
            if [event["source_pointer"]["message_id"] for event in episode["events"]]
            == ["message-2-u", "message-2-a"]
        )
        self.assertEqual(
            current_pair["causality_assessment"]["reported_outcome"],
            "regression_report",
        )
        self.assertIn("regression_report", [
            signal["type"] for signal in current_pair["reaction_signals"]
        ])

        reaction = next(
            episode for episode in result["episodes"]
            if episode["causality_assessment"]["state"] == "user_reported_regression"
        )
        self.assertIn(
            "message-1-a",
            [event["source_pointer"]["message_id"] for event in reaction["events"]],
        )
        self.assertIn(
            "message-2-u",
            [event["source_pointer"]["message_id"] for event in reaction["events"]],
        )
        self.assertEqual(
            reaction["causality_assessment"]["claim_status"],
            "source_reported_not_independently_verified",
        )
        self.assertEqual(
            reaction["causality_assessment"]["independent_verification"],
            "not_established",
        )

    def test_bounds_and_validates_episode_limit(self):
        messages = []
        for i in range(16):
            messages.extend([
                {"role": "assistant", "text": f"I changed the Auto-TOC table behavior {i}."},
                {"role": "user", "text": f"This regression broke the table behavior {i} that worked earlier."},
            ])
        result = build_conversation_episodes(_index(messages), query="Auto-TOC table", limit=3)
        self.assertLessEqual(len(result["episodes"]), 3)
        self.assertTrue(result["episodes_truncated"])
        complete = build_conversation_episodes(
            _index(messages), query="Auto-TOC table", limit=None
        )
        self.assertEqual(len(complete["episodes"]), complete["episode_candidate_count"])
        self.assertFalse(complete["episodes_truncated"])
        with self.assertRaises(ValueError):
            build_conversation_episodes(_index(messages), limit=0)

    def test_batched_feedback_phrase_matcher_matches_individual_word_boundaries(self):
        phrases = tuple(
            dict.fromkeys(
                phrase
                for _label, values in conversation_episodes._REACTION_RULES
                for phrase in values
            )
        ) + conversation_episodes._PROGRESS_PHRASES
        samples = (
            "not working, working now; no longer works",
            "works now-ish, xworks nowx, partially working",
            "The code is broken; a regression was reported.",
            "doesn't work, cannot extract, and failed to render",
            "ébroken should not match because the preceding letter is a word character",
        )
        for text in samples:
            found = conversation_episodes._feedback_phrases_present(text, phrases)
            for phrase in phrases:
                expected = re.search(
                    r"(?<![\w])" + re.escape(phrase) + r"(?![\w])",
                    text,
                    re.I,
                ) is not None
                self.assertEqual(phrase in found, expected, (text, phrase))


if __name__ == "__main__":
    unittest.main()

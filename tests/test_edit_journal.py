import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.edit_journal import (
    append_edit_event,
    build_edit_event,
    historical_locality_hints_by_candidate,
)
from integrations.pecs_pro_query_adapter import PECSProQueryAdapter


class EditJournalTests(unittest.TestCase):
    def test_edit_records_revision_hash_patch_and_exact_symbol_ranges(self):
        before = "def run():\n    return 1\n"
        after = "def run():\n    return 2\n"
        event = build_edit_event("src/sample.py", before, after, observed_at="2026-01-02T03:04:05Z")

        self.assertEqual(event["path"], "src/sample.py")
        self.assertEqual(event["change_kind"], "modify")
        self.assertEqual(event["timestamp"], "2026-01-02T03:04:05Z")
        self.assertNotEqual(event["before_sha256"], event["after_sha256"])
        self.assertIn("-    return 1", event["patch"])
        self.assertEqual(event["changed_ranges"], [{"start_line": 2, "end_line": 2}])
        self.assertEqual(event["changed_symbols"][0]["qualname"], "run")
        self.assertEqual(event["changed_symbols"][0]["start_line"], 1)
        self.assertEqual(event["historical_symbols"][0]["qualname"], "run")

    def test_invalid_source_leaves_symbol_unresolved(self):
        event = build_edit_event("src/sample.py", "x = 1\n", "def broken(:\n", observed_at="t")
        self.assertEqual(event["changed_symbols"], [])
        self.assertEqual(event["changed_ranges"], [{"start_line": 1, "end_line": 1}])

    def test_create_and_delete_have_explicit_revision_semantics(self):
        created = build_edit_event("a.py", None, "x = 1\n", observed_at="t")
        deleted = build_edit_event("a.py", "x = 1\n", None, observed_at="u")
        self.assertEqual(created["change_kind"], "create")
        self.assertIsNone(created["before_sha256"])
        self.assertEqual(deleted["change_kind"], "delete")
        self.assertIsNone(deleted["after_sha256"])
        self.assertIn("-x = 1", deleted["patch"])
        self.assertEqual(deleted["historical_ranges"], [{"start_line": 1, "end_line": 1}])

    def test_historical_range_hint_requires_exact_live_revision_and_ast_identity(self):
        before = "def run():\n    return 1\n"
        after = "# shifted\ndef run():\n    return 1\n"
        event = build_edit_event("src/sample.py", before, after, observed_at="2026-01-02T03:04:05Z")
        source_hash = hashlib.sha256(after.encode("utf-8")).hexdigest()
        candidate = {
            "node_id": "candidate-1",
            "file": "src/sample.py",
            "node_type": "function",
            "symbol_name": "run",
            "source_sha256": source_hash,
            "line_range": {"start": 2, "end": 3},
        }

        hints = historical_locality_hints_by_candidate(
            Path("/workspace"), [candidate], [event],
        )

        self.assertEqual(hints["candidate-1"]["historical_range"], {"start": 1, "end": 2})
        self.assertEqual(hints["candidate-1"]["current_range"], {"start": 2, "end": 3})
        self.assertEqual(hints["candidate-1"]["use"], "search_hint_only")
        self.assertEqual(hints["candidate-1"]["conversation_causality"], "not_established")
        self.assertEqual(hints["candidate-1"]["user_outcome"], "not_established")

        wrong_revision = dict(candidate, source_sha256="0" * 64)
        wrong_symbol = dict(candidate, symbol_name="other")
        wrong_range = dict(candidate, line_range={"start": 1, "end": 2})
        self.assertEqual(
            historical_locality_hints_by_candidate(
                Path("/workspace"), [wrong_revision, wrong_symbol, wrong_range], [event],
            ),
            {},
        )

    def test_historical_hint_path_containment_is_cached_by_exact_path(self):
        source = "def run():\n    return 1\n"
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        candidates = [
            {
                "node_id": f"candidate-{index}",
                "file": "src/sample.py",
                "node_type": "function",
                "symbol_name": "run",
                "source_sha256": source_hash,
                "line_range": {"start": 1, "end": 2},
            }
            for index in range(3)
        ]
        events = [
            build_edit_event(
                "src/sample.py", "def run():\n    return 0\n", source,
                observed_at=f"t{index}",
            )
            for index in range(4)
        ]
        from pecs_query.evidence_contract import contained_relative_path

        with patch(
            "pecs_query.evidence_contract.contained_relative_path",
            wraps=contained_relative_path,
        ) as resolve_path:
            historical_locality_hints_by_candidate(
                Path("/workspace"), candidates, events,
            )

        # One exact path is shared by all candidates and events. It should be
        # containment-checked once, not once for every candidate/event pair.
        self.assertEqual(resolve_path.call_count, 1)

    def test_patch_is_bounded_and_marks_truncation(self):
        event = build_edit_event("a.py", "x = 1\n", "x = '" + ("v" * 70000) + "'\n", observed_at="t")
        self.assertLessEqual(len(event["patch"]), 65536)
        self.assertTrue(event["patch_truncated"])

    def test_journal_appends_without_replacing_prior_events(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "continuity" / "edit_journal.jsonl"
            first = build_edit_event("a.py", None, "x=1", observed_at="t")
            second = build_edit_event("a.py", "x=1", "x=2", observed_at="u")
            append_edit_event(path, first)
            append_edit_event(path, second)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([row["event_id"] for row in rows], [first["event_id"], second["event_id"]])

    def test_query_adapter_reads_journal_and_surfaces_corrupt_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".pecs" / "continuity" / "edit_journal.jsonl"
            append_edit_event(path, build_edit_event("a.py", None, "x=1", observed_at="t"))
            adapter = PECSProQueryAdapter(root)
            result = adapter.edit_journal_lookup()
            self.assertEqual(result["source_state"], "available")
            self.assertEqual(result["event_count"], 1)
            selected = adapter.edit_journal_lookup(
                [result["events"][0]["event_id"], "missing"]
            )
            self.assertEqual(selected["selection"], "explicit_event_ids")
            self.assertEqual(selected["total_event_count"], 1)
            self.assertEqual(selected["event_count"], 1)

            with path.open("a", encoding="utf-8") as stream:
                stream.write("{broken}\n")
            with self.assertRaisesRegex(ValueError, "line 2"):
                adapter.edit_journal_lookup()


if __name__ == "__main__":
    unittest.main()

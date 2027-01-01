from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from integrations.pecs_context_validation import ProjectionEvidence
from integrations.pecs_pro_query_adapter import PECSProQueryAdapter
from integrations.pecs_service_facade import PECSServiceFacade
from pecs_pro.artifact_provenance import _artifact_records, currentness_status
from pecs_pro.daemon_authority import WorkspaceAuthority
from pecs_pro.secure_fs import ManagedArtifactReadError, read_workspace_artifact
from pecs_query.explain import explain_query
from pecs_query.pipeline import PECSQueryPipeline


class ManagedArtifactReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / ".pecs" / "continuity").mkdir(parents=True)

    def _symlink(self, link: Path, target: Path, *, is_dir: bool = False):
        try:
            link.symlink_to(target, target_is_directory=is_dir)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is unavailable: {type(exc).__name__}")

    def test_reads_regular_workspace_artifact_and_returns_same_file_metadata(self):
        path = self.root / ".pecs" / "continuity" / "sample.json"
        path.write_bytes(b'{"ok":true}')

        data, metadata = read_workspace_artifact(
            self.root, ".pecs/continuity/sample.json", max_bytes=32,
        )

        self.assertEqual(data, b'{"ok":true}')
        self.assertEqual(metadata.st_size, len(data))
        self.assertEqual(metadata.st_ino, path.stat().st_ino)

    def test_rejects_traversal_and_paths_outside_managed_artifact_tree(self):
        for relative in (
            "../outside.json", ".pecs/../outside.json", "other/config.json",
            "/tmp/outside.json", ".pecs/C:stream.json",
        ):
            with self.subTest(relative=relative), self.assertRaises(ManagedArtifactReadError):
                read_workspace_artifact(self.root, relative, max_bytes=32)

    def test_rejects_leaf_symlink(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-outside")
        outside.write_bytes(b"secret")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        link = self.root / ".pecs" / "continuity" / "linked.json"
        self._symlink(link, outside)

        with self.assertRaises(ManagedArtifactReadError):
            read_workspace_artifact(self.root, ".pecs/continuity/linked.json", max_bytes=32)

    def test_rejects_intermediate_symlink_escape(self):
        outside_dir = Path(self.temp.name).parent / (Path(self.temp.name).name + "-outside-dir")
        outside_dir.mkdir()
        (outside_dir / "sample.json").write_bytes(b"secret")
        self.addCleanup(lambda: outside_dir.rmdir())
        self.addCleanup(lambda: (outside_dir / "sample.json").unlink(missing_ok=True))
        continuity = self.root / ".pecs" / "continuity"
        continuity.rename(self.root / ".pecs" / "continuity-original")
        self._symlink(continuity, outside_dir, is_dir=True)

        with self.assertRaises(ManagedArtifactReadError):
            read_workspace_artifact(self.root, ".pecs/continuity/sample.json", max_bytes=32)

    def test_rejects_oversized_file_at_size_and_read_boundaries(self):
        path = self.root / ".pecs" / "continuity" / "large.json"
        path.write_bytes(b"12345")
        with self.assertRaises(ManagedArtifactReadError):
            read_workspace_artifact(self.root, ".pecs/continuity/large.json", max_bytes=4)
        data, _metadata = read_workspace_artifact(
            self.root, ".pecs/continuity/large.json", max_bytes=5,
        )
        self.assertEqual(data, b"12345")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes are unavailable")
    def test_rejects_fifo_without_blocking(self):
        fifo = self.root / ".pecs" / "continuity" / "events.jsonl"
        os.mkfifo(fifo)
        with self.assertRaises(ManagedArtifactReadError):
            read_workspace_artifact(self.root, ".pecs/continuity/events.jsonl", max_bytes=32)

    def test_currentness_marker_and_core_indexes_reject_symlink_sources(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-marker.json")
        outside.write_text('{"producer":{"fingerprint":"forged"}}', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        (self.root / ".pecs" / "producer_currentness.json").symlink_to(outside)
        self._symlink(self.root / ".pecs" / "locality_index.json", outside)
        (self.root / ".pecs" / "topology_compact.json").write_text('{"nodes":[]}', encoding="utf-8")

        status = currentness_status(self.root, self.root)
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "marker unavailable or invalid")
        with self.assertRaises(RuntimeError):
            _artifact_records(self.root / ".pecs")

    def test_daemon_authority_reader_rejects_a_linked_record(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-authority.json")
        outside.write_text('{"pid":123,"workspace_root":"outside"}', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        self._symlink(self.root / ".pecs" / "daemon_authority.json", outside)

        self.assertEqual(WorkspaceAuthority.active_record(self.root), {})

    def test_history_index_symlink_is_unavailable_not_empty(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-history.json")
        outside.write_text('{"threads":[],"messages":[]}', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        history = self.root / ".pecs" / "continuity" / "conversation_history_index.json"
        self._symlink(history, outside)

        adapter = PECSProQueryAdapter(self.root, no_write=True)
        result = adapter.conversation_history_lookup()

        self.assertTrue(adapter.conversation_history_index_present)
        self.assertEqual(result["source_state"], "index_unavailable")
        self.assertEqual(result["events"], [])
        self.assertNotIn("threads", result)

    def test_validation_artifact_symlink_does_not_supply_runtime_evidence(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-topology.json")
        outside.write_text('{"runtime_evidence":[{"node_id":"secret"}]}', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        topology = self.root / ".pecs" / "continuity" / "active_topology.json"
        topology.symlink_to(outside)

        evidence = ProjectionEvidence(self.root)
        value = evidence.active_topology

        self.assertEqual(value, {})
        self.assertEqual(evidence.artifact_status["continuity/active_topology.json"]["state"], "unavailable")
        self.assertNotIn("runtime_evidence", value)

    def test_query_pipeline_and_explainer_do_not_load_symlinked_indexes(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-index.json")
        outside.write_text('{"injected":"sentinel"}', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        self._symlink(self.root / ".pecs" / "locality_index.json", outside)

        pipeline = PECSQueryPipeline(self.root)
        self.assertIsNone(pipeline._load_json("locality_index.json"))
        self.assertEqual(pipeline.artifact_read_status["locality_index.json"]["state"], "unavailable")
        self.assertNotIn("injected", repr(explain_query(self.root, "feature locality")))
        explanation = explain_query(self.root, "feature locality")
        self.assertEqual(explanation["artifact_states"]["locality_index"]["state"], "unavailable")

    def test_unsafe_child_artifact_is_invalid_not_missing_index_fallback(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-locality.json")
        outside.write_text('{"foreign":"workspace"}', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        self._symlink(self.root / ".pecs" / "locality_index.json", outside)

        facade = PECSServiceFacade(self.root)
        health = facade.health()
        summary = facade._source_index_summary(health)

        self.assertEqual(summary["state"], "invalid")
        self.assertIn("locality_index.json", summary["unavailable_artifacts"])
        self.assertNotIn("locality_index.json", summary["missing_artifacts"])

    def test_runtime_activation_symlink_is_reported_unavailable(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-runtime.jsonl")
        outside.write_text('{"node_id":"secret"}\n', encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        self._symlink(self.root / ".pecs" / "runtime_activation.jsonl", outside)

        result = ProjectionEvidence(self.root).runtime_activation_context_for_target(
            {"node_id": "candidate"}
        )

        self.assertEqual(result["state"], "unavailable")
        self.assertNotIn("secret", repr(result))


if __name__ == "__main__":
    unittest.main()

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pecs_pro.artifact_provenance import (
    currentness_status,
    producer_identity,
    publish_currentness,
)


class ArtifactProvenanceTests(unittest.TestCase):
    def _write_core_artifacts(self, root: Path) -> None:
        artifact_dir = root / ".pecs"
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "locality_index.json").write_text(
            json.dumps({"PECS_ID:example": {"file": "example.py"}}), encoding="utf-8"
        )
        (artifact_dir / "topology_compact.json").write_text(
            json.dumps({"entrypoints": ["PECS_ID:example"], "edges": []}), encoding="utf-8"
        )

    def test_external_artifact_change_invalidates_marker(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._write_core_artifacts(root)
            publish_currentness(root, Path.cwd())
            topology = root / ".pecs" / "topology_compact.json"
            topology.write_text(json.dumps({"entrypoints": [], "edges": ["changed"]}), encoding="utf-8")
            self.assertFalse(currentness_status(root, Path.cwd())["current"])

    def test_interrupted_marker_publication_never_certifies_new_pair(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._write_core_artifacts(root)
            with patch("pecs_pro.artifact_provenance.os.replace", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    publish_currentness(root, Path.cwd())
            self.assertFalse((root / ".pecs" / "producer_currentness.json").exists())
            self.assertFalse(currentness_status(root, Path.cwd())["current"])

    def test_repeated_publication_remains_coherent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._write_core_artifacts(root)
            first = publish_currentness(root, Path.cwd())
            second = publish_currentness(root, Path.cwd())
            self.assertEqual(first["artifacts"], second["artifacts"])
            self.assertTrue(currentness_status(root, Path.cwd())["current"])

    def test_edit_journal_implementation_participates_in_producer_identity(self):
        repo_root = Path.cwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            copied_root = Path(tmpdir)
            for relative in (
                "run_pecs_pro.py",
                "runtime/daemon/workspace_continuity_daemon.py",
                "integrations/edit_journal.py",
                "topology/indexing/locality_index.py",
                "pecs_pro/artifact_provenance.py",
                "pecs_pro/daemon_authority.py",
            ):
                target = copied_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(repo_root / relative, target)

            first = producer_identity(copied_root)
            journal = copied_root / "integrations" / "edit_journal.py"
            journal.write_text(journal.read_text(encoding="utf-8") + "\n# changed\n")
            second = producer_identity(copied_root)

        self.assertNotEqual(first["fingerprint"], second["fingerprint"])


if __name__ == "__main__":
    unittest.main()

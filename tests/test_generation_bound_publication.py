"""Generation-bound publication transaction tests.

These prove the currentness marker commits *which* maintenance transaction
published the locality/topology pair (authority generation + lease) together
with *what* was published (artifact identities), and that the persistent daemon
cannot start before the maintenance transaction is verified.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import workspace_bridge_cli
from pecs_pro.artifact_provenance import currentness_status, publish_currentness
from pecs_pro.daemon_authority import WorkspaceAuthority
from run_pecs_pro import PECSProRuntime
from runtime.daemon.workspace_continuity_daemon import WorkspaceContinuityDaemon

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_core(workspace_root: Path, locality_payload=None, topology_payload=None) -> None:
    pecs_dir = workspace_root / ".pecs"
    pecs_dir.mkdir(parents=True, exist_ok=True)
    (pecs_dir / "locality_index.json").write_text(
        json.dumps(locality_payload or {"PECS_ID:module.example": {"file": "example.py"}}),
        encoding="utf-8",
    )
    (pecs_dir / "topology_compact.json").write_text(
        json.dumps(topology_payload or {"entrypoints": ["PECS_ID:module.example"], "edges": []}),
        encoding="utf-8",
    )


def _authority(workspace_root: Path, generation: int, lease_id: str = "lease-1") -> dict:
    return {
        "lease_id": lease_id,
        "generation": generation,
        "kind": "maintenance",
        "workspace_root": str(workspace_root),
        "pid": 1,
        "process_start_identity": "start-1",
    }


class ArtifactGenerationBoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace_root = Path(self.temp.name).resolve()
        _write_core(self.workspace_root)

    def _verify(self, expected_authority, require=True):
        return currentness_status(
            self.workspace_root,
            REPO_ROOT,
            expected_authority=expected_authority,
            require_authority=require,
        )

    def test_A_changed_artifacts_commit_under_generation(self):
        authority = _authority(self.workspace_root, 100)
        publish_currentness(self.workspace_root, REPO_ROOT, authority=authority)
        self.assertTrue(self._verify(authority)["current"])

    def test_B_byte_identical_artifacts_commit_under_new_generation(self):
        locality = (self.workspace_root / ".pecs" / "locality_index.json").read_bytes()
        topology = (self.workspace_root / ".pecs" / "topology_compact.json").read_bytes()

        first = _authority(self.workspace_root, 1)
        marker_first = publish_currentness(self.workspace_root, REPO_ROOT, authority=first)
        self.assertTrue(self._verify(first)["current"])

        second = _authority(self.workspace_root, 2)
        marker_second = publish_currentness(self.workspace_root, REPO_ROOT, authority=second)
        self.assertEqual(
            (self.workspace_root / ".pecs" / "locality_index.json").read_bytes(), locality
        )
        self.assertEqual(
            (self.workspace_root / ".pecs" / "topology_compact.json").read_bytes(), topology
        )
        self.assertEqual(marker_first["artifacts"], marker_second["artifacts"])
        self.assertNotEqual(marker_second["authority"]["generation"], first["generation"])
        self.assertTrue(self._verify(second)["current"])

    def test_C_prior_identical_hashes_old_generation_fails_proof(self):
        prior = _authority(self.workspace_root, 1)
        publish_currentness(self.workspace_root, REPO_ROOT, authority=prior)
        # Same artifacts, but a new transaction generation requires a new commit.
        new_generation = _authority(self.workspace_root, 2)
        status = self._verify(new_generation)
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "authority generation mismatch")

    def test_D_marker_without_maintenance_authority_fails(self):
        publish_currentness(self.workspace_root, REPO_ROOT)
        status = self._verify(_authority(self.workspace_root, 1))
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "marker has no maintenance authority")

    def test_E_wrong_lease_id_fails(self):
        publish_currentness(
            self.workspace_root, REPO_ROOT, authority=_authority(self.workspace_root, 5, "lease-a")
        )
        status = self._verify(_authority(self.workspace_root, 5, "lease-b"))
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "authority lease_id mismatch")

    def test_F_wrong_generation_fails(self):
        publish_currentness(
            self.workspace_root, REPO_ROOT, authority=_authority(self.workspace_root, 7)
        )
        status = self._verify(_authority(self.workspace_root, 8))
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "authority generation mismatch")

    def test_G_wrong_producer_fingerprint_fails(self):
        authority = _authority(self.workspace_root, 1)
        publish_currentness(self.workspace_root, REPO_ROOT, authority=authority)
        marker_path = self.workspace_root / ".pecs" / "producer_currentness.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["producer"]["fingerprint"] = "0" * 64
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        status = self._verify(authority)
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "producer fingerprint mismatch")

    def test_H_locality_hash_mismatch_fails(self):
        authority = _authority(self.workspace_root, 1)
        publish_currentness(self.workspace_root, REPO_ROOT, authority=authority)
        (self.workspace_root / ".pecs" / "locality_index.json").write_text(
            json.dumps({"PECS_ID:other": {"file": "other.py"}}), encoding="utf-8"
        )
        status = self._verify(authority)
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "artifact identity mismatch")

    def test_I_topology_hash_mismatch_fails(self):
        authority = _authority(self.workspace_root, 1)
        publish_currentness(self.workspace_root, REPO_ROOT, authority=authority)
        (self.workspace_root / ".pecs" / "topology_compact.json").write_text(
            json.dumps({"entrypoints": [], "edges": ["changed"]}), encoding="utf-8"
        )
        status = self._verify(authority)
        self.assertFalse(status["current"])
        self.assertEqual(status["reason"], "artifact identity mismatch")

    def test_P_legacy_authority_less_marker_remains_current(self):
        publish_currentness(self.workspace_root, REPO_ROOT)
        self.assertTrue(currentness_status(self.workspace_root, REPO_ROOT)["current"])


class DaemonTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace_root = Path(self.temp.name).resolve()
        (self.workspace_root / "main_app.py").write_text("print('one')\n", encoding="utf-8")
        components = PECSProRuntime(workspace_root=self.workspace_root).initialize()
        self.daemon = WorkspaceContinuityDaemon(
            workspace_root=self.workspace_root,
            runtime_session=components["runtime_session"],
            compact_builder=components["compact_builder"],
        )
        self.addCleanup(self.daemon._release_workspace_authority)

    def _marker_path(self) -> Path:
        return self.workspace_root / ".pecs" / "producer_currentness.json"

    def _verify(self, authority):
        return currentness_status(
            self.workspace_root,
            self.daemon._producer_repo_root(),
            expected_authority=authority,
            require_authority=True,
        )

    def test_transaction_commits_generation_bound_marker(self):
        marker = self.daemon.run_maintenance_publication()
        self.assertIsInstance(marker.get("authority"), dict)
        self.assertTrue(self._verify(marker["authority"])["current"])
        self.assertTrue(self._marker_path().exists())

    def test_successive_transactions_advance_generation(self):
        first = self.daemon.run_maintenance_publication()
        second = self.daemon.run_maintenance_publication()
        self.assertNotEqual(second["authority"]["generation"], first["authority"]["generation"])
        self.assertTrue(self._verify(second["authority"])["current"])

    def test_J_interrupted_before_topology_leaves_no_commit(self):
        original = self.daemon._write_json

        def flaky(name, data):
            if name == "topology_compact.json":
                raise RuntimeError("interrupted after locality")
            return original(name, data)

        with patch.object(self.daemon, "_write_json", flaky):
            with self.assertRaises(RuntimeError):
                self.daemon.run_maintenance_publication()
        self.assertFalse(self._marker_path().exists())

    def test_K_interrupted_before_marker_leaves_no_commit(self):
        with patch(
            "runtime.daemon.workspace_continuity_daemon.publish_currentness",
            side_effect=RuntimeError("interrupted before marker"),
        ):
            with self.assertRaises(RuntimeError):
                self.daemon.run_maintenance_publication()
        self.assertFalse(self._marker_path().exists())

    def test_L_failed_generation_verification_rolls_back_marker(self):
        with patch(
            "runtime.daemon.workspace_continuity_daemon.currentness_status",
            return_value={"current": False, "reason": "forced failure"},
        ):
            with self.assertRaises(RuntimeError):
                self.daemon.run_maintenance_publication()
        self.assertFalse(self._marker_path().exists())

    def test_M_second_authority_cannot_acquire_during_maintenance(self):
        observed = {}
        original = self.daemon._rebuild_runtime_topology

        def probe():
            competitor = WorkspaceAuthority(
                self.workspace_root, self.daemon._producer_repo_root(), "daemon"
            )
            observed["acquired"] = competitor.acquire("probe")
            return original()

        with patch.object(self.daemon, "_rebuild_runtime_topology", probe):
            self.daemon.run_maintenance_publication()
        self.assertFalse(observed["acquired"])


class _FakeRuntime:
    def __init__(self, workspace_root=None):
        self.workspace_root = workspace_root

    def initialize(self):
        return {"runtime_session": object(), "compact_builder": object()}


class ProducerRefreshOrderingTests(unittest.TestCase):
    """The persistent daemon may only start after maintenance verification."""

    def _run(self, events, fail=False):
        marker = {"authority": {"generation": 1, "lease_id": "l"}}

        class FakeDaemon:
            def __init__(self, **kwargs):
                pass

            def run_maintenance_publication(self):
                events.append("acquire")
                events.append("build-locality")
                events.append("build-topology")
                events.append("publish-marker")
                events.append("verify-marker")
                events.append("release")
                if fail:
                    raise RuntimeError("maintenance failed")
                return marker

        with patch("run_pecs_pro.PECSProRuntime", _FakeRuntime), patch(
            "runtime.daemon.workspace_continuity_daemon.WorkspaceContinuityDaemon", FakeDaemon
        ), patch(
            "pecs_pro.daemon_authority.discover_workspace_daemons", return_value=[object()]
        ), patch(
            "workspace_bridge_cli._stop_workspace_daemon",
            side_effect=lambda ws: events.append("stop"),
        ), patch(
            "workspace_bridge_cli._start_workspace_daemon",
            side_effect=lambda ws: events.append("start"),
        ):
            return workspace_bridge_cli._run_producer_topology_refresh(
                Path(tempfile.mkdtemp())
            )

    def test_section7_transaction_is_ordered_before_daemon_start(self):
        events: list = []
        self._run(events)
        self.assertEqual(
            events,
            [
                "stop",
                "acquire",
                "build-locality",
                "build-topology",
                "publish-marker",
                "verify-marker",
                "release",
                "start",
            ],
        )

    def test_N_verification_precedes_replacement_daemon_start(self):
        events: list = []
        self._run(events)
        self.assertLess(events.index("verify-marker"), events.index("start"))

    def test_O_failed_maintenance_does_not_start_replacement_daemon(self):
        events: list = []
        with self.assertRaises(RuntimeError):
            self._run(events, fail=True)
        self.assertNotIn("start", events)


if __name__ == "__main__":
    unittest.main()

"""Public status must subordinate legacy PID files to workspace authority."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pecs_pro.daemon_authority import authoritative_daemon_status


class StatusAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / ".pecs").mkdir()
        self.authority = {
            "lease_id": "lease", "generation": 42, "kind": "daemon",
            "workspace_root": str(self.root), "pid": 101,
            "process_start_identity": "start-101", "acquired_at_ns": 1_000,
        }

    def write_authority(self, authority=None):
        (self.root / ".pecs" / "daemon_authority.json").write_text(json.dumps(authority or self.authority))

    def health(self, **changes):
        result = {"status": "healthy", "workspace_root": str(self.root), "pid": 101,
                  "authority_current": True, "workspace_authority": self.authority,
                  "producer_currentness": {"current": True}, "last_health_update": 1.0}
        result.update(changes)
        return result

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=True)
    def test_valid_lease_overrides_stale_legacy_pid(self, _same):
        self.write_authority()
        (self.root / ".pecs" / "daemon.pid").write_text("999999")
        self.assertTrue(authoritative_daemon_status(self.root, self.health())["running"])

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=True)
    def test_valid_lease_rejects_stale_daemon_state_health(self, _same):
        self.write_authority()
        (self.root / ".pecs" / "daemon_state.json").write_text('{"pid": 999999}')
        self.assertFalse(authoritative_daemon_status(self.root, self.health(status="unhealthy"))["running"])

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=False)
    def test_dead_lease_owner_cannot_report_running(self, _same):
        self.write_authority()
        self.assertFalse(authoritative_daemon_status(self.root, self.health())["running"])

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=False)
    def test_pid_reuse_cannot_report_running(self, _same):
        self.write_authority()
        self.assertFalse(authoritative_daemon_status(self.root, self.health())["running"])

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=True)
    def test_stale_health_cannot_certify_new_lease(self, _same):
        self.write_authority()
        self.assertFalse(authoritative_daemon_status(self.root, self.health(last_health_update=0.0))["running"])

    def test_no_lease_defers_to_legacy_status_path(self):
        result = authoritative_daemon_status(self.root, self.health())
        self.assertFalse(result["authority_present"])
        self.assertFalse(result["running"])

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=True)
    def test_different_workspace_lease_cannot_affect_status(self, _same):
        self.write_authority({**self.authority, "workspace_root": "/another/workspace"})
        self.assertFalse(authoritative_daemon_status(self.root, self.health())["running"])

    @patch("pecs_pro.daemon_authority.process_is_same", return_value=True)
    def test_normal_current_daemon_is_running(self, _same):
        self.write_authority()
        result = authoritative_daemon_status(self.root, self.health())
        self.assertTrue(result["running"])
        self.assertEqual(result["pid"], 101)


if __name__ == "__main__":
    unittest.main()

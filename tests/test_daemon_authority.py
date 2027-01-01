import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pecs_pro.daemon_authority import (
    WorkspaceAuthority,
    _is_daemon_command_for_workspace,
    authoritative_daemon_status,
    authority_lock_is_held,
    canonical_workspace,
)


class WorkspaceAuthorityTests(unittest.TestCase):
    def test_second_authority_cannot_acquire_same_workspace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            first = WorkspaceAuthority(root, Path.cwd(), "daemon")
            second = WorkspaceAuthority(root, Path.cwd(), "daemon")
            self.assertTrue(first.acquire("producer"))
            self.assertFalse(second.acquire("producer"))
            first.release()
            self.assertTrue(second.acquire("producer"))
            second.release()

    def test_equivalent_paths_share_one_authority(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            alias = root.parent / f"{root.name}-alias"
            alias.symlink_to(root, target_is_directory=True)
            first = WorkspaceAuthority(root, Path.cwd(), "daemon")
            second = WorkspaceAuthority(alias, Path.cwd(), "daemon")
            self.assertEqual(canonical_workspace(root), canonical_workspace(alias))
            self.assertTrue(first.acquire("producer"))
            self.assertFalse(second.acquire("producer"))
            first.release()

    def test_unquoted_workspace_path_with_spaces_is_discovered(self):
        workspace = Path("/Users/example/auto OCR app")
        command = "/usr/bin/python pecs-pro-daemon /Users/example/auto OCR app"
        self.assertTrue(_is_daemon_command_for_workspace(command, workspace))

    def test_live_authority_lock_is_running_without_pid_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            authority = WorkspaceAuthority(root, Path.cwd(), "daemon")
            self.assertTrue(authority.acquire("producer"))
            try:
                self.assertTrue(authority_lock_is_held(root))
                health = {
                    "status": "healthy",
                    "workspace_root": str(canonical_workspace(root)),
                    "pid": authority.record["pid"],
                    "authority_current": True,
                    "workspace_authority": authority.record,
                    "last_health_update": authority.record["acquired_at_ns"] / 1_000_000_000 + 1,
                    "producer_currentness": {"current": True},
                }
                status = authoritative_daemon_status(root, health)
                self.assertTrue(status["authority_present"])
                self.assertTrue(status["running"])
                self.assertEqual(status["pid"], authority.record["pid"])
                self.assertEqual(
                    status["reason"],
                    "verified authority lock and matching health generation",
                )
            finally:
                authority.release()

    def test_authority_lock_probe_opens_read_only_and_detects_live_lock(self):
        if __import__("os").name == "nt":
            self.skipTest("Windows process identity is used instead of lock-file probing")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            authority = WorkspaceAuthority(root, Path.cwd(), "daemon")
            self.assertTrue(authority.acquire("producer"))
            try:
                from pecs_pro.secure_fs import _open_posix_artifact

                with patch(
                    "pecs_pro.secure_fs._open_posix_artifact",
                    wraps=_open_posix_artifact,
                ) as secure_open:
                    self.assertTrue(authority_lock_is_held(root))
                secure_open.assert_called_once()
                self.assertEqual(
                    secure_open.call_args.args[1],
                    (".pecs", "daemon.authority.lock"),
                )
            finally:
                authority.release()


if __name__ == "__main__":
    unittest.main()

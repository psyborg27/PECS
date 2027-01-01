"""Workspace daemon identity isolation.

A daemon for workspace A must never match workspace B merely because the PECS
executable itself resides under B.  Identity comes from the daemon's workspace
argument, not from a substring of the command line.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from pecs_pro.daemon_authority import (
    _is_daemon_command_for_workspace,
    discover_workspace_daemons,
    terminate_workspace_daemons,
)

PECS_REPO = Path("/Users/example/Developer/PECS")
AUTOTOC = Path("/Users/example/Projects/Auto-TOC")
MARKITDOWN = Path("/Users/example/Projects/AnotherProject")
EXE = "/Users/example/Developer/PECS/.venv/bin/pecs-pro-daemon"


def _ps_command(workspace: str) -> str:
    return f"/Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python {EXE} {workspace}"


class WorkspaceDaemonIsolationTests(unittest.TestCase):
    def test_1_executable_under_repo_does_not_match_repo_workspace(self):
        command = _ps_command(str(AUTOTOC))
        self.assertFalse(_is_daemon_command_for_workspace(command, PECS_REPO))

    def test_2_same_process_matches_its_own_workspace(self):
        command = _ps_command(str(AUTOTOC))
        self.assertTrue(_is_daemon_command_for_workspace(command, AUTOTOC))

    def test_3_two_workspaces_sharing_one_executable_are_distinguishable(self):
        repo_daemon = _ps_command(str(PECS_REPO))
        autotoc_daemon = _ps_command(str(AUTOTOC))
        self.assertTrue(_is_daemon_command_for_workspace(repo_daemon, PECS_REPO))
        self.assertFalse(_is_daemon_command_for_workspace(repo_daemon, AUTOTOC))
        self.assertTrue(_is_daemon_command_for_workspace(autotoc_daemon, AUTOTOC))
        self.assertFalse(_is_daemon_command_for_workspace(autotoc_daemon, PECS_REPO))

    def test_4_workspace_paths_with_spaces(self):
        self.assertTrue(_is_daemon_command_for_workspace(_ps_command(str(MARKITDOWN)), MARKITDOWN))
        self.assertFalse(_is_daemon_command_for_workspace(_ps_command(str(MARKITDOWN)), PECS_REPO))

    def test_5_prefix_and_suffix_names_do_not_cross_match(self):
        base = "/tmp/pepts"
        sibling = "/tmp/pepts-extra"
        self.assertTrue(_is_daemon_command_for_workspace(_ps_command(sibling), Path(sibling)))
        self.assertFalse(_is_daemon_command_for_workspace(_ps_command(sibling), Path(base)))
        self.assertFalse(_is_daemon_command_for_workspace(_ps_command(base), Path(sibling)))
        # suffix collision: .../PECS vs .../PECS-old
        self.assertFalse(
            _is_daemon_command_for_workspace(_ps_command("/Users/example/Developer/PECS-old"), PECS_REPO)
        )

    def test_5b_legacy_module_launcher_form_is_matched(self):
        legacy = f"python -m run_pecs_daemon {AUTOTOC}"
        self.assertTrue(_is_daemon_command_for_workspace(legacy, AUTOTOC))
        self.assertFalse(_is_daemon_command_for_workspace(legacy, PECS_REPO))

    def _ps_payload(self) -> str:
        return (
            f"  111 {_ps_command(str(PECS_REPO))}\n"
            f"  222 {_ps_command(str(AUTOTOC))}\n"
            f"  333 {_ps_command(str(MARKITDOWN))}\n"
            f"  444 python -m run_pecs_daemon {PECS_REPO}\n"
        )

    def test_6_discovery_returns_only_same_workspace_daemons(self):
        class _Result:
            stdout = self._ps_payload()
            returncode = 0

        with patch("pecs_pro.daemon_authority.subprocess.run", return_value=_Result()), patch(
            "pecs_pro.daemon_authority.process_start_identity", return_value="start"
        ):
            found = discover_workspace_daemons(PECS_REPO)
        self.assertEqual(sorted(p.pid for p in found), [111, 444])

    def test_7_termination_selects_all_same_workspace_writers_and_no_others(self):
        class _Result:
            stdout = self._ps_payload()
            returncode = 0

        killed: list[int] = []

        def _same(pid, start_identity):
            return pid not in killed

        with patch("pecs_pro.daemon_authority.subprocess.run", return_value=_Result()), patch(
            "pecs_pro.daemon_authority.process_start_identity", return_value="start"
        ), patch("pecs_pro.daemon_authority.process_is_same", side_effect=_same), patch(
            "pecs_pro.daemon_authority.os.kill", side_effect=lambda pid, sig: killed.append(pid)
        ):
            targets = terminate_workspace_daemons(PECS_REPO)

        self.assertEqual(sorted(p.pid for p in targets), [111, 444])
        self.assertIn(111, killed)
        self.assertIn(444, killed)
        self.assertNotIn(222, killed)  # Auto-TOC daemon untouched
        self.assertNotIn(333, killed)  # MarkItDown daemon untouched


if __name__ == "__main__":
    unittest.main()

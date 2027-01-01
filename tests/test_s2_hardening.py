"""Stage S2 security-hardening regression tests.

Everything runs against disposable temporary workspaces. No production
workspace, reference workspace, history, or forensic log is read or written.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from append_ai_chat_history import _normalize_payload, _write_json_atomically
from integrations import pecs_forensic_logger as forensic
from integrations.pecs_mcp_server import _dispatch, _handle_tools_call
from integrations.pecs_service_facade import PECSServiceFacade
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.conversation_history import (
    build_index,
    candidate_history_evidence_by_node,
)
from pecs_pro.interprocess_lock import LockTimeoutError, history_lock
from pecs_pro.secure_fs import atomic_write_text, ensure_private_dir
from runtime.runtime_telemetry import RuntimeTelemetryEmitter
from runtime.workspace.workspace_scanner import WorkspaceScanner
from scripts.export_workspace_continuity import export_workspace_continuity
from workspace_bridge_cli import _write_cli_output


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _ProjectionFixture:
    """Minimal but valid workspace that produces one runtime target."""

    LIVE = "class MarkerTarget:\n    def run(self):\n        return 1\n"

    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="pecs-s2-")
        self.root = Path(self._temp.name).resolve()
        live = self.root / "live.py"
        live.write_text(self.LIVE, encoding="utf-8")
        pecs = self.root / ".pecs"
        (pecs / "continuity").mkdir(parents=True)
        (pecs / "locality_index.json").write_text(
            json.dumps(
                {
                    "PECS_ID:live": {
                        "file": "live.py",
                        "class": "MarkerTarget",
                        "method": "run",
                        "runtime_zone": "general_runtime",
                        "source_sha256": _sha(self.LIVE),
                    }
                }
            ),
            encoding="utf-8",
        )
        (pecs / "topology_compact.json").write_text(
            json.dumps(
                {
                    "entrypoints": ["PECS_ID:live"],
                    "edges": [],
                    "workspace_metadata": {
                        "workspace_root": str(self.root),
                        "workspace_id": "s2-fixture",
                    },
                }
            ),
            encoding="utf-8",
        )
        (pecs / "continuity" / "engineering_continuity_state.json").write_text(
            json.dumps(
                {
                    "schema": "pecs.engineering_continuity.v1",
                    "active_engineering_chains": [],
                    "updated_at": "",
                }
            ),
            encoding="utf-8",
        )
        (pecs / "continuity" / "active_topology.json").write_text(
            json.dumps({"active_runtime_zones": ["general_runtime"]}), encoding="utf-8"
        )

    def cleanup(self) -> None:
        self._temp.cleanup()

    def purge_volatile(self) -> None:
        """Drop diagnostic stores created by a warm-up consultation."""
        shutil.rmtree(self.root / "telemetry", ignore_errors=True)
        shutil.rmtree(self.root / ".pecs" / "logs", ignore_errors=True)

    def snapshot(self) -> dict:
        state = {}
        for path in self.root.rglob("*"):
            rel = path.relative_to(self.root).as_posix()
            if path.is_dir():
                state[rel + "/"] = ("dir", _mode(path))
            elif path.is_file():
                state[rel] = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size)
        return state


class PermissionTests(unittest.TestCase):
    def test_cli_output_is_private_when_new_and_preserves_existing_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "projection.json"
            _write_cli_output(path, "{}")
            self.assertEqual(_mode(path), 0o600)
            os.chmod(path, 0o640)
            _write_cli_output(path, "{\"updated\": true}")
            self.assertEqual(_mode(path), 0o640)

    def test_forensic_log_dir_and_file_are_private(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            forensic.append_consultation_record(ws, {"request_id": "r1"})
            log_dir = ws / ".pecs" / "logs"
            log = log_dir / "forensic_query_consultations.jsonl"
            self.assertEqual(_mode(log_dir), 0o700)
            self.assertEqual(_mode(log), 0o600)

    def test_telemetry_dir_and_file_are_private(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            emitter = RuntimeTelemetryEmitter(ws)
            emitter.emit_runtime_event(subsystem="T", event="e", payload={"query": "q"})
            telemetry_dir = ws / "telemetry" / "runtime_jsonl"
            self.assertEqual(_mode(telemetry_dir), 0o700)
            files = list(telemetry_dir.glob("*.jsonl"))
            self.assertEqual(len(files), 1)
            self.assertEqual(_mode(files[0]), 0o600)

    def test_new_atomic_file_is_private_and_existing_mode_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            new_file = root / "new.json"
            atomic_write_text(new_file, "{}")
            self.assertEqual(_mode(new_file), 0o600)

            existing = root / "existing.json"
            existing.write_text("old", encoding="utf-8")
            os.chmod(existing, 0o640)
            atomic_write_text(existing, "new")
            self.assertEqual(_mode(existing), 0o640)
            self.assertEqual(existing.read_text(encoding="utf-8"), "new")

    def test_forensic_rotation_preserves_file_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            log_dir = ensure_private_dir(ws / ".pecs" / "logs")
            log = log_dir / "forensic_query_consultations.jsonl"
            log.write_text("x" * 32, encoding="utf-8")
            os.chmod(log, 0o640)
            with patch.object(forensic, "FORENSIC_LOG_MAX_BYTES", 8):
                forensic._rotate(log)
            rotated = log.with_name(log.name + ".1")
            self.assertTrue(rotated.exists())
            self.assertEqual(_mode(rotated), 0o640)


class StrictNoWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = _ProjectionFixture()
        self.addCleanup(self.f.cleanup)

    def _consult(self, **kwargs):
        return PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(self.f.root),
            query="MarkerTarget run",
            model_size="medium",
            profile_class="medium",
            query_source="test",
            **kwargs,
        )

    def test_strict_no_write_touches_no_filesystem(self):
        self._consult()  # warm the normal path so imports are resolved
        self.f.purge_volatile()
        before = self.f.snapshot()
        result = self._consult(no_write=True)
        after = self.f.snapshot()
        self.assertEqual(before, after)
        self.assertFalse((self.f.root / "telemetry").exists())
        self.assertFalse((self.f.root / ".pecs" / "logs").exists())
        diagnostic = result["forensic_diagnostic"]
        self.assertFalse(diagnostic["persisted"])
        self.assertTrue(diagnostic["suppressed"])

    def test_default_consult_still_persists_forensics(self):
        self._consult()
        log = self.f.root / ".pecs" / "logs" / "forensic_query_consultations.jsonl"
        self.assertTrue(log.exists())

    def test_no_write_preserves_projection_behaviour(self):
        normal = self._consult(request_id="req-normal")
        suppressed = self._consult(no_write=True, request_id="req-no-write")
        for key in ("runtime_targets", "secondary_neighbors", "status", "schema"):
            self.assertEqual(normal[key], suppressed[key])
        self.assertEqual(normal["pecs_lite_status"], suppressed["pecs_lite_status"])

    def test_cli_no_write_parity(self):
        before = self.f.snapshot()
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        compact_proc = subprocess.run(
            [sys.executable, "-m", "workspace_bridge_cli", "consult", str(self.f.root),
             "--query", "MarkerTarget run", "--no-write"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(compact_proc.returncode, 0, compact_proc.stderr)
        compact = json.loads(compact_proc.stdout)
        self.assertEqual(compact["response_view"], "consumer_summary.v1")
        self.assertLessEqual(len(compact_proc.stdout.encode()), 3000)
        self.assertNotIn("forensic_diagnostic", compact)
        self.assertNotIn("canonical_query", compact)
        proc = subprocess.run(
            [sys.executable, "-m", "workspace_bridge_cli", "consult", str(self.f.root),
             "--query", "MarkerTarget run", "--no-write", "--full-response"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("forensic_diagnostic", proc.stdout)
        self.assertEqual(before, self.f.snapshot())
        self.assertFalse((self.f.root / "telemetry").exists())

    def test_mcp_no_write_parity(self):
        facade = PECSServiceFacade(str(self.f.root))
        before = self.f.snapshot()
        response = _handle_tools_call(
            {"name": "pecs_consult",
             "arguments": {"query": "MarkerTarget run", "strict_no_write": True,
                            "response_view": "compact_ordinary.v2"}},
            facade,
        )
        self.assertFalse(response["isError"], response["content"][0]["text"][:200])
        payload = json.loads(response["content"][0]["text"])
        self.assertEqual(payload["response_view"], "compact_ordinary.v2")
        diagnostics = facade.projection(payload["diagnostics_handle"]["projection_id"])
        self.assertTrue(diagnostics["forensic_diagnostic"]["suppressed"])
        self.assertEqual(before, self.f.snapshot())

    def test_mcp_summary_compaction_no_write_parity(self):
        facade = PECSServiceFacade(str(self.f.root))
        for view in ("consumer_summary.v1", "consumer_summary.v2"):
            before = self.f.snapshot()
            response = _handle_tools_call(
                {"name": "pecs_consult", "arguments": {
                    "query": "MarkerTarget run",
                    "strict_no_write": True,
                    "response_view": view,
                }},
                facade,
            )
            self.assertFalse(response["isError"], response["content"][0]["text"][:200])
            self.assertEqual(before, self.f.snapshot(), view)


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_appends_preserve_every_event(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            (ws / ".pecs").mkdir()
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            procs = [
                subprocess.Popen(
                    [sys.executable, "-m", "append_ai_chat_history", str(ws),
                     "--source", "t", "--event-type", "chat_event",
                     "--message", f"event-{i}"],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for i in range(6)
            ]
            for proc in procs:
                proc.communicate(timeout=120)
                self.assertEqual(proc.returncode, 0)
            history = json.loads((ws / ".pecs" / "ai_chat_history.json").read_text())
            messages = sorted(item["message"] for item in history)
            self.assertEqual(messages, [f"event-{i}" for i in range(6)])

    def test_lock_wait_is_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            with history_lock(ws, timeout=2.0):
                with self.assertRaises(LockTimeoutError):
                    with history_lock(ws, timeout=0.2):
                        pass

    def test_interrupted_write_preserves_original(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ai_chat_history.json"
            path.write_text('[{"event_id": "keep"}]', encoding="utf-8")
            with patch("append_ai_chat_history.os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    _write_json_atomically(path, [{"event_id": "new"}])
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                [{"event_id": "keep"}],
            )


class ImportIntegrityTests(unittest.TestCase):
    def test_boolean_payloads_are_strict_and_missing_values_stay_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for value in (True, False, None):
                payload = _normalize_payload(
                    {"correlation": {"runtime_effect_confirmed": value}}, root
                )
                self.assertIs(
                    payload["correlation"]["runtime_effect_confirmed"], value
                )
            missing = _normalize_payload({}, root)
            self.assertNotIn("runtime_effect_confirmed", missing["correlation"])
            for value in ("true", "false", "0", "1", 0, 1, {}, []):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    _normalize_payload(
                        {"correlation": {"runtime_effect_confirmed": value}}, root
                    )

    def _bundle(self, ws: Path) -> Path:
        path = ws / "bundle.json"
        path.write_text(json.dumps({
            "schema": "pecs.conversation_export.v1",
            "threads": [{
                "source": "reader", "thread_id": "t1", "title": "T",
                "complete": True, "turn_count": 1,
                "events": [{"turn_id": "turn-1", "message_id": "m1", "role": "user",
                            "text": "hello", "ts": 1.0}],
            }],
        }), encoding="utf-8")
        return path

    def test_import_idempotent(self):
        from append_ai_chat_history import import_conversation_bundle
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            bundle = self._bundle(ws)
            self.assertEqual(import_conversation_bundle(ws, bundle)["imported"], 1)
            self.assertEqual(import_conversation_bundle(ws, bundle)["imported"], 0)


class ResourceContainmentTests(unittest.TestCase):
    def test_oversized_forensic_record_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            with patch.object(forensic, "FORENSIC_LOG_MAX_BYTES", 32):
                status = forensic.append_consultation_record(
                    ws, {"request_id": "big", "query": "x" * 200}
                )
            self.assertFalse(status["persisted"])
            self.assertTrue(status["rejected"])
            self.assertFalse(
                (ws / ".pecs" / "logs" / "forensic_query_consultations.jsonl").exists()
            )


class McpErrorSanitizationTests(unittest.TestCase):
    def test_tool_execution_error_hides_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            facade = PECSServiceFacade(str(Path(temp).resolve()))
            with patch.object(
                PECSServiceFacade, "consult",
                side_effect=RuntimeError("failed at /Users/secret/workspace"),
            ):
                response = _handle_tools_call(
                    {"name": "pecs_consult", "arguments": {"query": "q"}}, facade
                )
            text = response["content"][0]["text"]
            self.assertTrue(response["isError"])
            self.assertNotIn("/Users/secret", text)
            payload = json.loads(text)
            self.assertEqual(payload["response_view"], "consumer_summary.v1")
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["candidates"], [])
            self.assertLess(len(text.encode()), 300)
            self.assertNotIn("RuntimeError", text)

    def test_validation_error_code_preserved_and_paths_redacted(self):
        with tempfile.TemporaryDirectory() as temp:
            facade = PECSServiceFacade(str(Path(temp).resolve()))
            response = _dispatch(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": "does_not_exist", "arguments": {}}},
                facade,
            )
            self.assertEqual(response["error"]["code"], -32602)
            self.assertNotIn("/", response["error"]["message"])


class ScannerContainmentTests(unittest.TestCase):
    def test_nested_python_virtual_environment_is_excluded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "app.py").write_text("class App:\n    pass\n")
            environment = root / "venv_autotoc311"
            site_packages = environment / "lib" / "python3.11" / "site-packages"
            site_packages.mkdir(parents=True)
            (environment / "pyvenv.cfg").write_text("home = /usr/bin\n")
            (site_packages / "dependency.py").write_text(
                "class Dependency:\n    pass\n"
            )

            discovered = WorkspaceScanner(root).scan()

            self.assertEqual(
                {path.relative_to(root).as_posix() for path in discovered},
                {"app.py"},
            )

    def test_symlink_escape_and_aliases(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as out:
            root = Path(temp).resolve()
            outside = Path(out).resolve()
            (outside / "secret.py").write_text("class Outside:\n    pass\n")
            (root / "real.py").write_text("class Inside:\n    pass\n")
            (root / "link_out.py").symlink_to(outside / "secret.py")
            (root / "alias.py").symlink_to(root / "real.py")
            (root / "broken.py").symlink_to(root / "missing.py")
            (root / "sub").symlink_to(outside, target_is_directory=True)

            discovered = WorkspaceScanner(root).scan()
            found = {path.name for path in discovered}
            self.assertIn("real.py", found)
            self.assertNotIn("secret.py", found)
            self.assertNotIn("link_out.py", found)
            self.assertNotIn("broken.py", found)
            # alias.py resolves to real.py and must not be indexed twice.
            aliases = [path for path in discovered if path.name in {"real.py", "alias.py"}]
            self.assertEqual(len(aliases), 1)


class OutcomeAuthorityTests(unittest.TestCase):
    def _append_event(
        self, ws: Path, message: str, include_runtime_claim: bool = True
    ) -> None:
        correlation = {"validation_outcome": "accepted"}
        if include_runtime_claim:
            correlation["runtime_effect_confirmed"] = True
        subprocess.run(
            [sys.executable, "-m", "append_ai_chat_history", str(ws),
             "--source", "agent", "--event-type", "chat_event", "--message", message,
             "--correlation-json", json.dumps(correlation)],
            cwd=str(Path(__file__).resolve().parents[1]),
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            check=True, capture_output=True, text=True, timeout=120,
        )

    def test_source_reported_outcome_stays_unverified(self):
        f = _ProjectionFixture()
        self.addCleanup(f.cleanup)
        for _ in range(3):
            self._append_event(f.root, "continuity hydration fix applied")
        export_workspace_continuity(f.root)
        state = json.loads(
            (f.root / ".pecs" / "continuity" / "engineering_continuity_state.json")
            .read_text(encoding="utf-8")
        )
        chains = state["active_engineering_chains"]
        self.assertTrue(chains)
        for chain in chains:
            self.assertEqual(chain.get("independent_verification"), "not_established")
            self.assertEqual(chain.get("outcome_source"), "source_reported")
            self.assertEqual(
                chain.get("runtime_effect_confirmed_source"), "source_reported"
            )
            self.assertNotIn(chain.get("outcome_source"), {"user", "agent"})

    def test_repeated_source_claims_stay_advisory_through_export_and_fusion(self):
        from integrations.pecs_pro_query_adapter import PECSProQueryAdapter

        reported = _ProjectionFixture()
        without_claim = _ProjectionFixture()
        self.addCleanup(reported.cleanup)
        self.addCleanup(without_claim.cleanup)
        for index in range(3):
            message = f"continuity hydration fix applied event {index}"
            self._append_event(reported.root, message, include_runtime_claim=True)
            self._append_event(without_claim.root, message, include_runtime_claim=False)

        export_workspace_continuity(reported.root)
        export_workspace_continuity(without_claim.root)
        states = []
        for fixture in (reported, without_claim):
            state = json.loads(
                (fixture.root / ".pecs" / "continuity" / "engineering_continuity_state.json")
                .read_text(encoding="utf-8")
            )
            chain = max(state["active_engineering_chains"], key=lambda item: item["event_count"])
            states.append(chain)

        claim, unknown = states
        self.assertEqual(claim["event_count"], 3)
        self.assertEqual(claim["continuity_confidence"], 0.86)
        self.assertEqual(claim["validation_accept_count"], 3)
        self.assertEqual(claim["validation_accept_count_source"], "source_reported")
        self.assertEqual(claim["runtime_effect_confirmed"], True)
        self.assertEqual(claim["independent_verification"], "not_established")
        self.assertEqual(
            claim["locality_authority_confidence"],
            unknown["locality_authority_confidence"],
        )
        self.assertEqual(
            claim["continuity_survivability_confidence"],
            unknown["continuity_survivability_confidence"],
        )

        adapter = PECSProQueryAdapter(reported.root)
        fusion = adapter.evidence_fusion_lookup(max_files=128)
        self.assertTrue(fusion["ranked_files"])
        self.assertTrue(all(
            item["tier_scores"]["tier_3_validation"] == 0.0
            for item in fusion["ranked_files"]
        ))
        authority = adapter.engineering_continuity_lookup()
        self.assertFalse(authority["runtime_confirmed_locality"])
        self.assertEqual(authority["runtime_confirmation_claim_state"], "source_reported")

    def test_legacy_invalid_runtime_string_is_unknown_and_reported(self):
        f = _ProjectionFixture()
        self.addCleanup(f.cleanup)
        history_path = f.root / ".pecs" / "ai_chat_history.json"
        history_path.write_text(json.dumps([{
            "event_id": "legacy-invalid-runtime-claim",
            "source": "legacy",
            "event_type": "chat_event",
            "message": "continuity hydration fix applied",
            "ts": 1.0,
            "correlation": {
                "validation_outcome": "accepted",
                "runtime_effect_confirmed": "false",
            },
        }]), encoding="utf-8")
        export_workspace_continuity(f.root)
        state = json.loads(
            (f.root / ".pecs" / "continuity" / "engineering_continuity_state.json")
            .read_text(encoding="utf-8")
        )
        chain = state["active_engineering_chains"][0]
        self.assertIsNone(chain["runtime_effect_confirmed"])
        self.assertIn("runtime_effect_confirmed", chain["invalid_boolean_fields"])
        self.assertEqual(chain["independent_verification"], "not_established")
        self.assertEqual(
            json.loads(history_path.read_text(encoding="utf-8"))[0]["correlation"]["runtime_effect_confirmed"],
            "false",
        )

    def test_runtime_confirmation_alias_is_used_only_when_primary_is_unknown(self):
        f = _ProjectionFixture()
        self.addCleanup(f.cleanup)
        history_path = f.root / ".pecs" / "ai_chat_history.json"
        history_path.write_text(json.dumps([{
            "event_id": "runtime-confirmation-alias",
            "source": "legacy",
            "event_type": "chat_event",
            "message": "continuity hydration fix applied",
            "ts": 1.0,
            "correlation": {
                "runtime_effect_confirmed": None,
                "runtime_confirmation_signal": True,
            },
        }]), encoding="utf-8")

        export_workspace_continuity(f.root)

        state = json.loads(
            (f.root / ".pecs" / "continuity" / "engineering_continuity_state.json")
            .read_text(encoding="utf-8")
        )
        chain = state["active_engineering_chains"][0]
        self.assertIs(chain["runtime_effect_confirmed"], True)
        self.assertEqual(chain["runtime_effect_confirmed_source"], "source_reported")
        self.assertEqual(chain["independent_verification"], "not_established")

    def test_candidate_attribution_is_exact(self):
        index = build_index([{
            "event_type": "conversation_turn", "event_id": "e1",
            "thread_id": "t1", "turn_id": "turn1", "message_id": "m1",
            "role": "user", "source": "reader", "title": "T",
            "message": "panel refresh issue", "ts": 1.0,
            "correlation": {"object_ids": ["PECS_ID:a.A.method"],
                            "validation_outcome": "accepted"},
        }])
        evidence = candidate_history_evidence_by_node(
            index,
            [{"node_id": "PECS_ID:a.A.method", "file": "a.py", "source_sha256": "h"},
             {"node_id": "PECS_ID:b.B.method", "file": "b.py", "source_sha256": "h2"}],
            query="panel refresh",
        )
        self.assertEqual(evidence["PECS_ID:a.A.method"]["state"], "available")
        self.assertEqual(evidence["PECS_ID:b.B.method"]["records"], [])
        record = evidence["PECS_ID:a.A.method"]["records"][0]
        self.assertEqual(record["independent_verification"], "not_established")
        self.assertEqual(record["source_reported_outcome"], "accepted")


class RankingPreservationTests(unittest.TestCase):
    def test_history_attachment_does_not_change_first_projection_ranking(self):
        class EvidenceReader:
            def runtime_evidence_for_target(self, target, source_hash):
                return {"state": "unknown"}

            def runtime_activation_context_for_target(self, target):
                return {"state": "unavailable"}

        projection = {
            "runtime_targets": [
                {"node_id": "PECS_ID:a", "relevance_score": 0.91, "candidate_bound_evidence": {}},
                {"node_id": "PECS_ID:b", "relevance_score": 0.47, "candidate_bound_evidence": {}},
            ]
        }
        before = [
            (item["node_id"], item["relevance_score"])
            for item in projection["runtime_targets"]
        ]
        PECSLiteRuntimeAdapter._attach_candidate_evidence(
            projection,
            EvidenceReader(),
            {
                "PECS_ID:a": {
                    "state": "available", "source_reported_outcome": "accepted",
                    "nearby_chat_context": [{
                        "association_uncertainty": "contextual_proximity_only",
                        "source_pointer": {"message_id": "feedback-message"},
                    }],
                },
                "PECS_ID:b": {"state": "available", "source_reported_outcome": "rejected"},
            },
        )
        after = [
            (item["node_id"], item["relevance_score"])
            for item in projection["runtime_targets"]
        ]
        self.assertEqual(after, before)
        attached = projection["runtime_targets"][0]["candidate_bound_evidence"]["historical_evidence"]
        self.assertEqual(attached["nearby_chat_context"][0]["source_pointer"]["message_id"],
                         "feedback-message")

    def test_projection_is_deterministic_and_unchanged_by_hardening(self):
        f = _ProjectionFixture()
        self.addCleanup(f.cleanup)
        first = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(f.root), query="MarkerTarget run",
            model_size="medium", profile_class="medium", query_source="t", request_id="a",
        )
        second = PECSLiteRuntimeAdapter.build_projection_safe(
            workspace_root=str(f.root), query="MarkerTarget run",
            model_size="medium", profile_class="medium", query_source="t", request_id="b",
        )
        self.assertEqual(first["runtime_targets"], second["runtime_targets"])
        first_metrics = dict(first["metrics"])
        second_metrics = dict(second["metrics"])
        first_metrics.pop("diagnostic_timestamp", None)
        second_metrics.pop("diagnostic_timestamp", None)
        self.assertEqual(first_metrics, second_metrics)


if __name__ == "__main__":
    unittest.main()

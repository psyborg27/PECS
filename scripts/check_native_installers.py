"""Exercise the release installer, history import and upgrade on native runners."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


REPO = Path(__file__).resolve().parents[1]
HISTORY_THREAD = "native-installer-parent-history"
HISTORY_TEXT = "Keep the native installer mapping calibration parent record."
QUERY = "Trace the direct call from open_dialog to calculate_offset."


def run(*command, cwd=REPO, stdin=None, check=True):
    result = subprocess.run(
        [str(part) for part in command],
        cwd=cwd,
        input=stdin,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env={
            **os.environ,
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
            "PYTHONIOENCODING": "utf-8",
        },
        timeout=240,
    )
    if check and result.returncode:
        raise RuntimeError(
            f"{command} exited {result.returncode}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


def pecs(*args, check=True):
    return run(sys.executable, "-m", "workspace_bridge_cli", *args, check=check)


def assert_mcp_service(parent, child, history_expected=False):
    requests = [
        {"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "native-installer-ci", "version": "1"},
        }},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {"name": "pecs_health", "arguments": {}}},
        {"id": 3, "method": "tools/call", "params": {
            "name": "pecs_consult",
            "arguments": {
                "query": QUERY, "source_workspace_root": str(child), "profile": "medium",
                "response_view": "locality_card.v3", "strict_no_write": True,
            },
        }},
        {"id": 4, "method": "tools/call", "params": {
            "name": "pecs_history_audit",
            "arguments": {"thread_ids": [HISTORY_THREAD], "full_text": True},
        }},
    ]
    stdout = run(
        sys.executable, "-m", "integrations.pecs_mcp_server", parent,
        cwd=child, stdin="".join(json.dumps({"jsonrpc": "2.0", **req}) + "\n" for req in requests),
    )
    replies = {reply["id"]: reply for reply in map(json.loads, stdout.splitlines())}
    assert "result" in replies[1], replies[1]
    for request_id in (2, 3, 4):
        assert replies[request_id].get("result", {}).get("isError") is False, replies[request_id]
    health = json.loads(replies[2]["result"]["content"][0]["text"])
    assert Path(health["workspace"]).resolve() == parent, health
    assert health["daemon_running"] and health["daemon_identity_verified"], health
    assert health["retrieval_ready"] and health["workspace_graph_valid"], health
    card = replies[3]["result"]["content"][0]["text"]
    assert all(term in card for term in (
        "nested_child", "Beta 2", "open_dialog", "calculate_offset", "mapping.py:5",
    )), card
    assert "parent_only.py" not in card, card
    if history_expected:
        assert "Parent history: ingested" in card, card
        audit = json.loads(replies[4]["result"]["content"][0]["text"])
        assert audit["indexed_thread_count"] >= 1, audit
        assert any(event["thread_id"] == HISTORY_THREAD for event in audit["events"]), audit
        assert HISTORY_TEXT in json.dumps(audit["events"]), audit


def main():
    with tempfile.TemporaryDirectory(prefix="pecs-native-") as temporary:
        fixture = Path(temporary).resolve()
        parent = fixture / "Parent Project"
        child = parent / "Beta 2"
        child.mkdir(parents=True)
        (child / "mapping.py").write_text(
            "def calculate_offset(page, correction):\n    return page + correction\n\n"
            "def open_dialog():\n    return calculate_offset(6, 2)\n",
            encoding="utf-8",
        )
        (parent / "parent_only.py").write_text(
            "def calculate_offset(page, correction):\n    return page - correction\n",
            encoding="utf-8",
        )
        try:
            print(f"{sys.platform}: starting fresh workspace bootstrap", flush=True)
            if os.name == "nt":
                run(
                    "pwsh", "-NoProfile", "-File", REPO / "install_pecs_workspace.ps1",
                    "-WorkspaceRoot", parent, stdin="y\n",
                )
            else:
                run("bash", REPO / "install_pecs_workspace.sh", parent, stdin=f"{parent}\ny\n")
            verify = json.loads(pecs("verify-workspace", parent, "--json"))
            assert verify["valid"] and verify["summary"]["complete"] >= 39, verify
            assert_mcp_service(parent, child)

            bundle = fixture / "bundle.json"
            bundle.write_text(json.dumps({
                "schema": "pecs.conversation_export.v1",
                "threads": [{
                    "source": "codex", "thread_id": HISTORY_THREAD, "title": "Mapping calibration",
                    "complete": True, "turn_count": 1, "events": [{
                        "turn_id": "turn-1", "message_id": "message-1", "role": "user",
                        "text": HISTORY_TEXT, "ts": 10.0,
                    }],
                }],
            }), encoding="utf-8")
            run(sys.executable, parent / ".pecs/tools/append_ai_chat_history.py", parent,
                "--import-json", bundle, cwd=parent)
            history_path = parent / ".pecs/ai_chat_history.json"
            preserved = json.loads(history_path.read_text(encoding="utf-8"))
            assert any(HISTORY_TEXT in json.dumps(event) for event in preserved), preserved
            with (parent / "AGENTS.md").open("a", encoding="utf-8") as notes:
                notes.write("\n<!-- native-ci-custom-instructions -->\n")

            print(f"{sys.platform}: starting existing workspace upgrade", flush=True)
            reports = pecs("upgrade-workspace", parent, "--repo-root", REPO)
            decoder = json.JSONDecoder()
            while reports.strip():
                report, consumed = decoder.raw_decode(reports.lstrip())
                reports = reports.lstrip()[consumed:]
            assert report["success"], report
            assert report["validation_results"]["daemon_build_identity"], report
            after = json.loads(history_path.read_text(encoding="utf-8"))
            assert all(event in after for event in preserved), after
            assert "native-ci-custom-instructions" in (parent / "AGENTS.md").read_text(encoding="utf-8")
            verify = json.loads(pecs("verify-workspace", parent, "--json"))
            assert verify["valid"] and verify["summary"]["complete"] >= 39, verify
            assert_mcp_service(parent, child, history_expected=True)
            print(f"{sys.platform}: fresh install, upgrade, imported parent history and nested MCP verified")
        except Exception:
            for relative in (".pecs/daemon.log", ".pecs/daemon-stderr.log", ".pecs/daemon_health.json"):
                diagnostic = parent / relative
                if diagnostic.is_file():
                    print(f"{relative}: {diagnostic.read_text(encoding='utf-8', errors='replace')[-4000:]}", flush=True)
            raise
        finally:
            pecs("daemon", "stop", parent, check=False)


if __name__ == "__main__":
    main()

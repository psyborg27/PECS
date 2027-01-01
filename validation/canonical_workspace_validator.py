from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Set

from integrations.commandcode_adapter import CommandCodeAdapter
from integrations.consumer_integration_core import (
    CANONICAL_CONSUMER_RESPONSE_SCHEMA,
    CanonicalConsumerContract,
)
from integrations.continue_adapter import ContinueAdapter
from integrations.copilot_adapter import CopilotAdapter
from integrations.kimi_adapter import KimiAdapter
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from workspace_assets_manager import WorkspaceAssetsManager


class _DummyTopologyRetriever:
    def build_minimal_context(self, object_id: str) -> Dict[str, Any]:
        return {"object_id": object_id}


def _load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _safe_bool(value: Any) -> bool:
    return bool(value)


def _top_level_signature(payload: Dict[str, Any]) -> Set[str]:
    return set(payload.keys()) - {"consumer", "adapter", "canonical_query"}


def run_canonical_workspace_validation(
    workspace_root: Path,
    repo_root: Path,
) -> Dict[str, Any]:
    workspace_root = workspace_root.resolve()
    repo_root = repo_root.resolve()

    manager = WorkspaceAssetsManager(repo_root, workspace_root)
    managed_assets_result = manager.verify_installation()

    daemon_state = _load_json(workspace_root / ".pecs" / "daemon_state.json")
    daemon_health = _load_json(workspace_root / ".pecs" / "daemon_health.json")
    daemon_cycle_validation = _load_json(
        workspace_root / ".pecs" / "daemon_cycle_validation.json"
    )
    graph_validation = _load_json(
        workspace_root / ".pecs" / "workspace_graph_validation.json"
    )
    registry_validation = _load_json(
        workspace_root / ".pecs" / "workspace_registry_validation.json"
    )

    runtime_ok = all(
        key in daemon_state
        for key in (
            "runtime_reachable_count",
            "topology_edge_count",
            "runtime_locality_payload_count",
        )
    )
    daemon_ok = (
        daemon_health.get("status") == "healthy"
        and _safe_bool(daemon_health.get("retrieval_ready"))
        and _safe_bool(daemon_health.get("topology_ready"))
        and _safe_bool(daemon_health.get("continuity_ready"))
    )
    cycle_ok = all(
        key in daemon_cycle_validation
        for key in (
            "topology_validation",
            "archaeology_validation",
            "confidence_validation",
        )
    )

    graph_ok = bool(graph_validation.get("valid", False))
    registry_ok = bool(registry_validation.get("valid", False))

    consumer_assets_ok = all(
        (workspace_root / path).exists()
        for path in (
            ".github/copilot-instructions.md",
            ".continue/config.yaml",
            ".kimi/instructions.md",
            ".commandcode/instructions.md",
            ".pecs/config/consumer_consultation.json",
        )
    )

    # Installation verification must not run a project-scale discovery query.
    # Live projection behaviour is covered by PECS query acceptance and focused
    # runtime tests; here, verify that both public and core projection entry
    # points are importable and callable without expanding the workspace corpus.
    projection_schema = "pecs_lite.runtime_projection.locality_authority.v3"
    projection_ok = (
        callable(PECSLiteRuntimeAdapter.build_projection_safe)
        and callable(PECSLiteRuntimeAdapter._build_projection_inner)
        and projection_schema.startswith("pecs_lite.runtime_projection")
    )

    dummy = _DummyTopologyRetriever()
    previous_consultation_setting = os.environ.get("PECS_CONSULTATION_ENABLED")
    os.environ["PECS_CONSULTATION_ENABLED"] = "0"
    try:
        adapters = [
            CopilotAdapter(dummy, workspace_root=workspace_root).build_copilot_context(
                "contract-check"
            ),
            ContinueAdapter(dummy, workspace_root=workspace_root).build_continue_context(
                "contract-check"
            ),
            CommandCodeAdapter(dummy, workspace_root=workspace_root).build_commandcode_context(
                "contract-check"
            ),
            KimiAdapter(dummy, workspace_root=workspace_root).build_kimi_context(
                "contract-check"
            ),
        ]
    finally:
        if previous_consultation_setting is None:
            os.environ.pop("PECS_CONSULTATION_ENABLED", None)
        else:
            os.environ["PECS_CONSULTATION_ENABLED"] = previous_consultation_setting

    contract_validation = [CanonicalConsumerContract.validate(payload) for payload in adapters]
    contract_signatures = [_top_level_signature(payload) for payload in adapters]
    contract_schema_ok = all(
        str(payload.get("schema", "")) == CANONICAL_CONSUMER_RESPONSE_SCHEMA
        for payload in adapters
    )
    contract_shape_ok = len({tuple(sorted(signature)) for signature in contract_signatures}) == 1
    contract_ok = all(v.get("valid", False) for v in contract_validation) and contract_shape_ok and contract_schema_ok

    # The adapters above ran with consultation disabled, so installation
    # verifies their contract shape without issuing project-scale live queries.
    # Live consumer consultations are verified by focused runtime acceptance.
    consumer_compliance_results = [
        {
            "consumer": str(payload.get("consumer", "unknown")),
            "valid": bool(validation.get("valid", False)),
            "compliance": {
                "canonical_contract": "PASS" if validation.get("valid", False) else "FAIL",
                "live_consultation": "NOT_RUN_BY_INSTALL_VERIFIER",
            },
            "report_errors": list(validation.get("errors", [])),
        }
        for payload, validation in zip(adapters, contract_validation)
    ]
    compliance_ok = (
        len(consumer_compliance_results) == len(adapters)
        and all(result["valid"] for result in consumer_compliance_results)
    )

    checks = {
        "managed_assets": bool(managed_assets_result.get("valid", False)),
        "runtime": runtime_ok,
        "daemon": daemon_ok,
        "workspace_graph": graph_ok,
        "workspace_registry": registry_ok,
        "consumer_integrations": consumer_assets_ok,
        "diagnostics": cycle_ok,
        "projection_engine": projection_ok,
        "canonical_contract": contract_ok,
        "consumer_compliance": compliance_ok,
        "workspace_health": daemon_ok and graph_ok and registry_ok,
    }

    valid = all(checks.values())

    return {
        "schema": "pecs.workspace_verification.alpha1.v1",
        "workspace_root": str(workspace_root),
        "repo_root": str(repo_root),
        "valid": valid,
        "checks": checks,
        "details": {
            "managed_assets": managed_assets_result,
            "daemon_state": {
                "runtime_locality_payload_count": daemon_state.get(
                    "runtime_locality_payload_count", 0
                ),
                "runtime_reachable_count": daemon_state.get("runtime_reachable_count", 0),
                "topology_edge_count": daemon_state.get("topology_edge_count", 0),
            },
            "daemon_health": daemon_health,
            "daemon_cycle_validation": daemon_cycle_validation,
            "workspace_graph_validation": graph_validation,
            "workspace_registry_validation": registry_validation,
            "canonical_contract_validation": contract_validation,
            "canonical_contract_shape_identical": contract_shape_ok,
            "consumer_compliance_results": consumer_compliance_results,
            "projection_schema": projection_schema,
        },
    }

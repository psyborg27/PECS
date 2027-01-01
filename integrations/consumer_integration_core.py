from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from runtime.runtime_telemetry import emit_runtime_event

from .pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter

CANONICAL_CONSUMER_RESPONSE_SCHEMA = "pecs.consumer_response_contract.v1"
SUPPORTED_CONSUMERS = ("continue", "copilot", "commandcode", "kimi")
MAX_EXTERNAL_CONSULTATIONS = 3

_CANONICAL_CONTRACT_KEYS = {
    "schema",
    "adapter",
    "consumer",
    "consultation",
    "canonical_query",
    "projection",
    "continuity_context",
    "emitted_advisory_cognition",
    "discarded_cognition_summary",
    "shaping_losses",
    "final_emission_observability",
    "consumption_boundary",
}


@dataclass
class ConsultationPolicy:
    global_enabled: bool = True
    consumers: Dict[str, bool] = field(
        default_factory=lambda: {
            "continue": True,
            "copilot": True,
            "commandcode": True,
            "kimi": True,
        }
    )

    def enabled_for(self, consumer: str) -> bool:
        if not self.global_enabled:
            return False
        return bool(self.consumers.get(consumer, True))


class ConsumerIntegrationConfig:
    @staticmethod
    def load(workspace_root: Path) -> ConsultationPolicy:
        policy = ConsultationPolicy()
        config_path = (
            workspace_root
            / ".pecs"
            / "config"
            / "consumer_consultation.json"
        )

        if config_path.exists():
            try:
                payload = json.loads(config_path.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
            if isinstance(payload, dict):
                policy.global_enabled = bool(
                    payload.get("global_enabled", policy.global_enabled)
                )
                raw_consumers = payload.get("consumers", {})
                if isinstance(raw_consumers, dict):
                    for name in SUPPORTED_CONSUMERS:
                        if name in raw_consumers:
                            policy.consumers[name] = bool(raw_consumers[name])

        env_global = os.environ.get("PECS_CONSULTATION_ENABLED", "").strip().lower()
        if env_global in {"0", "false", "off", "no"}:
            policy.global_enabled = False
        elif env_global in {"1", "true", "on", "yes"}:
            policy.global_enabled = True

        return policy


class CanonicalConsumerContract:
    @staticmethod
    def validate(payload: Mapping[str, Any]) -> Dict[str, Any]:
        keys = set(payload.keys())
        missing = sorted(_CANONICAL_CONTRACT_KEYS - keys)
        unknown = sorted(keys - (_CANONICAL_CONTRACT_KEYS | {"fallback_context"}))
        schema_ok = (
            str(payload.get("schema", "")) == CANONICAL_CONSUMER_RESPONSE_SCHEMA
        )

        consultation = payload.get("consultation", {})
        consultation_ok = isinstance(consultation, dict) and all(
            key in consultation
            for key in (
                "enabled",
                "consultation_appropriate",
                "query_issued",
                "response_received",
                "used",
                "reasoning",
            )
        )

        valid = schema_ok and not missing and not unknown and consultation_ok
        return {
            "valid": valid,
            "schema_ok": schema_ok,
            "consultation_ok": consultation_ok,
            "missing_keys": missing,
            "unknown_keys": unknown,
            "contract_keys": sorted(keys),
        }


def _projection_quality(projection: Mapping[str, Any]) -> tuple:
    """Rank a projection by read-only integrity, not by an acceptance verdict."""
    validation = projection.get("pecs_context_validation", {}) or {}
    status = str(validation.get("status") or projection.get("status") or "failed")
    evidence = validation.get("evidence_validation", {}) or {}
    passed = len(evidence.get("integrity_pass", []) or [])
    unknown = len(evidence.get("integrity_unknown", []) or [])
    failed = len(evidence.get("integrity_fail", []) or [])
    confidence = float(projection.get("validated_confidence", 0.0) or 0.0)
    if confidence <= 0.0:
        confidence = float(
            (projection.get("pecs_lite_status") or {}).get("authority_confidence", 0.0) or 0.0
        )
    targets = len(projection.get("runtime_targets", []) or [])
    status_rank = {"success": 2, "partial": 1, "failed": 0}.get(status, 0)
    return (status_rank, passed, -failed, unknown, confidence, targets)


def projection_is_advisory(projection: Mapping[str, Any]) -> bool:
    """True when the projection is a usable advisory result (integrity-valid).

    PECS never certifies behavioural ownership; delivery is based on read-only
    integrity, not on an accepted/rejected authority verdict.
    """
    validation = projection.get("pecs_context_validation", {}) or {}
    status = str(validation.get("status") or projection.get("status") or "failed")
    return bool(projection.get("runtime_targets")) and status in {"success", "partial"}


def run_external_consultations(
    consult: Any,
    query: str,
    **consultation_kwargs: Any,
) -> Dict[str, Any]:
    """Issue exactly one PECS consultation for the consumer request.

    Bounded recovery is owned by the PECS validation controller and is
    integrity-only. The consumer no longer repeats or reformulates a valid
    natural-language query merely because optional authority evidence is absent.
    """
    original_query = str(query or "")
    projection = dict(consult(query=original_query, **consultation_kwargs) or {})
    validation = projection.get("pecs_context_validation", {}) or {}
    quality = _projection_quality(projection)
    attempts = [{
        "attempt": 1,
        "query": original_query,
        "status": str(validation.get("status") or ""),
        "integrity_valid": bool(
            (validation.get("evidence_validation") or {}).get("projection_integrity_valid")
        ),
        "confidence": quality[4],
        "quality": list(quality),
        "internal_run_count": len(validation.get("runs", []) or []),
        "internal_runs": [run.get("attempt", "") for run in validation.get("runs", []) or []],
    }]
    workspace_root = consultation_kwargs.get("workspace_root")
    if workspace_root:
        emit_runtime_event(
            subsystem="DOWNSTREAM",
            event="external_pecs_consultation_attempt",
            payload={
                "query_source": consultation_kwargs.get("query_source", "unknown"),
                "external_attempt": 1,
                "external_max_attempts": MAX_EXTERNAL_CONSULTATIONS,
                "query": original_query,
                "status": attempts[-1]["status"],
                "integrity_valid": attempts[-1]["integrity_valid"],
                "confidence": quality[4],
                "internal_runs": attempts[-1]["internal_runs"],
            },
            workspace_root=Path(workspace_root),
        )
    projection["external_consultation"] = {
        "loop_kind": "consumer_to_pecs",
        "max_consultations": MAX_EXTERNAL_CONSULTATIONS,
        "consultation_count": 1,
        "selected_attempt": 1,
        "original_query": original_query,
        "attempts": [{
            key: value for key, value in attempts[0].items()
            if key not in {"query", "status"}
        } | {"query_ref": "canonical_query.original_query"}],
    }
    return projection


@dataclass
class ConsumerIntegrationModel:
    consumer: str
    topology_retriever: Any
    workspace_root: Optional[Path] = None

    def _resolved_workspace_root(self) -> Path:
        if self.workspace_root is not None:
            return self.workspace_root.resolve()
        return Path.cwd().resolve()

    def _build_consultation_report(
        self,
        enabled: bool,
        consultation_appropriate: bool,
        query_issued: bool,
        response_received: bool,
        used: bool,
        reasoning: str,
    ) -> Dict[str, Any]:
        return {
            "enabled": enabled,
            "consultation_appropriate": consultation_appropriate,
            "query_issued": query_issued,
            "response_received": response_received,
            "used": used,
            "reasoning": reasoning,
        }

    def build_context(
        self,
        object_id: str,
        model_name: str = "",
        model_source: str = "",
        context_window: int = 0,
        model_size: str = "small",
        provider: str = "",
        profile_class: str = "",
        local_vs_frontier: str = "",
        reasoning_capability_class: str = "",
    ) -> Dict[str, Any]:
        workspace_root = self._resolved_workspace_root()
        policy = ConsumerIntegrationConfig.load(workspace_root)
        enabled = policy.enabled_for(self.consumer)
        query = str(object_id or "")
        consultation_appropriate = enabled and bool(query.strip())

        continuity_context = self.topology_retriever.build_minimal_context(object_id)

        emit_runtime_event(
            subsystem="DOWNSTREAM",
            event=f"{self.consumer}_consultation_started",
            payload={
                "consumer": self.consumer,
                "enabled": enabled,
                "consultation_appropriate": consultation_appropriate,
                "query": query,
            },
            workspace_root=workspace_root,
        )

        projection: Dict[str, Any] = {}
        fallback_context: Optional[Dict[str, Any]] = None
        reasoning = "consultation disabled by policy"
        query_issued = False
        response_received = False
        used = False

        if consultation_appropriate:
            query_issued = True
            projection = run_external_consultations(
                PECSLiteRuntimeAdapter.build_projection_safe,
                query=query,
                workspace_root=str(workspace_root),
                model_name=model_name,
                model_source=model_source,
                context_window=context_window,
                model_size=model_size,
                provider=provider,
                profile_class=str(profile_class or "").strip().lower() or "unknown",
                local_vs_frontier=str(local_vs_frontier or "").strip().lower()
                or "unknown",
                reasoning_capability_class=str(reasoning_capability_class or "")
                .strip()
                .lower()
                or "unknown",
                query_source=self.consumer,
            )
            response_received = True
            used = projection_is_advisory(projection)
            if used:
                reasoning = "integrity-valid locality delivered as advisory evidence"
            else:
                fallback_context = continuity_context
                reasoning = "projection not integrity-valid; candidates are advisory diagnostics only"
        elif enabled and not query.strip():
            reasoning = "consultation skipped: empty query"

        consultation = self._build_consultation_report(
            enabled=enabled,
            consultation_appropriate=consultation_appropriate,
            query_issued=query_issued,
            response_received=response_received,
            used=used,
            reasoning=reasoning,
        )

        canonical_response: Dict[str, Any] = {
            "schema": CANONICAL_CONSUMER_RESPONSE_SCHEMA,
            "adapter": self.consumer,
            "consumer": self.consumer,
            "consultation": consultation,
            "canonical_query": projection.get(
                "canonical_query", {"consumer": self.consumer, "issue": query}
            ),
            "projection": projection,
            "continuity_context": continuity_context,
            "emitted_advisory_cognition": projection.get(
                "emitted_advisory_cognition", {}
            ),
            "discarded_cognition_summary": projection.get(
                "discarded_cognition_summary", {}
            ),
            "shaping_losses": projection.get("shaping_losses", {}),
            "final_emission_observability": projection.get(
                "final_emission_observability", {}
            ),
            "consumption_boundary": {
                "mode": "advisory_evidence",
                "hard_enforcement": False,
                "force_edit_destination": False,
            },
        }

        if fallback_context is not None:
            canonical_response["fallback_context"] = fallback_context

        contract_validation = CanonicalConsumerContract.validate(canonical_response)
        if not contract_validation.get("valid", False):
            raise ValueError(
                "Canonical consumer contract validation failed: "
                + json.dumps(contract_validation, sort_keys=True)
            )

        emit_runtime_event(
            subsystem="DOWNSTREAM",
            event=f"{self.consumer}_consultation_completed",
            payload={
                "consumer": self.consumer,
                "query_issued": query_issued,
                "response_received": response_received,
                "used": used,
                "reasoning": reasoning,
                "external_consultation": projection.get(
                    "external_consultation", {}
                ),
                "contract_schema": CANONICAL_CONSUMER_RESPONSE_SCHEMA,
            },
            workspace_root=workspace_root,
        )

        return canonical_response

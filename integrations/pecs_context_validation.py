"""Read-only, source-grounded integrity verification with bounded recovery.

PECS-LITE validation_state is read_only. File/symbol/source/currentness/
provenance/workspace checks are integrity checks; topology membership is
integrity where factual; topology connectivity is diagnostic only. Runtime and
historical correspondence are optional authority evidence: absent => UNKNOWN,
never negative, and never invalidating on their own. A prior rejection/failure
is experience about a locality, not a universal rejection.

Projection is advisory: PECS does not construct behavioural authority or accept
targets. Recovery occurs only for integrity failure or an empty candidate set;
it preserves the original query, widens bounded retrieval, and excludes
integrity-failing targets. At most three runs occur.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from pecs_pro.secure_fs import (
    ManagedArtifactReadError,
    managed_artifact_max_bytes,
    read_workspace_artifact,
)

logger = logging.getLogger(__name__)

DEFAULT_ACCEPTANCE_THRESHOLD = 0.70
MAX_RECOVERY_RUNS = 2  # absolute maximum additional runs after the initial run


class ValidationOutcome(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


class RunKind(str, Enum):
    INITIAL = "initial"
    RECOVERY = "recovery"


class FinalState(str, Enum):
    ACCEPTED = "accepted"
    SURRENDERED = "surrendered"


class SurrenderReason(str, Enum):
    NOT_APPLICABLE = ""
    MAX_RECOVERY_RUNS_EXCEEDED = "max_recovery_runs_exceeded"
    INVALID_INCONCLUSIVE = "projection_remains_invalid_or_inconclusive"
    CONFIDENCE_FELL = "confidence_fell_or_stagnated"


# ---------------------------------------------------------------------------
# Evidence loading (read-only .pecs artifact access)
# ---------------------------------------------------------------------------


class ProjectionEvidence:
    """Bounded, read-only evidence view over the workspace continuity
    artifacts needed by the five context-validity checks.

    Only reads generated ``.pecs`` infrastructure (never edits it) and never
    scans the workspace.
    """

    def __init__(self, workspace_root: Path):
        self.workspace_root = workspace_root.resolve()
        self.pecs_dir = self.workspace_root / ".pecs"
        self._loaded = {}
        self.provenance = {}
        self.artifact_status = {}
        self._runtime_activation_cache = None

    # -- loading -----------------------------------------------------------

    def _load(self, relative: str) -> Dict[str, Any]:
        if relative in self._loaded:
            return self._loaded[relative]
        artifact = f".pecs/{relative.replace(chr(92), '/') }"
        try:
            raw, metadata = read_workspace_artifact(
                self.workspace_root, artifact,
                max_bytes=managed_artifact_max_bytes(artifact),
            )
        except ManagedArtifactReadError as exc:
            self.artifact_status[relative] = {
                "state": "missing" if exc.reason == "artifact_missing" else "unavailable",
                "reason": exc.reason,
            }
            self._loaded[relative] = {}
            return {}
        try:
            import hashlib
            data = json.loads(raw)
            self.provenance[relative] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mtime_ns": metadata.st_mtime_ns,
            }
            self.artifact_status[relative] = {"state": "loaded"}
            self._loaded[relative] = data if isinstance(data, dict) else {}
            return self._loaded[relative]
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.artifact_status[relative] = {"state": "invalid", "reason": "malformed_json"}
            self._loaded[relative] = {}
            return {}

    @property
    def locality_index(self) -> Dict[str, Any]:
        return self._load("locality_index.json")

    @property
    def topology_compact(self) -> Dict[str, Any]:
        return self._load("topology_compact.json")

    @property
    def active_topology(self) -> Dict[str, Any]:
        return self._load("continuity/active_topology.json")

    @property
    def continuity_state(self) -> Dict[str, Any]:
        return self._load("continuity/engineering_continuity_state.json")

    @property
    def locality_state(self) -> Dict[str, Any]:
        return self._load("continuity/locality_state.json")

    def runtime_evidence_for_target(
        self,
        target: Dict[str, Any],
        current_source_sha256: str = "",
    ) -> Dict[str, Any]:
        """Return only observations attributed to this exact candidate node."""
        file_path = str(target.get("file") or target.get("probable_file") or "").replace("\\", "/").strip()
        node_id = str(target.get("node_id") or "").strip()
        source_sha256 = str(current_source_sha256 or "").strip()
        projection_sha256 = str(target.get("projection_source_sha256") or "").strip()
        raw_records = self.active_topology.get("runtime_evidence", []) or []
        records = [item for item in raw_records if isinstance(item, dict)]
        same_file = [
            item for item in records
            if str(item.get("file") or "").replace("\\", "/").strip() == file_path
        ]
        matching = [
            item for item in same_file
            if node_id and str(item.get("node_id") or "").strip() == node_id
        ]
        artifact = ".pecs/continuity/active_topology.json"
        artifact_sha256 = self.provenance.get("continuity/active_topology.json", {}).get("sha256")

        if not matching:
            if any(not str(item.get("node_id") or "").strip() for item in same_file):
                state = "unattributable"
                reason = "same-file observations lack an exact candidate node_id"
            elif same_file:
                state = "other_candidate"
                reason = "same-file observations name a different candidate node_id"
            else:
                state = "unknown"
                reason = "no candidate-bound application runtime observation is available"
            return {
                "state": state,
                "reason": reason,
                "candidate_node_id": node_id or None,
                "record_count": 0,
                "unattributed_same_file_record_count": len(same_file),
                "source_pointer": {
                    "artifact": artifact,
                    "artifact_sha256": artifact_sha256,
                },
                "records": [],
            }

        now = datetime.now(timezone.utc)
        projected_source_is_stale = bool(
            source_sha256 and projection_sha256 and projection_sha256 != source_sha256
        )
        annotated = []
        for item in matching:
            record_hash = str(item.get("source_sha256") or "").strip()
            workspace_matches = item.get("workspace_root") == str(self.workspace_root)
            state = "unconfirmed"
            reason = "observation is not a confirmed application runtime record"
            observed_text = item.get("observed_at")
            valid_until_text = item.get("valid_until")
            if not workspace_matches:
                state, reason = "workspace_mismatch", "observation workspace root differs"
            elif item.get("domain") != "application_runtime":
                state, reason = "not_application_runtime", "observation domain is not application_runtime"
            elif not source_sha256 or not record_hash:
                state, reason = "unverified_source", "current or observed source hash is unavailable"
            elif record_hash != source_sha256 or projected_source_is_stale:
                state, reason = "stale", "observation or projected source hash differs from current source"
            elif item.get("confirmed") is not True:
                state, reason = "unconfirmed", "observation is not explicitly confirmed"
            else:
                try:
                    observed = datetime.fromisoformat(str(observed_text).replace("Z", "+00:00"))
                    expires = datetime.fromisoformat(str(valid_until_text).replace("Z", "+00:00"))
                    if (observed.tzinfo is None or observed.utcoffset() is None
                            or expires.tzinfo is None or expires.utcoffset() is None):
                        raise ValueError("runtime observation timestamps must be timezone-aware")
                    if expires < observed:
                        state, reason = "invalid_interval", "validity interval ends before observation"
                    elif observed > now:
                        state, reason = "not_yet_valid", "observation time is in the future"
                    elif expires < now:
                        state, reason = "expired", "observation validity interval has expired"
                    else:
                        state, reason = "confirmed", "current source-versioned application runtime observation"
                except (TypeError, ValueError):
                    state, reason = "invalid_interval", "observation timestamps are missing or invalid"

            annotated.append({
                "state": state,
                "reason": reason,
                "candidate_node_id": node_id,
                "domain": item.get("domain"),
                "observation_id": item.get("observation_id") or item.get("event_id"),
                "observation_source": item.get("observation_source") or item.get("source"),
                "workspace_root": item.get("workspace_root"),
                "source_sha256": record_hash or None,
                "current_source_sha256": source_sha256 or None,
                "projection_source_sha256": projection_sha256 or None,
                "observed_at": observed_text,
                "valid_until": valid_until_text,
                "source_pointer": {
                    "artifact": artifact,
                    "artifact_sha256": artifact_sha256,
                    "observation_id": item.get("observation_id") or item.get("event_id"),
                },
            })

        priority = (
            "confirmed", "stale", "workspace_mismatch", "expired",
            "not_yet_valid", "invalid_interval", "not_application_runtime",
            "unverified_source", "unconfirmed",
        )
        states = {item["state"] for item in annotated}
        state = next((candidate for candidate in priority if candidate in states), "unknown")
        return {
            "state": state,
            "reason": (
                "candidate-bound observation state(s): " + ", ".join(sorted(states))
            ),
            "candidate_node_id": node_id,
            "record_count": len(annotated),
            "source_pointer": {
                "artifact": artifact,
                "artifact_sha256": artifact_sha256,
            },
            "records": annotated,
        }

    def runtime_activation_context_for_target(
        self,
        target: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Expose exact-anchor activation signals without treating them as app execution."""
        if self._runtime_activation_cache is None:
            artifact = ".pecs/runtime_activation.jsonl"
            try:
                raw, _metadata = read_workspace_artifact(
                    self.workspace_root, artifact, max_bytes=16 * 1024 * 1024,
                )
            except ManagedArtifactReadError as exc:
                self._runtime_activation_cache = {
                    "state": "unavailable",
                    "artifact_sha256": None,
                    "events": [],
                    "invalid_record_count": 0,
                    "reason": (
                        "runtime activation log is unavailable"
                        if exc.reason == "artifact_missing"
                        else "runtime activation log could not be safely read"
                    ),
                }
            else:
                import hashlib
                from io import BytesIO
                from runtime.runtime_activation_events import validate_event

                events = []
                invalid_count = 0
                for line_number, raw_line in enumerate(BytesIO(raw), 1):
                    if len(raw_line) > 1024 * 1024:
                        invalid_count += 1
                        continue
                    if not raw_line.strip():
                        continue
                    try:
                        event = json.loads(raw_line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        invalid_count += 1
                        continue
                    if not isinstance(event, dict) or not validate_event(event):
                        invalid_count += 1
                        continue
                    events.append((line_number, event))
                self._runtime_activation_cache = {
                    "state": "partial" if invalid_count else "available",
                    "artifact_sha256": hashlib.sha256(raw).hexdigest(),
                    "events": events,
                    "invalid_record_count": invalid_count,
                    "reason": (
                        "some activation log records could not be parsed or validated"
                        if invalid_count else
                        "bounded PECS runtime activation log loaded"
                    ),
                }

        cached = self._runtime_activation_cache
        node_id = str(target.get("node_id") or "").strip()
        if not node_id:
            return {
                "state": "unattributable",
                "reason": "candidate has no exact node_id for activation attribution",
                "candidate_node_id": None,
                "record_count": 0,
                "invalid_record_count": cached["invalid_record_count"],
                "application_runtime_confirmation": "not_established",
                "source_pointer": {
                    "artifact": ".pecs/runtime_activation.jsonl",
                    "artifact_sha256": cached["artifact_sha256"],
                },
                "records": [],
            }

        matches = []
        for line_number, event in cached["events"]:
            if node_id not in {
                str(event.get("source") or "").strip(),
                str(event.get("target") or "").strip(),
            }:
                continue
            matches.append({
                "event": event.get("event"),
                "source": event.get("source"),
                "target": event.get("target"),
                "runtime_zone": event.get("runtime_zone"),
                "timestamp": event.get("ts"),
                "metadata": event.get("metadata", {}),
                "application_runtime_confirmation": "not_established",
                "source_pointer": {
                    "artifact": ".pecs/runtime_activation.jsonl",
                    "artifact_sha256": cached["artifact_sha256"],
                    "line": line_number,
                },
            })

        if cached["state"] == "unavailable":
            state = "unavailable"
            reason = cached["reason"]
        elif not matches:
            state = "unknown"
            reason = (
                "no exact candidate anchor appears in the bounded log; "
                "absence is not evidence of no execution"
            )
        else:
            state = cached["state"]
            reason = cached["reason"]
        return {
            "state": state,
            "reason": reason,
            "evidence_class": "pecs_runtime_activation_signal",
            "candidate_node_id": node_id,
            "record_count": len(matches),
            "invalid_record_count": cached["invalid_record_count"],
            "application_runtime_confirmation": "not_established",
            "source_pointer": {
                "artifact": ".pecs/runtime_activation.jsonl",
                "artifact_sha256": cached["artifact_sha256"],
            },
            "records": matches,
        }

    # -- derived evidence views -------------------------------------------

    def file_symbols(self) -> Dict[str, Dict[str, List[str]]]:
        """Map file -> {classes, methods, functions, object_ids} from the
        locality index (canonical object registry)."""
        index: Dict[str, Dict[str, Any]] = {}
        for object_id, value in self.locality_index.items():
            if not isinstance(value, dict):
                continue
            file_path = str(value.get("file", "") or "").strip()
            if not file_path:
                continue
            entry = index.setdefault(
                file_path,
                {
                    "classes": set(),
                    "methods": set(),
                    "functions": set(),
                    "object_ids": [],
                },
            )
            cls = str(value.get("class", "") or "").strip()
            method = str(value.get("method", "") or "").strip()
            if cls:
                entry["classes"].add(cls)
            if method:
                if cls:
                    entry["methods"].add(f"{cls}.{method}")
                else:
                    entry["functions"].add(method)
            entry["object_ids"].append(str(object_id))

        return {
            path: {
                "classes": sorted(v["classes"]),
                "methods": sorted(v["methods"]),
                "functions": sorted(v["functions"]),
                "object_ids": v["object_ids"],
            }
            for path, v in index.items()
        }

    def node_to_file(self) -> Dict[str, str]:
        """Map PECS_ID -> file using the locality index object_ids."""
        mapping: Dict[str, str] = {}
        for object_id, value in self.locality_index.items():
            if not isinstance(value, dict):
                continue
            file_path = str(value.get("file", "") or "").strip()
            if file_path:
                mapping[str(object_id)] = file_path
        return mapping

    def entrypoint_ids(self) -> List[str]:
        raw = self.topology_compact.get("entrypoints", []) or []
        return [str(item) for item in raw]

    def edge_ids(self) -> List[Tuple[str, str, str]]:
        edges: List[Tuple[str, str, str]] = []
        for edge in self.topology_compact.get("edges", []) or []:
            if not isinstance(edge, dict):
                continue
            edges.append(
                (
                    str(edge.get("from", "") or ""),
                    str(edge.get("to", "") or ""),
                    str(edge.get("type", "") or ""),
                )
            )
        return edges

    def active_runtime_zones(self) -> List[str]:
        zones = self.active_topology.get("active_runtime_zones", []) or []
        return [str(zone) for zone in zones]

    def runtime_confirmed_files(self) -> Set[str]:
        """Files with runtime-confirmed locality in the continuity state."""
        confirmed: Set[str] = set()
        chains = self.continuity_state.get("active_engineering_chains", []) or []
        for chain in chains:
            if not isinstance(chain, dict):
                continue
            if chain.get("runtime_effect_confirmed") is True:
                accepted = str(chain.get("accepted_locality", "") or "").strip()
                if accepted:
                    confirmed.add(accepted)
                candidate = str(
                    chain.get("runtime_authority_candidate", "") or ""
                ).strip()
                if candidate:
                    confirmed.add(candidate)
        return confirmed

    def rejected_files(self) -> Set[str]:
        """Files rejected in continuity history.

        Only ``rejected_locality`` entries and the attempted locality of a
        chain whose outcome is ``rejected`` count as rejected. The chain's
        ``accepted_locality`` is the accepted outcome of the episode and is
        never treated as rejected.
        """
        rejected: Set[str] = set()
        chains = self.continuity_state.get("active_engineering_chains", []) or []
        for chain in chains:
            if not isinstance(chain, dict):
                continue
            for path in chain.get("rejected_locality", []) or []:
                normalized = str(path or "").strip()
                if normalized:
                    rejected.add(normalized)
            if (
                str(chain.get("continuity_outcome", "") or "").strip().lower()
                == "rejected"
            ):
                attempted = str(chain.get("attempted_locality", "") or "").strip()
                accepted = str(chain.get("accepted_locality", "") or "").strip()
                if attempted and attempted != accepted:
                    rejected.add(attempted)
        return rejected

    def invalidated_files(self) -> Set[str]:
        """Files whose continuity carries invalidation flags (dead execution
        path, duplicate shadow, topology mismatch)."""
        invalid: Set[str] = set()
        chains = self.continuity_state.get("active_engineering_chains", []) or []
        for chain in chains:
            if not isinstance(chain, dict):
                continue
            flagged = (
                float(chain.get("dead_execution_path_suspicion", 0.0) or 0.0) >= 0.8
                or float(chain.get("duplicate_shadow_suspicion", 0.0) or 0.0) >= 0.8
                or float(chain.get("topology_mismatch_suspicion", 0.0) or 0.0) >= 0.8
            )
            if not flagged:
                continue
            for path in (
                chain.get("accepted_locality", ""),
                chain.get("attempted_locality", ""),
                chain.get("runtime_authority_candidate", ""),
            ):
                normalized = str(path or "").strip()
                if normalized:
                    invalid.add(normalized)
        return invalid

    def locality_zone_for_file(self, file_path: str) -> str:
        """Runtime zone recorded for a file in the locality index."""
        for value in self.locality_index.values():
            if not isinstance(value, dict):
                continue
            if str(value.get("file", "") or "").strip() == file_path:
                return str(value.get("runtime_zone", "") or "").strip()
        return ""

    # -- term helpers ------------------------------------------------------

    def normalize(self, term: str) -> str:
        return str(term or "").lower().strip().replace("_", "").replace("-", "").replace(".py", "")

    def file_terms(self, file_path: str) -> List[str]:
        """Evidence vocabulary of a file path: segments, module name, PECS_ID."""
        normalized = str(file_path or "").replace("\\", "/").lower().strip()
        parts = [part for part in normalized.split("/") if part]
        tokens: Set[str] = set()
        for part in parts:
            cleaned = (
                part.replace(".py", "").replace("_", " ").replace("-", " ").replace(".", " ")
            )
            for token in cleaned.split():
                if len(token) > 2:
                    tokens.add(token)
                tokens.add(self.normalize(part))
        if parts:
            module = parts[-1].replace(".py", "")
            tokens.add(self.normalize(module))
            if len(parts) >= 2:
                tokens.add(self.normalize(parts[-2]))
        return [t for t in sorted(tokens) if t]


# ---------------------------------------------------------------------------
# Query term helpers
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except Exception:
        return 0.0


def _extract_terms(query: str) -> List[str]:
    """Extract bounded query terms from a query using the existing parser."""
    query_text = str(query or "").strip()
    if not query_text:
        return []
    try:
        from pecs_query.query_parser import QueryParser

        result = QueryParser.parse(query_text)
        terms = [str(t).lower() for t in (getattr(result, "terms", None) or [])]
        if not terms:
            terms = [
                t.lower()
                for t in query_text.replace("/", " ").replace("-", " ").split()
                if len(t) > 2
            ]
        seen = set()
        bounded: List[str] = []
        for term in terms:
            if term not in seen:
                seen.add(term)
                bounded.append(term)
            if len(bounded) >= 20:
                break
        return bounded
    except Exception:
        return []


def _extract_symbols(query: str) -> List[str]:
    """Candidate symbol terms from a query (CamelCase / dotted / snake names)."""
    symbols: List[str] = []
    for token in str(query or "").replace(",", " ").split():
        cleaned = token.strip(".;:'\"()[]{}")
        if not cleaned or len(cleaned) <= 2:
            continue
        if any(ch.isupper() for ch in cleaned) or "." in cleaned or "_" in cleaned:
            symbols.append(cleaned)
        if len(symbols) >= 12:
            break
    return symbols


def _candidate_target_key(target: Dict[str, Any]) -> Tuple[str, str, str, str, Any, Any]:
    file_path = str(target.get("file") or target.get("probable_file") or "").replace("\\", "/").strip()
    node_id = str(target.get("node_id") or "").strip()
    class_name = str(target.get("probable_class") or target.get("class_name") or "").strip()
    method_name = str(target.get("probable_method") or target.get("method_name") or "").strip()
    line_range = target.get("line_range") if isinstance(target.get("line_range"), dict) else {}
    return (
        file_path,
        node_id,
        class_name,
        method_name,
        line_range.get("start"),
        line_range.get("end"),
    )


# ---------------------------------------------------------------------------
# Validity check results
# ---------------------------------------------------------------------------


@dataclass
class ValidityCheckResult:
    """Result of a single mandatory context-validity check."""

    code: str
    label: str
    outcome: ValidationOutcome
    evidence: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "outcome": self.outcome.value,
            "evidence": self.evidence,
            "reason": self.reason,
        }

    @property
    def passed(self) -> bool:
        return self.outcome == ValidationOutcome.PASS


# ---------------------------------------------------------------------------
# The five mandatory context-validity checks
# ---------------------------------------------------------------------------

# Non-authoritative path tokens: a target carrying these is not a live runtime
# implementation surface (mirrors existing classifier conventions).
_NON_AUTHORITATIVE_TOKENS = (
    "legacy",
    "archive",
    "backup",
    "deprecated",
    "generated",
    "test",
    "tests",
    "example",
    "examples",
    "fixtures",
    ".pecs",
)


class ContextValidityChecker:
    """Validate locality from current source and a fixed evidence snapshot.

    Structural locality is distinct from observed execution. Runtime absence
    never disproves a file, and partial query coverage never becomes authority.
    """
    CHECK_CODES = ['code_file_correspondence', 'symbol_correspondence',
                   'topology_correspondence', 'runtime_authority_correspondence',
                   'historical_continuity_validity']
    SOURCE_CHECK_CODE = 'source_candidate_correspondence'

    def __init__(self, workspace_root, query='', quarantined=None, runtime_available=True,
                 source_symbol_index=None):
        from pecs_query.evidence_contract import query_requirements, query_requirement_authority
        self.workspace_root = Path(workspace_root).resolve()
        self.evidence = ProjectionEvidence(self.workspace_root)
        self.query = str(query or '')
        self.terms = _extract_terms(self.query)
        self.symbols = _extract_symbols(self.query)
        self.quarantined = list(quarantined or [])
        self.runtime_available = runtime_available
        self.source_symbol_index = source_symbol_index
        self.requirements = query_requirements(self.query, self.evidence.locality_index)
        self._structural_adjacency_cache = None
        self.requirement_authority = query_requirement_authority(
            self.query, self.evidence.locality_index,
            structural_adjacency=self._structural_file_adjacency(),
        )
        self._sources = {}

    def _source(self, file, *, fresh=False):
        """Freshly hash source, reusing only AST symbols bound to that digest."""
        import hashlib
        from pecs_query.evidence_contract import contained_relative_path, source_symbols

        relative = contained_relative_path(self.workspace_root, file)
        if not relative:
            return {'file': str(file), 'error': 'ValueError'}
        path = (self.workspace_root / relative).resolve()
        try:
            path.relative_to(self.workspace_root)
            source_bytes = path.read_bytes()
            digest = hashlib.sha256(source_bytes).hexdigest()
        except (OSError, RuntimeError, ValueError) as exc:
            return {'file': relative, 'error': type(exc).__name__}

        indexed = (
            self.source_symbol_index.files.get(relative, {})
            if self.source_symbol_index is not None else {}
        )
        if digest == indexed.get('source_sha256') and isinstance(indexed.get('symbols'), list):
            symbols = indexed['symbols']
        else:
            parse_key = (str(self.workspace_root), str(path), digest)
            symbols = self._sources.get(parse_key)
            if symbols is None:
                try:
                    symbols = source_symbols(source_bytes.decode('utf-8-sig'))
                except (SyntaxError, UnicodeError, ValueError) as exc:
                    return {'file': relative, 'source_sha256': digest, 'error': type(exc).__name__}
                self._sources[parse_key] = symbols
        return {'file': relative, 'source_sha256': digest, 'symbols': symbols}

    def _targets(self, projection):
        targets = {}
        for item in projection.get('runtime_targets') or []:
            if not isinstance(item, dict):
                continue
            file = str(item.get('file') or item.get('probable_file') or '').replace('\\', '/').strip()
            key = _candidate_target_key(item)
            if file and key not in targets:
                targets[key] = {
                    'file': file,
                    'node_id': str(item.get('node_id') or ''),
                    'probable_class': str(item.get('probable_class') or item.get('class_name') or ''),
                    'probable_method': str(item.get('probable_method') or item.get('method_name') or ''),
                    'line_range': item.get('line_range', {}),
                    'authority': item.get('authority_type', ''),
                    'projection_source_sha256': item.get('projection_source_sha256'),
                    'confidence': _as_float(item.get('confidence')),
                }
        return list(targets.values())

    def _requires_runtime(self):
        import re
        return bool(re.search(r'\b(observed|live|currently running|runtime.confirmed)\b', self.query, re.I))

    def _runtime_confirmed(self, target):
        file = str(target.get('file') or '')
        evidence = self.evidence.runtime_evidence_for_target(
            target,
            self._source(file).get('source_sha256'),
        )
        return evidence.get('state') == 'confirmed'

    def _history(self, file):
        """Historical/outcome evidence is ADVISORY and never invalidating on its own.

        A prior failure/rejection is experience about that locality/outcome, not a
        universal rejection of a current candidate. It may hard-invalidate only
        where it establishes a current factual integrity contradiction, which the
        integrity checks (existence/currentness) handle independently.
        """
        digest = self._source(file).get('source_sha256')
        for chain in self.evidence.continuity_state.get('active_engineering_chains', []) or []:
            # Explicit user/agent outcome, same task and same source revision only.
            if (chain.get('outcome_source') not in {'user', 'agent'}
                    or chain.get('query') != self.query
                    or not digest or chain.get('source_hashes', {}).get(file) != digest):
                continue
            if chain.get('superseded_by'):
                continue
            if file in (chain.get('rejected_locality') or []) or (
                chain.get('continuity_outcome') == 'rejected'
                and chain.get('attempted_locality') == file
                and chain.get('accepted_locality') != file
            ):
                return 'pass', 'prior same-task rejection recorded as advisory evidence, not invalidation'
        return 'pass', 'history is advisory; no ownership or rejection inferred'

    def _per_target_check_outcomes(self, target):
        from pecs_query.evidence_contract import identity, explicit_symbols
        file = target['file']; source = self._source(file)
        result = {}; reasons = {}
        def put(code, value, reason):
            result[code] = value; reasons[code] = reason
        from pecs_query.evidence_contract import contained_relative_path
        relative = contained_relative_path(self.workspace_root, file)
        if source.get('error'):
            exists = bool(relative) and (self.workspace_root / relative).is_file()
            put('code_file_correspondence', 'inconclusive' if exists else 'fail',
                'source cannot be resolved inside workspace' if exists else 'file does not exist')
        elif not self.terms:
            put('code_file_correspondence', 'inconclusive', 'query has no identifiable locality')
        else:
            # Exact files and source symbols are evidence; broad path substrings are not.
            matches = any(file in alternatives for alternatives in self.requirements.values())
            symbol_names = {identity(name) for symbol in source.get('symbols', [])
                            for name in (symbol['name'], symbol['name'].split('.')[-1])}
            matches = matches or any(identity(t) in symbol_names for t in self.terms)
            put('code_file_correspondence', 'pass' if matches else 'inconclusive',
                'current source matches resolved query identity' if matches else 'query ownership not established')
        names = [s['name'] for s in source.get('symbols', [])]
        resolved_symbol_identities = {
            identity(name)
            for name, info in self.requirement_authority.items()
            if isinstance(info, dict)
            and info.get('kind') == 'identity'
            and info.get('reason') == 'explicit_symbol'
        }
        # A CamelCase-looking word is only a hard symbol obligation when it
        # resolves to an indexed code identity. Otherwise names such as
        # OpenCV are discovery concepts; failing every candidate for them
        # confuses lexical shape with user intent. Dotted and snake_case forms
        # remain explicit code references even when unresolved.
        requested_symbols = [
            token for token in explicit_symbols(self.query)
            if '_' in token or '.' in token
            or identity(token) in resolved_symbol_identities
        ]
        source_names = {n for name in names for n in (name, name.split('.')[-1])}
        if not names:
            put('symbol_correspondence', 'inconclusive',
                'target source has no resolvable definitions')
        elif not requested_symbols:
            put('symbol_correspondence', 'pass',
                'no exact symbol identity is required; natural-language terms remain discovery evidence')
        elif requested_symbols and not any(n in source_names for n in requested_symbols):
            put('symbol_correspondence', 'fail',
                'explicitly requested symbol is absent from the current target source')
        else:
            put('symbol_correspondence', 'pass',
                'requested definitions resolved from current target source')
        entries = [(k, v) for k, v in self.evidence.locality_index.items()
                   if isinstance(v, dict) and v.get('file') == file]
        current_sha = source.get('source_sha256')
        recorded_shas = [v.get('source_sha256') for _, v in entries if v.get('source_sha256')]
        if target.get('projection_source_sha256'):
            recorded_shas.append(target['projection_source_sha256'])
        # A recorded hash that differs from the current authoritative source is a
        # PROVEN currentness contradiction (integrity failure). Absence of hash
        # evidence is UNKNOWN (freshness unasserted) and must never become a
        # failure. Connectivity is diagnostic and lives in coverage, not here.
        proven_stale = bool(current_sha) and any(sha != current_sha for sha in recorded_shas)
        verified_current = bool(current_sha) and bool(recorded_shas) and all(
            sha == current_sha for sha in recorded_shas)
        workspace = self.evidence.topology_compact.get('workspace_metadata', {}).get('workspace_root')
        incompatible = workspace and Path(workspace).resolve() != self.workspace_root
        if incompatible:
            put('topology_correspondence', 'fail', 'workspace identity mismatch')
        elif proven_stale:
            put('topology_correspondence', 'fail',
                'projected source revision contradicts the current source '
                '(proven currentness contradiction)')
        elif verified_current:
            put('topology_correspondence', 'pass',
                'projected source revision matches the current source')
        else:
            put('topology_correspondence', 'inconclusive',
                'source currentness unverifiable (no matching hash evidence); not a failure')
        confirmed = self.runtime_available and self._runtime_confirmed(target)
        put('runtime_authority_correspondence', 'pass' if confirmed else 'inconclusive',
            'source-versioned current application runtime confirmation' if confirmed else
            'application runtime unconfirmed; active zones do not invalidate ownership')
        history, reason = self._history(file)
        put('historical_continuity_validity', history, reason)
        return result, reasons

    _INTEGRITY_CHECKS = (
        'code_file_correspondence',
        'symbol_correspondence',
        'topology_correspondence',
    )

    def _classify_target(self, target):
        """Per-target read-only annotation.

        Integrity checks (file/symbol/topology currentness) decide pass/fail/unknown.
        Runtime and historical correspondence are optional authority evidence and are
        reported as advisory; they never set the integrity state.
        """
        outcomes, reasons = self._per_target_check_outcomes(target)
        integrity_values = [outcomes[code] for code in self._INTEGRITY_CHECKS]
        if 'fail' in integrity_values:
            integrity = 'fail'
        elif 'inconclusive' in integrity_values:
            integrity = 'unknown'
        else:
            integrity = 'pass'
        return {
            **target,
            'integrity': integrity,
            'checks': outcomes,
            'reasons': reasons,
            'optional_authority': {
                'runtime': 'confirmed' if outcomes['runtime_authority_correspondence'] == 'pass' else 'unavailable',
                'historical': 'advisory',
            },
            'evidence_basis': 'integrity_' + integrity,
            'source_sha256': self._source(target['file']).get('source_sha256'),
        }

    def classify_targets(self, projection):
        return [self._classify_target(t) for t in self._targets(projection)]

    def classify_source_candidates(self, projection):
        from pecs_query.evidence_contract import contained_relative_path

        states = []
        manifest = projection.get('source_candidate_manifest')
        counts = projection.get('source_candidate_manifest_summary')
        counts = counts if isinstance(counts, dict) else {}
        manifest_ids = {
            str(item.get('candidate_id') or '')
            for item in manifest if isinstance(item, dict)
        } if isinstance(manifest, list) else set()
        counts['full_validation'] = 'materialized_candidates_only' if manifest_ids else 'all_supplied_candidates'
        counts['fully_validated'] = 0
        for candidate in projection.get('source_candidates') or []:
            if not isinstance(candidate, dict):
                continue
            file = contained_relative_path(
                self.workspace_root,
                candidate.get('file') or candidate.get('probable_file'),
            )
            reasons = []
            if not file:
                reasons.append('source path is outside the pinned workspace')
                snapshot = {}
            else:
                snapshot = self._source(file, fresh=True)
                if snapshot.get('error'):
                    reasons.append('current source could not be read and parsed')

            symbol_name = str(candidate.get('symbol_name') or '')
            symbol = next(
                (
                    item for item in (snapshot.get('symbols') or [])
                    if isinstance(item, dict)
                    and str(item.get('name') or '').casefold() == symbol_name.casefold()
                ),
                None,
            )
            if not symbol_name or symbol is None:
                reasons.append('exact symbol is not present in current source')

            expected_range = candidate.get('line_range')
            actual_range = (
                {
                    'start': int(symbol.get('line', 0) or 0),
                    'end': int(symbol.get('end_line', 0) or 0),
                }
                if symbol else None
            )
            if not isinstance(expected_range, dict) or expected_range != actual_range:
                reasons.append('candidate range does not match current source')

            current_hash = str(snapshot.get('source_sha256') or '')
            pointer = candidate.get('source_pointer')
            pointer = pointer if isinstance(pointer, dict) else {}
            if (
                not current_hash
                or candidate.get('source_sha256') != current_hash
                or pointer.get('source_sha256') != current_hash
                or pointer.get('file') != file
                or pointer.get('workspace_root') != str(self.workspace_root)
                or pointer.get('line_range') != actual_range
                or pointer.get('node_id')
                != str(candidate.get('candidate_id') or candidate.get('node_id') or '')
            ):
                reasons.append('source citation does not match current source')
            if candidate.get('candidate_kind') != 'current_source':
                reasons.append('candidate is not identified as current source')
            if candidate.get('runtime_status') != 'not_established':
                reasons.append('source-only candidate has an invalid runtime status')

            source_match_type = candidate.get('source_match_type')
            requested = {str(item).casefold() for item in self.symbols}
            exact_matches = {
                str(item).casefold()
                for item in candidate.get('exact_symbol_matches', [])
                if isinstance(item, str)
            }
            if source_match_type == 'query_term_overlap':
                # A natural-language match can have verified current source
                # identity while remaining advisory about functional ownership.
                # Verify every cited term and its file/class/function scope
                # against both the query and current AST before passing integrity.
                from pecs_query.query_parser import QueryParser
                from pecs_query.evidence_contract import query_term_groups
                from runtime.workspace.source_symbol_index import words

                query_terms = {
                    token.casefold()
                    for term in QueryParser.parse(self.query).terms
                    for token in words(str(term))
                }
                query_terms.update(
                    alias
                    for _label, aliases in query_term_groups(
                        QueryParser.parse(self.query).terms,
                        atomic_acronym_compounds=True,
                    )
                    for alias in aliases
                )
                matched_query_terms = {
                    str(item).casefold()
                    for item in candidate.get('matched_query_terms', [])
                    if isinstance(item, str)
                }
                file_terms = {
                    str(item).casefold()
                    for item in candidate.get('matched_file_terms', [])
                    if isinstance(item, str)
                }
                class_terms = {
                    str(item).casefold()
                    for item in candidate.get('matched_class_terms', [])
                    if isinstance(item, str)
                }
                function_terms = {
                    str(item).casefold()
                    for item in candidate.get('matched_function_terms', [])
                    if isinstance(item, str)
                }
                actual_file_terms = set(words(file))
                # Discovery can preserve compounds such as ``auto_toc`` from
                # ``auto_toc_camlt.py``. Validate those same contiguous path
                # terms before rejecting a current-source candidate.
                for component in file.replace("\\", "/").split("/"):
                    component_words = [
                        word for word in re.split(r"[^a-z0-9]+", component.casefold())
                        if word
                    ]
                    for start in range(len(component_words)):
                        for end in range(start + 2, len(component_words) + 1):
                            actual_file_terms.add("_".join(component_words[start:end]))
                from pecs_query.query_parser import query_requests_component_ownership
                ownership_class_match = (
                    candidate.get("ownership_component_ast_verified") is True
                    and query_requests_component_ownership(self.query)
                )
                actual_class_terms = set(words(
                    str(symbol.get('class') or ''),
                    split_acronym_titlecase=ownership_class_match,
                ))
                actual_function_terms = set(words(str(symbol.get('method') or '')))
                # SourceSymbolIndex matches nested callables using their
                # qualified lexical name (for example
                # ``_extract_with_opencv_grid._sanitize_page_token``).
                # Validate those same enclosing-scope terms against the
                # current AST instead of discarding them here.
                actual_function_terms.update(words(str(symbol.get('name') or '')))
                if not actual_function_terms and symbol.get('kind') in {'function', 'method'}:
                    actual_function_terms = set(words(str(symbol.get('name') or '')))
                if not matched_query_terms or not matched_query_terms.issubset(query_terms):
                    reasons.append('query-term evidence does not match the consultation query')
                if not file_terms.issubset(actual_file_terms):
                    reasons.append('file-term evidence does not match current source path')
                if not class_terms.issubset(actual_class_terms):
                    reasons.append('class-term evidence does not match current AST')
                if not function_terms.issubset(actual_function_terms):
                    reasons.append('function-term evidence does not match current AST')
                if not (class_terms | function_terms) or not (class_terms | function_terms).issubset(matched_query_terms):
                    reasons.append('term candidate lacks a query-matched AST identifier')
                if candidate.get('authority_type') != 'advisory' or candidate.get('advisory') is not True:
                    reasons.append('term-based source candidate must remain advisory')
            else:
                if candidate.get('authority_type') != 'source_current':
                    reasons.append('candidate authority is not current source identity')
                if candidate.get('advisory') is not False:
                    reasons.append('source candidate is advisory or has unspecified authority')
                if not requested.intersection(exact_matches):
                    reasons.append('candidate is not bound to an explicit query symbol')

            states.append({
                'candidate_id': str(
                    candidate.get('candidate_id') or candidate.get('node_id') or ''
                ),
                'file': file or str(candidate.get('file') or ''),
                'symbol_name': symbol_name,
                'line_range': actual_range,
                'integrity': 'fail' if reasons else 'pass',
                'source_currentness': 'verified_current_source' if not reasons else 'unverified',
                'runtime_status': 'not_established',
                'checks': {
                    'current_source_identity': 'fail' if reasons else 'pass',
                },
                'reasons': reasons,
                'source_sha256': current_hash or None,
            })
            if not manifest_ids or str(candidate.get('candidate_id') or candidate.get('node_id') or '') in manifest_ids:
                counts['fully_validated'] += 1
        return states

    def _check_source_candidates(self, projection):
        states = self.classify_source_candidates(projection)
        if not states:
            outcome = 'inconclusive'
        elif any(item['integrity'] == 'fail' for item in states):
            outcome = 'fail'
        else:
            outcome = 'pass'
        return ValidityCheckResult(
            self.SOURCE_CHECK_CODE,
            'current source candidate correspondence',
            ValidationOutcome(outcome),
            evidence={'candidates': states},
            reason=(
                'no source candidates'
                if not states
                else 'source candidates verified against current files'
                if outcome == 'pass'
                else 'one or more source candidates failed current-source verification'
            ),
        )

    def _aggregate(self, projection, code):
        states = self.classify_targets(projection)
        values = [s['checks'][code] for s in states]
        outcome = (
            'inconclusive'
            if not values and projection.get('source_candidates')
            else 'fail'
            if not values or 'fail' in values
            else 'inconclusive'
            if 'inconclusive' in values
            else 'pass'
        )
        return ValidityCheckResult(code, code.replace('_', ' '), ValidationOutcome(outcome),
            evidence={'targets': [{'file': s['file'], 'node_id': s.get('node_id'),
                                   'probable_class': s.get('probable_class'),
                                   'probable_method': s.get('probable_method'),
                                   'line_range': s.get('line_range'),
                                   'outcome': s['checks'][code],
                                   'reason': s['reasons'][code], 'source_sha256': s['source_sha256']}
                                  for s in states],
                      'active_zones_are_not_exclusions': code == 'runtime_authority_correspondence'},
            reason='no runtime targets' if not states else 'independent per-candidate evidence; no cross-target promotion')

    def _check_code_file(self, projection):
        return self._aggregate(projection, 'code_file_correspondence')
    def _check_symbols(self, projection):
        return self._aggregate(projection, 'symbol_correspondence')
    def _check_topology(self, projection):
        return self._aggregate(projection, 'topology_correspondence')
    def _check_runtime_authority(self, projection):
        return self._aggregate(projection, 'runtime_authority_correspondence')
    def _check_historical_continuity(self, projection):
        return self._aggregate(projection, 'historical_continuity_validity')

    def _structural_file_adjacency(self):
        """Source-proven structural file adjacency (structural edge types only)."""
        if self._structural_adjacency_cache is not None:
            return self._structural_adjacency_cache
        from pecs_query.evidence_contract import STRUCTURAL_RELATION_TYPES
        node_files = self.evidence.node_to_file()
        adjacency = set()
        for source, target, edge_type in self.evidence.edge_ids():
            if edge_type not in STRUCTURAL_RELATION_TYPES:
                continue
            left, right = node_files.get(source), node_files.get(target)
            if left and right and left != right:
                adjacency.add(frozenset((left, right)))
        self._structural_adjacency_cache = adjacency
        return adjacency

    def _declared_classes(self):
        """file -> declared class names (module-cache), computed once."""
        cached = getattr(self, "_declared_class_cache", None)
        if cached is None:
            from collections import defaultdict
            cached = defaultdict(set)
            for object_id, value in (self.evidence.locality_index or {}).items():
                if not isinstance(value, dict):
                    continue
                file_path = str(value.get("file") or "")
                class_name = str(value.get("class") or "")
                if file_path and class_name and str(object_id).endswith("." + class_name):
                    cached[file_path].add(class_name)
            self._declared_class_cache = dict(cached)
        return self._declared_class_cache

    def _convergent_owner(self, name, info, authoritative):
        """A file uniquely resolved by another requirement's convergence.

        Independent of the projection: it consults only pre-projection evidence
        — the resolved requirements and the classes each candidate file
        *declares*.  A file resolves this requirement when it declares a class
        matching this requirement AND a distinct class matching another
        authoritative requirement, and exactly one alternative file does so.

        Two query concepts landing on distinct source-declared classes in one
        module is a functional neighbourhood; scattered identifiers matching one
        member each are not.
        """
        from pecs_query.evidence_contract import identity, words
        others = {other: value for other, value in authoritative.items() if other != name}
        if not others:
            return None
        wanted = words(name)
        wanted_identity = identity(name)
        if not wanted and not wanted_identity:
            return None

        def matches(class_name):
            return (wanted and wanted & words(class_name)) or wanted_identity == identity(class_name)

        declared = self._declared_classes()
        resolvers = []
        for alternative in info['alternatives']:
            classes = declared.get(alternative)
            if not classes:
                continue
            if not any(matches(class_name) for class_name in classes):
                continue
            for other_name in others:
                other_words = words(other_name)
                other_identity = identity(other_name)
                if any(
                    (not matches(class_name))
                    and ((other_words & words(class_name)) or other_identity == identity(class_name))
                    for class_name in classes
                ):
                    resolvers.append(alternative)
                    break
        return resolvers[0] if len(resolvers) == 1 else None

    def _disambiguate_owner(self, name, info, files, authoritative):
        """Independent authority selecting one owner, or None.

        Uses exact indexed identity specificity or a source-proven relation to a
        separate explicitly grounded identity. Projection ranking is not proof.
        """
        from pecs_query.evidence_contract import identity, indexed_file_identities
        alternatives = info['alternatives']
        wanted = identity(name)
        if wanted:
            specific = [a for a in alternatives
                        if wanted in indexed_file_identities(
                            self.evidence.locality_index).get(a, set())]
            if len(specific) == 1:
                return specific[0]
        anchors = set()
        for other_name, other in authoritative.items():
            if other_name != name:
                anchors.update(file for file in other["alternatives"] if file in files)
        anchors -= set(alternatives)
        adjacency = self._structural_file_adjacency()
        structural = [alternative for alternative in alternatives
                      if any(frozenset((alternative, anchor)) in adjacency
                             for anchor in anchors)]
        if len(structural) == 1:
            return structural[0]
        return None

    def _check_coverage(self, projection):
        from pecs_query.evidence_contract import is_topology_query, explicit_symbols
        files = {t['file'] for t in self._targets(projection)}
        authority = self.requirement_authority
        authoritative = {name: info for name, info in authority.items()
                         if info['kind'] == 'identity'}
        supporting = sorted(name for name, info in authority.items()
                            if info['kind'] != 'identity')
        structural_support = {
            name: info.get('structural_support', [])
            for name, info in authority.items()
            if info.get('structural_support')
        }
        # Coverage obligations arise only from explicitly resolved identities.
        missing = [name for name, info in authoritative.items()
                   if not files.intersection(info['alternatives'])]
        source_names = {name for file in files for symbol in self._source(file).get('symbols', [])
                        for name in (symbol['name'], symbol['name'].split('.')[-1])}
        missing_symbols = [s for s in explicit_symbols(self.query) if s not in source_names]
        topology_query = is_topology_query(self.query)
        connected = True
        if topology_query:
            node_files = self.evidence.node_to_file()
            adjacency = {f: set() for f in files}
            for a, b, _ in self.evidence.edge_ids():
                left, right = node_files.get(a), node_files.get(b)
                if left in files and right in files:
                    adjacency[left].add(right); adjacency[right].add(left)
            reached = set(); pending = [next(iter(files))] if files else []
            while pending:
                file = pending.pop()
                if file not in reached:
                    reached.add(file); pending.extend(adjacency[file] - reached)
            connected = len(files) >= 2 and reached == files
        changed_artifacts = []
        for name, recorded in projection.get('projection_provenance', {}).items():
            if name not in {
                'locality_index.json',
                'topology_compact.json',
                'source_symbol_index.json',
            }:
                changed_artifacts.append(name)
                continue
            self.evidence._load(name)
            if recorded.get('sha256') != self.evidence.provenance.get(name, {}).get('sha256'):
                changed_artifacts.append(name)
        # (B) OWNER DISAMBIGUATION: independent from coverage. A multi-owner
        # authoritative requirement is resolved only by independent authority
        # evidence; otherwise it stays diagnostic (INCONCLUSIVE). The projection
        # is the object being validated, never proof of its own correctness.
        ambiguous = []
        disambiguation = {}
        for name, info in authoritative.items():
            if len(info['alternatives']) <= 1:
                continue
            owner = self._disambiguate_owner(name, info, files, authoritative)
            basis = "independent_identity_or_structural_relation"
            if owner is None:
                owner = self._convergent_owner(name, info, authoritative)
                basis = "class_scope_convergence"
            if owner is None:
                ambiguous.append(name)
            else:
                disambiguation[name] = {"owner": owner, "basis": basis}
        # Coverage is a read-only diagnostic; it never gates projection. It
        # reports explicit-identity coverage, ambiguity and selected-file
        # connectivity, but none of these is enforced as behavioural authority.
        covered = (bool(authoritative) and not missing and not missing_symbols
                   and not ambiguous and not changed_artifacts and connected)
        return ValidityCheckResult('locality_sufficient', 'query coverage (advisory diagnostic)',
            ValidationOutcome.PASS if covered else ValidationOutcome.INCONCLUSIVE,
            evidence={'requirements': self.requirements,
                      'requirement_authority': authority,
                      'explicit_identity_requirements': sorted(authoritative),
                      'discovery_requirements': supporting,
                      'structural_support': structural_support,
                      'coverage_provenance': {
                          name: {
                              'coverage_type': info.get('coverage_type', 'discovery'),
                              'explicit_identity': info.get('explicit_identity', False),
                              'structural_support': info.get('structural_support', []),
                          }
                          for name, info in authority.items()
                      },
                      'authoritative_requirements': {n: i['alternatives']
                                                     for n, i in authoritative.items()},
                      'supporting_concepts': supporting,
                      'missing_requirements': missing,
                      'ambiguous_requirements': ambiguous, 'missing_symbols': missing_symbols,
                      'owner_disambiguation': disambiguation,
                      'changed_artifacts': changed_artifacts,
                      'topology_query': topology_query, 'connected_selected_files': connected},
            reason='coverage sufficient (advisory, non-blocking)' if covered
                   else 'partial or unresolved query coverage (advisory, non-blocking)')

    def check(self, projection):
        checks = [self._aggregate(projection, code) for code in self.CHECK_CODES]
        if projection.get('source_candidates'):
            checks.append(self._check_source_candidates(projection))
        checks.append(self._check_coverage(projection))
        return checks

    def validated(self, projection):
        """Return (integrity_valid, checks) — read-only integrity, not acceptance.

        Integrity-valid means no integrity check FAILED (an INCONCLUSIVE result is
        UNKNOWN, which is permitted). Coverage and runtime/historical advisories
        never gate the projection.
        """
        checks = self.check(projection)
        integrity_codes = set(self.CHECK_CODES)
        mandatory = [c for c in checks if c.code in integrity_codes]
        source_candidates = projection.get('source_candidates') or []
        runtime_targets = projection.get('runtime_targets') or []
        source_check = next(
            (check for check in checks if check.code == self.SOURCE_CHECK_CODE),
            None,
        )
        if source_candidates and not runtime_targets:
            mandatory = [source_check] if source_check is not None else []
        # A retrieved-artifact change between projection and verification is a
        # currentness contradiction: it blocks the projection without asserting
        # behavioural ownership.
        stale_artifacts = any(
            c.code == 'locality_sufficient' and c.evidence.get('changed_artifacts')
            for c in checks
        )
        valid = bool(mandatory) and not stale_artifacts and not any(
            c.outcome == ValidationOutcome.FAIL for c in mandatory
        )
        return valid, checks


# ---------------------------------------------------------------------------
# Per-run provenance
# ---------------------------------------------------------------------------


def _bounded_trace_summary(trace: Any) -> Dict[str, Any]:
    """Bounded, reference-bearing summary of a heavy forensic trace.

    The full trace (candidate universe, evidence maps, rankings) is retained
    exactly once in the internal forensic record.  Consumer-visible run records
    carry only counts, a stable hash of the bounded candidate sample and
    truthful truncation flags, so a multi-run trace is never serialized once per
    run in the consumer response.  The trace is a read-only diagnostic view: no
    ranking or validation code reads it.
    """
    if not isinstance(trace, dict) or not trace:
        return {}
    import hashlib

    universe = trace.get("candidate_universe") or {}
    sample = universe.get("items") or []
    rankings = (
        "initial_ranking",
        "selected_initial_ranking",
        "functional_candidate_ranking",
        "discarded_initial_ranking",
    )
    return {
        "reference": "internal_forensic_trace",
        "candidate_universe_count": universe.get("count"),
        "candidate_universe_truncated": universe.get("truncated"),
        "candidate_sample_sha256": hashlib.sha256(
            json.dumps(sample, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest(),
        "evidence_by_candidate_count": len(trace.get("evidence_by_candidate") or {}),
        "ranking_counts": {name: len(trace.get(name) or []) for name in rankings},
    }


@dataclass
class RunRecord:
    run_index: int
    kind: RunKind
    attempt: str
    valid: bool
    acceptable: bool = False
    checks: List[Dict[str, Any]] = field(default_factory=list)
    targets: List[str] = field(default_factory=list)
    target_states: List[Dict[str, Any]] = field(default_factory=list)
    projection: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    search_terms: List[str] = field(default_factory=list)
    timestamp: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_index": self.run_index,
            "kind": self.kind.value,
            "attempt": self.attempt,
            "valid": self.valid,
            "acceptable": self.acceptable,
            "confidence": round(self.confidence, 3),
            "checks": self.checks,
            "targets": self.targets,
            "target_states": self.target_states,
            "search_terms": self.search_terms,
            "forensic_trace": _bounded_trace_summary(
                self.projection.get("_forensic_trace", {})
            ),
            "raw_projection_targets": self.projection.get("runtime_targets", []),
            "projection_provenance": self.projection.get("projection_provenance", {}),
            "validation_provenance": self.projection.get("validation_provenance", {}),
            "timestamp": self.timestamp,
        }


# ---------------------------------------------------------------------------
# Genuine re-search recovery controller
# ---------------------------------------------------------------------------


def _target_files(projection: Dict[str, Any]) -> List[str]:
    files: List[str] = []
    for item in projection.get("runtime_targets") or []:
        if not isinstance(item, dict):
            continue
        file_path = str(item.get("file") or item.get("probable_file") or "").strip()
        if file_path and file_path not in files:
            files.append(file_path)
    return files


def _target_node_ids(projection: Dict[str, Any]) -> List[str]:
    node_ids: List[str] = []
    for item in projection.get("runtime_targets") or []:
        if not isinstance(item, dict):
            continue
        node_id = str(item.get("node_id") or "").strip()
        if node_id and node_id not in node_ids:
            node_ids.append(node_id)
    return node_ids


def _confidence_of(projection: Dict[str, Any]) -> float:
    """PECS's existing numeric confidence score (kept separate from validity)."""
    projection = projection or {}
    pecs_status = projection.get("pecs_lite_status") or {}
    scalar = _as_float(pecs_status.get("authority_confidence"))
    if scalar > 0.0:
        return round(min(1.0, max(0.0, scalar)), 3)
    targets = projection.get("runtime_targets") or []
    target_confs = [
        _as_float(item.get("confidence"))
        for item in targets
        if isinstance(item, dict)
    ]
    mean = (sum(target_confs) / len(target_confs)) if target_confs else 0.0
    if mean > 0.0:
        return round(min(1.0, max(0.0, mean)), 3)
    return round(min(1.0, max(0.0, scalar)), 3)


ProjectionRunner = Callable[..., Dict[str, Any]]

class ProjectionRecoveryController:
    """Deterministic bounded-recovery gate around a PECS projection runner.

    The controller owns the recovery counter for a single query execution
    context. It is NOT recursive and never resets the counter mid-execution.
    """

    def __init__(
        self,
        runner: ProjectionRunner,
        workspace_root: Path,
        acceptance_threshold: float = DEFAULT_ACCEPTANCE_THRESHOLD,
        max_recovery_runs: int = MAX_RECOVERY_RUNS,
        query: str = "",
        runtime_available: bool = True,
        require_acceptance_threshold: bool = False,
    ):
        self.runner = runner
        self.materialization_offset = 0
        self.materialization_ids: List[str] = []
        self.materialization_is_targeted = False
        self.materialize_source_candidates = True
        self.source_manifest_limit = 12
        self.workspace_root = workspace_root.resolve()
        self.acceptance_threshold = max(0.0, min(1.0, float(acceptance_threshold)))
        self.max_recovery_runs = min(MAX_RECOVERY_RUNS, max(0, int(max_recovery_runs)))
        self.query = str(query or "")
        self.runtime_available = runtime_available
        # When True, acceptance requires the numeric confidence to reach the
        # threshold IN ADDITION to passing the five validity checks. When
        # False (the default for existing consumers), a projection that passes
        # the five mandatory context-validity checks is accepted regardless of
        # its raw confidence score, preserving existing working behaviour.
        self.require_acceptance_threshold = bool(require_acceptance_threshold)

        # Execution-context state (single query execution). Read-only integrity
        # verification: the controller never constructs behavioural authority.
        self.recovery_count = 0
        self.quarantined: List[str] = []
        self.runs: List[RunRecord] = []
        self.status: str = "failed"
        self.final_state: Optional[FinalState] = None  # retained for compatibility
        self.surrender_reason: SurrenderReason = SurrenderReason.NOT_APPLICABLE
        self._last_confidence: Optional[float] = None
        self._last_direction: Optional[str] = None
        self._best: Optional[RunRecord] = None
        self._last_validated_targets: List[str] = []
        self._last_rejected_targets: List[str] = []
        self._source_only_fallback: Optional[RunRecord] = None
        self._source_only_diagnostics: List[Dict[str, Any]] = []

    # -- public ------------------------------------------------------------

    def execute(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Run one query execution through read-only integrity verification.

        Recovery is triggered ONLY by an integrity failure or a projection with
        neither runtime targets nor verified current-source candidates. Weak
        evidence, incomplete query alignment, and the absence of optional
        runtime/historical evidence never trigger recovery.
        """
        self.recovery_count = 0
        self.quarantined = []
        self.runs = []
        self.status = "failed"
        self.final_state = None
        self.surrender_reason = SurrenderReason.NOT_APPLICABLE
        self._last_confidence = None
        self._last_direction = None
        self._best = None
        self._last_validated_targets = []
        self._last_rejected_targets = []
        self._source_only_fallback = None
        self._source_only_diagnostics = []

        try:
            initial = self._run(RunKind.INITIAL, attempt="initial", *args, **kwargs)
            self._capture_source_only_fallback(initial)
            source_verified = bool(
                self._source_only_fallback is not None
            )
            settled = (
                initial is not None
                and initial.valid
                and (bool(initial.targets) or source_verified)
            )
            while not settled and self.recovery_count < self.max_recovery_runs:
                record = self._run(
                    RunKind.RECOVERY,
                    attempt=f"recovery_{self.recovery_count + 1}",
                    *args,
                    **kwargs,
                )
                if record is None:
                    break
                settled = record.valid and bool(record.targets)
            return self._final_payload(*args, **kwargs)

        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("PECS context-validation pipeline failed: %s", exc)
            payload = self._final_payload(*args, **kwargs)
            payload["error"] = str(exc)
            return payload

    def validated(self) -> bool:
        """Read-only: True when a selected run is integrity-valid with targets."""
        selected = self._selected_run()
        return bool(selected and selected.valid and selected.targets)

    def _selected_run(self) -> Optional[RunRecord]:
        if self._source_only_fallback is not None:
            for run in reversed(self.runs):
                if self._has_grounded_runtime_candidate(run):
                    return run
            return self._source_only_fallback
        for run in reversed(self.runs):
            if run.valid and run.targets:
                return run
        return self._best

    def _query_action_subject_labels(self) -> Tuple[Set[str], Set[str]]:
        """Return explicit query actions and positive subjects in contract form."""
        from pecs_query.evidence_contract import query_functional_action_groups, query_term_groups
        from pecs_query.query_parser import QueryParser, query_term_roles

        terms = QueryParser.parse(self.query).terms
        actions = {
            label.casefold()
            for label, _aliases in query_functional_action_groups(
                terms, raw_query=self.query,
            )
        }
        roles = query_term_roles(terms, raw_query=self.query)
        subjects = {
            str(value).casefold()
            for value in roles.get("positive_functional_subjects", [])
            if value
        }
        subject_labels = {
            label.casefold()
            for label, _aliases in query_term_groups(terms)
            if label.casefold() in subjects
        }
        return actions, subject_labels

    def _candidate_covers_query_operation(self, candidate: Dict[str, Any]) -> bool:
        """Require one supported action and a distinguishing subject for eligibility.

        This is only a source-only candidate eligibility gate. It does not claim
        that every action in a compound query is covered or settle recovery.
        The caller separately requires current source identity and a verified
        same-child static route.
        """
        actions, subjects = self._query_action_subject_labels()
        if not actions or not subjects:
            return False
        matched_actions = {
            str(value).casefold()
            for value in candidate.get("matched_functional_actions", [])
            if value
        }
        matched_actions.update(
            str(value).casefold()
            for value in candidate.get("matched_function_terms", [])
            if value
        )
        context = candidate.get("matched_context")
        context = context if isinstance(context, dict) else {}
        matched_actions.update(
            str(value).casefold()
            for value in context.get("function", [])
            if value
        )
        matched_subjects = {
            str(value).casefold()
            for value in candidate.get("matched_functional_subjects", [])
            if value
        }
        matched_subjects.update(
            str(value).casefold()
            for value in (
                list(candidate.get("matched_class_terms", []) or [])
                + list(candidate.get("matched_function_terms", []) or [])
                + list(context.get("class", []) or [])
                + list(context.get("function", []) or [])
            )
            if value
        )
        # The bounded manifest can ground an explicit compound action/object
        # requirement from the callable name even when the legacy functional
        # action vocabulary does not encode that operation (for example,
        # ``get_mapping`` satisfies ``return selected page mappings``). Preserve
        # this already query-bound evidence through the source-only fallback;
        # integrity, current-source and same-child route checks remain separate
        # gates in _capture_source_only_fallback.
        from pecs_query.behavior_grounding import query_behavior
        contextual_requirements, _excluded = query_behavior(self.query)
        grounded_contextual = {
            str(value).casefold()
            for value in candidate.get("matched_contextual_requirements", [])
            if value
        }
        if grounded_contextual.intersection(
            str(value).casefold() for value in contextual_requirements
        ):
            return True
        generic_subjects = {
            "code", "content", "contents", "data", "feature", "file", "function",
            "implementation", "item", "module", "pages", "system", "table",
            "thing",
        }
        distinguishing_subjects = subjects - actions - generic_subjects
        return bool(actions & matched_actions) and bool(
            distinguishing_subjects & matched_subjects
        )

    def _capture_source_only_fallback(self, run: Optional[RunRecord]) -> None:
        """Retain a coherent first-run source view when unrelated targets fail.

        The fallback is never merged with a recovery run. It requires one or
        more materialized, independently current source candidates with exact
        same-child static routes and supported query action/subject evidence.
        At most three candidates are retained for the compact comparison card.
        """
        if run is None or not run.projection:
            return
        projection = run.projection
        manifest_ids = {
            str(item.get("candidate_id") or item.get("node_id") or "")
            for item in projection.get("source_candidate_manifest", []) or []
            if isinstance(item, dict)
        }
        states = {
            str(item.get("candidate_id") or ""): item
            for item in projection.get("source_candidate_validation", []) or []
            if isinstance(item, dict)
        }
        eligible = []
        for candidate in projection.get("source_candidates", []) or []:
            if not isinstance(candidate, dict):
                continue
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            state = states.get(candidate_id, {})
            if (
                candidate_id
                and candidate_id in manifest_ids
                and state.get("integrity") == "pass"
                and state.get("source_currentness") == "verified_current_source"
                and self._verified_current_child_route(candidate, self.workspace_root)
                and self._candidate_covers_query_operation(candidate)
            ):
                eligible.append(candidate)
        if not eligible:
            return
        eligible_count = len(eligible)
        actions, subjects = self._query_action_subject_labels()
        from pecs_query.behavior_grounding import query_behavior
        contextual_requirements, _excluded = query_behavior(self.query)
        selected: List[Dict[str, Any]] = []
        selected_ids: Set[str] = set()
        # Reserve one independently verified candidate for each explicit
        # contextual operation before filling the small source-only card. This
        # keeps a compound query's return/getter candidate from being crowded
        # out by repeated physical copies of its first operation.
        for label in contextual_requirements:
            match = next((
                candidate for candidate in eligible
                if label in {
                    str(value).casefold()
                    for value in candidate.get("matched_contextual_requirements", [])
                    if value
                }
                and str(candidate.get("candidate_id") or candidate.get("node_id") or "")
                not in selected_ids
            ), None)
            if match is None:
                continue
            candidate_id = str(match.get("candidate_id") or match.get("node_id") or "")
            selected.append(match)
            selected_ids.add(candidate_id)
            if len(selected) == 3:
                break
        # Prefer distinct callable identities for remaining card slots; retain
        # other physical copies in the full manifest and drill-down.
        seen_symbols = {
            ".".join(str(candidate.get(key) or "") for key in (
                "probable_class", "probable_method",
            )).casefold()
            for candidate in selected
        }
        for candidate in eligible:
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            if candidate_id in selected_ids or len(selected) >= 3:
                continue
            symbol = ".".join(str(candidate.get(key) or "") for key in (
                "probable_class", "probable_method",
            )).casefold()
            if symbol and symbol in seen_symbols:
                continue
            selected.append(candidate)
            selected_ids.add(candidate_id)
            if symbol:
                seen_symbols.add(symbol)
        if len(selected) < 3:
            for candidate in eligible:
                candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
                if candidate_id and candidate_id not in selected_ids:
                    selected.append(candidate)
                    selected_ids.add(candidate_id)
                    if len(selected) >= 3:
                        break
        eligible = selected

        import copy

        selected_ids = {
            str(item.get("candidate_id") or item.get("node_id") or "")
            for item in eligible
        }
        source_projection = copy.deepcopy(projection)
        source_projection["runtime_targets"] = []
        source_projection["source_candidates"] = [
            item for item in source_projection.get("source_candidates", []) or []
            if isinstance(item, dict)
            and str(item.get("candidate_id") or item.get("node_id") or "") in selected_ids
        ]
        source_projection["source_candidate_validation"] = [
            item for item in source_projection.get("source_candidate_validation", []) or []
            if isinstance(item, dict) and str(item.get("candidate_id") or "") in selected_ids
        ]
        for candidate in source_projection["source_candidates"]:
            matched_actions = actions.intersection(
                str(value).casefold()
                for value in candidate.get("matched_functional_actions", [])
                if value
            )
            matched_subjects = subjects.intersection(
                str(value).casefold()
                for value in candidate.get("matched_functional_subjects", [])
                if value
            )
            coverage = candidate.get("term_coverage")
            coverage = dict(coverage) if isinstance(coverage, dict) else {}
            coverage["functional_action_hits"] = sorted(matched_actions)
            coverage["functional_subject_hits"] = sorted(matched_subjects)
            coverage["missing_required_actions"] = sorted(actions - matched_actions)
            candidate["term_coverage"] = coverage
        source_projection["projection_view"] = "same_attempt_verified_source_only"
        source_projection["source_only_reason"] = (
            "Current child source candidates and static routes support the matched "
            "query actions and distinguishing subjects; unmatched actions remain "
            "explicit and unrelated or failed runtime rows stay diagnostic only."
        )
        source_projection["source_only_candidate_omitted_count"] = max(
            0, eligible_count - len(source_projection["source_candidates"])
        )
        runtime_diagnostics = []
        for item in run.target_states or []:
            runtime_diagnostics.append({
                "file": item.get("file"),
                "node_id": item.get("node_id"),
                "integrity": item.get("integrity", "unknown"),
                "disposition": (
                    "not_selected_for_query_operation"
                    if item.get("integrity") == "pass"
                    else "integrity_failure_or_unknown"
                ),
                "checks": item.get("checks", {}),
                "reasons": item.get("reasons", {}),
            })
        self._source_only_diagnostics = runtime_diagnostics[:12]
        source_projection["runtime_candidate_diagnostics"] = {
            "state": "retained_for_drilldown",
            "count": len(runtime_diagnostics),
            "truncated": len(runtime_diagnostics) > 12,
            "items": self._source_only_diagnostics,
        }
        self._source_only_fallback = replace(
            run,
            valid=True,
            acceptable=False,
            targets=[],
            target_states=[],
            projection=source_projection,
        )

    def _has_grounded_runtime_candidate(self, run: RunRecord) -> bool:
        """Keep a same-run, individually valid runtime candidate when action-bound."""
        actions, subjects = self._query_action_subject_labels()
        if not actions or not subjects:
            return False
        valid_keys = {
            _candidate_target_key(item)
            for item in run.target_states or []
            if item.get("integrity") == "pass"
        }
        for target in run.projection.get("runtime_targets", []) or []:
            if not isinstance(target, dict) or _candidate_target_key(target) not in valid_keys:
                continue
            evidence = target.get("candidate_bound_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            coverage = target.get("term_coverage")
            coverage = coverage if isinstance(coverage, dict) else {}
            target_actions = {
                str(value).casefold()
                for value in target.get("matched_functional_actions", [])
                if value
            }
            target_actions.update(
                str(value).casefold()
                for value in coverage.get("functional_action_hits", [])
                if value
            )
            target_actions.update(
                str(value).casefold()
                for value in evidence.get("matched_functional_actions", [])
                if value
            )
            target_subjects = {
                str(value).casefold()
                for value in target.get("matched_functional_subjects", [])
                if value
            }
            target_subjects.update(
                str(value).casefold()
                for value in coverage.get("functional_subject_hits", [])
                if value
            )
            target_subjects.update(
                str(value).casefold()
                for value in evidence.get("matched_functional_subjects", [])
                if value
            )
            if actions.issubset(target_actions) and subjects.intersection(target_subjects):
                return True
        return False

    @staticmethod
    def _verified_current_child_route(candidate: Dict[str, Any], root: Path) -> bool:
        """Require the no-write child preflight's exact current-source route."""
        if candidate.get("topology_state") not in {
            "child_scoped_static_possible_wiring",
            "current_source_static_possible_wiring",
        }:
            return False
        pointer = candidate.get("source_pointer")
        pointer = pointer if isinstance(pointer, dict) else {}
        if pointer.get("workspace_root") != str(root):
            return False
        evidence = candidate.get("candidate_bound_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        preflight = evidence.get("current_source_preflight")
        preflight = preflight if isinstance(preflight, dict) else {}
        static = evidence.get("static_graph_evidence")
        static = static if isinstance(static, dict) else {}
        if (
            preflight.get("state") != "verified_current_static_possible_wiring"
            or preflight.get("scope") != "nested_child"
            or preflight.get("workspace_root") != str(root)
            or preflight.get("source_sha256") != pointer.get("source_sha256")
            or preflight.get("line_range") != pointer.get("line_range")
            or static.get("state") != "available_static_possible_wiring"
            or static.get("workspace_root") != str(root)
            or str(static.get("graph_node_id") or "")
            != str(candidate.get("same_scope_graph_node_id") or "")
            or static.get("runtime_observation") != "unknown"
        ):
            return False
        wiring = evidence.get("candidate_wiring")
        wiring = wiring if isinstance(wiring, dict) else {}
        if str(wiring.get("candidate_node_id") or "") != str(
            candidate.get("same_scope_graph_node_id") or ""
        ):
            return False
        fallback = wiring.get("incoming_edge_fallback")
        fallback = fallback if isinstance(fallback, dict) else {}
        paths = list(wiring.get("paths")) if isinstance(wiring.get("paths"), list) else []
        paths.extend(
            fallback.get("paths") if isinstance(fallback.get("paths"), list) else []
        )
        return bool(paths) and wiring.get("runtime_observation") == "unknown"

    def _demote_stale_topology_with_current_child_route(
        self,
        projection: Dict[str, Any],
        checker: ContextValidityChecker,
        target_states: List[Dict[str, Any]],
        source_states: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Keep independently verified current-source evidence out of a stale graph lane.

        A persisted topology row with a proven old source revision remains a
        contradiction. It is excluded from the runtime-target lane only when an
        exact same-child, current-hash source candidate independently passes
        validation and carries a current-source static route. No runtime claim
        or persisted graph revision is promoted.
        """
        candidate_states = {
            str(item.get("candidate_id") or ""): item
            for item in source_states if isinstance(item, dict)
        }
        source_rows = [
            item for item in projection.get("source_candidates", []) or []
            if isinstance(item, dict)
        ]
        root = checker.workspace_root
        demoted: List[Dict[str, Any]] = []
        kept_targets: List[Dict[str, Any]] = []
        targets = projection.get("runtime_targets", []) or []

        for target in targets:
            if not isinstance(target, dict):
                kept_targets.append(target)
                continue
            target_key = _candidate_target_key(target)
            matching_states = [
                item for item in target_states
                if _candidate_target_key(item) == target_key
            ]
            state = matching_states[0] if len(matching_states) == 1 else None
            checks = state.get("checks", {}) if isinstance(state, dict) else {}
            reasons = state.get("reasons", {}) if isinstance(state, dict) else {}
            stale_topology_only = bool(
                isinstance(state, dict)
                and checks.get("code_file_correspondence") == "pass"
                and checks.get("symbol_correspondence") == "pass"
                and checks.get("topology_correspondence") == "fail"
                and "proven currentness contradiction"
                in str(reasons.get("topology_correspondence") or "")
            )
            matches = []
            if stale_topology_only:
                graph_node_id = str(target.get("node_id") or "")
                persisted = checker.evidence.locality_index.get(graph_node_id)
                persisted = persisted if isinstance(persisted, dict) else {}
                persisted_file = str(persisted.get("file") or "").replace("\\", "/")
                target_file = str(target.get("file") or "").replace("\\", "/")
                persisted_hash = str(persisted.get("source_sha256") or "")
                persisted_span = persisted.get("line_range")
                persisted_span = persisted_span if isinstance(persisted_span, dict) else {}
                target_pointer = target.get("source_pointer")
                target_pointer = target_pointer if isinstance(target_pointer, dict) else {}
                target_pointer_root = target_pointer.get("workspace_root")
                target_pointer_file = str(target_pointer.get("file") or target_file).replace("\\", "/")
                target_pointer_hash = str(
                    target_pointer.get("source_sha256")
                    or target.get("projection_source_sha256")
                    or target.get("source_sha256")
                    or ""
                )
                target_pointer_span = target_pointer.get("line_range")
                target_pointer_span = (
                    target_pointer_span if isinstance(target_pointer_span, dict) else {}
                )
                try:
                    target_pointer_root_matches = (
                        not target_pointer_root
                        or Path(str(target_pointer_root)).resolve() == root
                    )
                except (OSError, RuntimeError, ValueError, TypeError):
                    target_pointer_root_matches = False
                for candidate in source_rows:
                    candidate_id = str(
                        candidate.get("candidate_id") or candidate.get("node_id") or ""
                    )
                    candidate_state = candidate_states.get(candidate_id, {})
                    pointer = candidate.get("source_pointer")
                    pointer = pointer if isinstance(pointer, dict) else {}
                    if (
                        candidate_state.get("integrity") != "pass"
                        or candidate_state.get("source_currentness")
                        != "verified_current_source"
                        or not self._verified_current_child_route(candidate, root)
                        or str(candidate.get("file") or "").replace("\\", "/") != target_file
                        or str(candidate.get("source_sha256") or "")
                        != str(candidate_state.get("source_sha256") or "")
                        or str(pointer.get("source_sha256") or "")
                        != str(candidate_state.get("source_sha256") or "")
                        or str(candidate.get("same_scope_graph_node_id") or "")
                        != graph_node_id
                        or persisted_file != target_file
                        or not persisted_hash
                        or persisted_hash == str(candidate_state.get("source_sha256") or "")
                        or not target_pointer_root_matches
                        or target_pointer_file != target_file
                        or (
                            target_pointer_hash
                            and target_pointer_hash != persisted_hash
                            and target_pointer_hash != str(candidate_state.get("source_sha256") or "")
                        )
                        or (
                            target_pointer_hash == persisted_hash
                            and persisted_span
                            and target_pointer_span
                            and persisted_span != target_pointer_span
                        )
                        or (
                            target_pointer_hash == str(candidate_state.get("source_sha256") or "")
                            and target_pointer_span
                            and target_pointer_span != candidate_state.get("line_range")
                        )
                    ):
                        continue
                    matches.append(candidate)

            if len(matches) != 1:
                kept_targets.append(target)
                continue

            candidate = matches[0]
            candidate_id = str(candidate.get("candidate_id") or candidate.get("node_id") or "")
            stale_hashes = [persisted_hash]
            index_provenance = checker.evidence.provenance.get("locality_index.json", {})
            pointer = candidate.get("source_pointer", {})
            pointer = pointer if isinstance(pointer, dict) else {}
            conflict = {
                "type": "persisted_topology_revision_conflicts_with_current_source",
                "state": "observed",
                "artifact": ".pecs/locality_index.json",
                "artifact_sha256": index_provenance.get("sha256"),
                "persisted_source_sha256": stale_hashes,
                "persisted_line_range": dict(persisted_span) if persisted_span else None,
                "projected_target_line_range": dict(target.get("line_range") or {}),
                "current_source_pointer": {
                    "workspace_root": pointer.get("workspace_root"),
                    "file": pointer.get("file"),
                    "line_range": pointer.get("line_range"),
                    "source_sha256": pointer.get("source_sha256"),
                },
                "runtime_observation": "unknown",
                "interpretation": (
                    "Stale persisted topology target demoted; current-source identity "
                    "and child-scoped static route are independently verified."
                ),
            }
            bound = candidate.get("candidate_bound_evidence")
            bound = dict(bound) if isinstance(bound, dict) else {}
            contradictions = bound.get("contradictions")
            contradictions = dict(contradictions) if isinstance(contradictions, dict) else {}
            observed = contradictions.get("observed")
            observed = list(observed) if isinstance(observed, list) else []
            observed.append(conflict)
            contradictions.update({"state": "observed", "observed": observed})
            bound["contradictions"] = contradictions
            candidate["candidate_bound_evidence"] = bound
            demoted.append({
                "candidate_id": candidate_id,
                "stale_graph_node_id": str(target.get("node_id") or ""),
                "file": str(target.get("file") or ""),
                "persisted_line_range": dict(persisted_span) if persisted_span else None,
                "current_line_range": dict(candidate.get("line_range") or {}),
                "state": "stale_topology_lane_demoted",
                "source_currentness": "verified_current_source",
                "static_wiring": "available_static_possible_wiring",
                "runtime": "unknown",
                "conflict": conflict,
            })
            stale_node = str(target.get("node_id") or "")
            if stale_node and stale_node not in self.quarantined:
                # Quarantine only the stale graph identity. The separate source
                # candidate ID and physical file remain eligible for recovery.
                self.quarantined.append(stale_node)

        if demoted:
            projection["runtime_targets"] = kept_targets
            existing = projection.get("stale_topology_demotions")
            existing = list(existing) if isinstance(existing, list) else []
            projection["stale_topology_demotions"] = [*existing, *demoted]
            summary = projection.get("source_candidate_manifest_summary")
            if isinstance(summary, dict):
                summary["stale_topology_demoted_count"] = len(demoted)
        return demoted

    def _evidence_validation_summary(self) -> Dict[str, Any]:
        """Read-only per-target integrity summary for the selected run.

        Integrity state is descriptive (pass / unknown / fail) and is never a
        behavioural-authority or acceptance verdict. Optional authority evidence
        (runtime/historical) is reported separately and stays advisory.
        """
        selected = self._selected_run()
        if selected is None:
            return {
                "projection_integrity_valid": False,
                "integrity_pass": [],
                "integrity_unknown": [],
                "integrity_fail": [],
            }
        target_states = selected.target_states or []

        def _entry(item: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "file": item.get("file", ""),
                "node_id": item.get("node_id", ""),
                "confidence": round(float(item.get("confidence", 0.0) or 0.0), 3),
                "integrity": item.get("integrity", "unknown"),
                "checks": item.get("checks", {}),
                "reasons": item.get("reasons", {}),
                "optional_authority": item.get("optional_authority", {}),
                "run_index": selected.run_index,
                "run_attempt": selected.attempt,
                "evidence_basis": item.get("evidence_basis"),
                "source_sha256": item.get("source_sha256"),
            }

        return {
            "projection_integrity_valid": bool(
                selected.valid and (selected.targets or selected is self._source_only_fallback)
            ),
            "selected_evidence_kind": (
                "source_only" if selected is self._source_only_fallback else "runtime_or_mixed"
            ),
            "integrity_pass": [_entry(i) for i in target_states if i.get("integrity") == "pass"],
            "integrity_unknown": [_entry(i) for i in target_states if i.get("integrity") == "unknown"],
            "integrity_fail": [_entry(i) for i in target_states if i.get("integrity") == "fail"],
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "pecs.context_validation.v1",
            "validation_state": "read_only",
            "status": self.status,
            "recovery_count": self.recovery_count,
            "max_recovery_runs": self.max_recovery_runs,
            "runs": [run.to_dict() for run in self.runs],
            "confidence_progression": [
                {"run_index": run.run_index, "confidence": run.confidence}
                for run in self.runs
            ],
            "integrity_failures": self._validation_failures(),
            "quarantined_evidence": self.quarantined,
            "evidence_validation": self._evidence_validation_summary(),
        }

    # -- internals ---------------------------------------------------------

    def _run(
        self,
        kind: RunKind,
        attempt: str,
        *args: Any,
        **kwargs: Any,
    ) -> Optional[RunRecord]:
        """Run the projection once and validate it."""
        if kind == RunKind.RECOVERY:
            self.recovery_count += 1

        kwargs = dict(kwargs)
        kwargs.setdefault("materialize_source_candidates", True)
        kwargs.setdefault("source_manifest_limit", 12)
        if kind == RunKind.RECOVERY:
            # Genuine re-search: pass a bounded search-breadth hint plus the
            # execution-context quarantine so the pipeline cannot simply
            # rediscover the rejected evidence.
            kwargs["search_breadth"] = self.recovery_count
            kwargs["quarantine"] = list(self.quarantined)
            kwargs["materialization_offset"] = (
                self.materialization_offset if self.materialization_is_targeted
                else self.recovery_count * 12
            )
            kwargs["materialization_ids"] = (
                list(self.materialization_ids) if self.materialization_is_targeted else None
            )
            kwargs["materialize_source_candidates"] = self.materialize_source_candidates
            kwargs["source_manifest_limit"] = self.source_manifest_limit
        else:
            kwargs.pop("search_breadth", None)
            kwargs.pop("quarantine", None)
            kwargs["materialization_offset"] = self.materialization_offset
            kwargs["materialization_ids"] = (
                list(self.materialization_ids) if self.materialization_is_targeted else None
            )
            kwargs["materialize_source_candidates"] = self.materialize_source_candidates
            kwargs["source_manifest_limit"] = self.source_manifest_limit

        try:
            projection = self.runner(*args, **kwargs)
        except Exception as exc:
            logger.warning("PECS run %s raised: %s", attempt, exc)
            projection = {
                "schema": "pecs_lite.runtime_projection.error.v1",
                "error": str(exc),
                "runtime_targets": [],
                "secondary_neighbors": [],
                "pecs_lite_status": {"authority_confidence": 0.0},
                "metrics": {"locality_breadth_score": 1.0},
            }

        if projection is None or not isinstance(projection, dict):
            return None

        source_manifest = projection.get('source_candidate_manifest')
        if isinstance(source_manifest, list):
            materialized = {
                str(item.get('candidate_id') or item.get('node_id') or '')
                for item in projection.get('source_candidates') or []
                if isinstance(item, dict)
            }
            for item in source_manifest:
                if isinstance(item, dict):
                    node_id = str(item.get('candidate_id') or '')
                    item['materialization_state'] = (
                        'materialized_pending_validation' if node_id in materialized
                        else 'unvalidated_deferred'
                    )
                    item['recommendation'] = False
            counts = projection.get('source_candidate_manifest_summary')
            if isinstance(counts, dict):
                counts['full_validation'] = 'materialized_candidates_only'
                counts['fully_validated'] = 0

        source_index_manifest = projection.get('_source_symbol_index_manifest')
        if isinstance(source_index_manifest, dict):
            from runtime.workspace.source_symbol_index import SourceSymbolIndex
            source_index = SourceSymbolIndex(
                Path(str(source_index_manifest.get('root') or self.workspace_root)),
                source_index_manifest.get('files', {}),
            )
        else:
            source_index = None
        checker = ContextValidityChecker(
            workspace_root=self.workspace_root,
            query=self.query or str(kwargs.get("query", "")),
            quarantined=self.quarantined,
            runtime_available=self.runtime_available,
            source_symbol_index=source_index,
        )
        source_candidate_states = checker.classify_source_candidates(projection)
        target_states = checker.classify_targets(projection)
        self._demote_stale_topology_with_current_child_route(
            projection, checker, target_states, source_candidate_states
        )
        valid, checks = checker.validated(projection)  # integrity-valid (read-only)
        # Per-target read-only integrity classification; optional authority
        # evidence (runtime/historical) is advisory and never sets the state.
        target_states = checker.classify_targets(projection)
        source_candidate_states = checker.classify_source_candidates(projection)
        if source_candidate_states:
            projection["source_candidate_validation"] = source_candidate_states
            summary = projection.get('source_candidate_manifest_summary')
            if isinstance(summary, dict):
                summary['fully_validated'] = sum(
                    state.get('candidate_id') in {
                        str(item.get('candidate_id') or '')
                        for item in (projection.get('source_candidate_manifest') or [])
                        if isinstance(item, dict)
                    }
                    for state in source_candidate_states
                )
        projection.pop('_source_symbol_index', None)
        projection.pop('_source_symbol_index_manifest', None)
        projection["validation_provenance"] = checker.evidence.provenance
        confidence = _confidence_of(projection)
        # Read-only integrity verification: no acceptance threshold, no
        # behavioural-authority decision. Confidence is reported, not gated.
        acceptable = valid
        targets = _target_files(projection)
        failed_targets = [
            item["file"]
            for item in target_states
            if item.get("integrity") == "fail"
        ]
        validated_targets = [
            item["file"]
            for item in target_states
            if item.get("integrity") == "pass"
        ]

        run_index = len(self.runs) + 1
        record = RunRecord(
            run_index=run_index,
            kind=kind,
            attempt=attempt,
            valid=valid,
            acceptable=acceptable,
            checks=[check.to_dict() for check in checks],
            targets=targets,
            target_states=target_states,
            projection=projection,
            search_terms=_extract_terms(self.query or str(kwargs.get("query", ""))),
            confidence=confidence,
            timestamp=datetime.utcnow().isoformat() + "Z",
        )
        self.runs.append(record)

        def quality(run):
            states = run.target_states or []
            return (
                int(run.valid),
                sum(t.get('integrity') == 'pass' for t in states),
                -sum(t.get('integrity') == 'fail' for t in states),
                run.confidence,
            )
        if self._best is None or quality(record) > quality(self._best):
            self._best = record

        # Quarantine is integrity-driven: only targets that FAIL integrity are
        # excluded from a recovery re-search. Historical/authority evidence never
        # quarantines a target.
        for item in target_states:
            if item.get("integrity") != "fail":
                continue
            file_path = item.get("file", "")
            node_id = item.get("node_id", "")
            if file_path and file_path not in self.quarantined:
                self.quarantined.append(file_path)
            if node_id and node_id not in self.quarantined:
                self.quarantined.append(node_id)

        self._last_confidence = confidence
        self._last_validated_targets = validated_targets
        self._last_rejected_targets = failed_targets
        return record

    def _validation_failures(self) -> List[Dict[str, Any]]:
        failures: List[Dict[str, Any]] = []
        for run in self.runs:
            for check in run.checks:
                if check.get("outcome") in {"fail", "inconclusive"}:
                    failures.append(
                        {
                            "run_index": run.run_index,
                            "attempt": run.attempt,
                            "check": check.get("code", ""),
                            "outcome": check.get("outcome", ""),
                            "reason": check.get("reason", ""),
                        }
                    )
        return failures

    def _final_payload(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Return the best diagnostic projection with read-only annotations.

        Every ``runtime_targets`` item is stamped with its own ``integrity``
        state (pass/unknown/fail), per-check outcomes, and ``optional_authority``
        (runtime/historical advisories). The projection is advisory: PECS does not
        assert behavioural ownership, and there is no accept/reject gate.
        """
        selected = self._selected_run()
        states = (selected.target_states or []) if selected else []
        source_states = (
            selected.projection.get("source_candidate_validation") or []
            if selected else []
        )
        source_only_verified = bool(
            selected
            and not states
            and selected.projection.get("projection_view")
            == "same_attempt_verified_source_only"
            and source_states
            and all(item.get("integrity") == "pass" for item in source_states)
        )
        if source_only_verified:
            self.status = "source_only"
        elif not states or any(s.get("integrity") == "fail" for s in states):
            self.status = "failed"
        elif any(s.get("integrity") == "unknown" for s in states):
            self.status = "partial"
        else:
            self.status = "success"

        result: Dict[str, Any] = {}
        if selected is not None:
            result = dict(selected.projection)
            state_by_candidate = {
                _candidate_target_key(item): item
                for item in (selected.target_states or [])
            }
            stamped_targets: List[Dict[str, Any]] = []
            for target in result.get("runtime_targets", []) or []:
                if not isinstance(target, dict):
                    continue
                stamped = dict(target)
                state = state_by_candidate.get(_candidate_target_key(target), {})
                if state:
                    stamped["integrity"] = state.get("integrity", "unknown")
                    stamped["validation_checks"] = state.get("checks", {})
                    stamped["validation_reasons"] = state.get("reasons", {})
                    stamped["optional_authority"] = state.get("optional_authority", {})
                    stamped["evidence_basis"] = state.get("evidence_basis")
                    stamped["source_sha256"] = state.get("source_sha256")
                else:
                    stamped["integrity"] = "unknown"
                stamped_targets.append(stamped)
            result["runtime_targets"] = stamped_targets
            source_state_by_candidate = {
                str(item.get("candidate_id") or ""): item
                for item in source_states
                if isinstance(item, dict)
            }
            stamped_source_candidates = []
            for candidate in result.get("source_candidates", []) or []:
                if not isinstance(candidate, dict):
                    continue
                stamped = dict(candidate)
                state = source_state_by_candidate.get(
                    str(candidate.get("candidate_id") or candidate.get("node_id") or "")
                )
                if state:
                    stamped["integrity"] = state.get("integrity")
                    stamped["source_currentness"] = state.get("source_currentness")
                    stamped["validation_checks"] = state.get("checks", {})
                    stamped["validation_reasons"] = state.get("reasons", [])
                    stamped["source_sha256"] = state.get("source_sha256")
                else:
                    stamped["integrity"] = "unknown"
                stamped_source_candidates.append(stamped)
            result["source_candidates"] = stamped_source_candidates

        result["status"] = self.status
        result["validation_state"] = "read_only"
        result["pecs_context_validation"] = self.to_dict()
        result["validated_confidence"] = selected.confidence if selected else 0.0
        result["pecs_context_validation"]["selected_run_index"] = selected.run_index if selected else None
        result["pecs_context_validation"]["authority_basis"] = "supported_structural_locality"
        result["pecs_context_validation"]["runtime_confirmed"] = bool(selected and selected.valid and all(
            t.get("checks", {}).get("runtime_authority_correspondence") == "pass"
            for t in (selected.target_states or [])))
        return result

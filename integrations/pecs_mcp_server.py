"""PECS MCP Server — Model Context Protocol adapter for PECS.

This is a minimal, experimental MCP server that exposes existing PECS
functionality through seven tools. It is ONLY a transport adapter — no
engineering logic, projection logic, or query interpretation lives here.

Protocol: JSON-RPC 2.0 over stdio (MCP).
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext, redirect_stdout
import json
import math
import logging
import re
import sys
from pathlib import Path
from typing import Any, Dict

from integrations.pecs_service_facade import PECSServiceFacade
from pecs_pro.persistence_guard import strict_no_write

logger = logging.getLogger(__name__)


def _format_without_persistence(no_write: bool, callback, *args, **kwargs):
    """Keep strict no-write active during post-consult response shaping."""
    with (strict_no_write() if no_write else nullcontext()):
        return callback(*args, **kwargs)

# ---------------------------------------------------------------------------
# MCP Protocol constants
# ---------------------------------------------------------------------------

JSONRPC_VERSION = "2.0"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
SERVER_INFO = {
    "name": "pecs-mcp",
    "version": "1.0.0-alpha1",
}
CAPABILITIES = {
    "tools": {},
}

# ---------------------------------------------------------------------------
# Tool definitions (MCP tool descriptor list)
# ---------------------------------------------------------------------------

TOOLS: list[Dict[str, Any]] = [
    {
        "name": "pecs_consult",
        "description": (
            "Primary PECS engineering consultation. Returns deterministic "
            "engineering evidence for a free-text query: locality, projected "
            "files, authority, confidence, and related workspace information."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Free-text engineering query (e.g. 'find the annotation rendering code')",
                },
                "profile": {
                    "type": "string",
                    "enum": ["small", "medium", "large"],
                    "description": "Projection profile (default: medium)",
                },
                "response_view": {
                    "type": "string",
                    "enum": ["consumer_summary.v1", "consumer_summary.v2", "compact_ordinary.v2", "locality_card.v1", "locality_card.v2", "locality_card.v3"],
                    "description": "Optional response view (default: consumer_summary.v1 for compatibility; request locality_card.v3 for the compact locality projection; consumer_summary.v2 remains available for legacy clients)",
                },
                "strict_no_write": {
                    "type": "boolean",
                    "description": (
                        "STRICT_NO_WRITE: run the consultation without persisting "
                        "forensic records, telemetry or temporary files"
                    ),
                },
                "source_workspace_root": {
                    "type": "string",
                    "description": (
                        "Optional existing child workspace under the server's pinned "
                        "workspace; code retrieval uses this scope and parent history "
                        "remains separately attributed."
                    ),
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pecs_consult_validated",
        "description": (
            "Context-validated PECS engineering consultation. The mandatory "
            "context-validity gate runs inside the shared consultation path: "
            "the projection must pass the five context-validity checks "
            "(current code/file, explicit symbol, current topology, runtime "
            "authority where available, historical continuity validity). "
            "When validation fails the gate performs at most two bounded "
            "recovery runs that genuinely re-search beyond the rejected "
            "evidence, then surrenders with the best available diagnostic "
            "result. Response includes a pecs_context_validation envelope "
            "with per-run checks, confidence progression, recovery count, "
            "quarantine provenance, whole-query coverage, and surrender reason. "
            "Surrender is diagnostic data, not an external rejection outcome."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Free-text engineering query",
                },
                "profile": {
                    "type": "string",
                    "enum": ["small", "medium", "large"],
                    "description": "Projection profile (default: medium)",
                },
                "response_view": {
                    "type": "string",
                    "enum": ["consumer_summary.v1", "consumer_summary.v2", "compact_ordinary.v2", "locality_card.v1", "locality_card.v2", "locality_card.v3"],
                    "description": "Optional response view (default: consumer_summary.v1 for compatibility; request locality_card.v3 for the compact locality projection; consumer_summary.v2 remains available for legacy clients)",
                },
                "acceptance_threshold": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "description": "Minimum validated confidence to accept (default: 0.70)",
                },
                "strict_no_write": {
                    "type": "boolean",
                    "description": (
                        "STRICT_NO_WRITE: run the consultation without persisting "
                        "forensic records, telemetry or temporary files"
                    ),
                },
                "source_workspace_root": {
                    "type": "string",
                    "description": (
                        "Optional existing child workspace under the server's pinned "
                        "workspace; code retrieval uses this scope and parent history "
                        "remains separately attributed."
                    ),
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pecs_projection",
        "description": (
            "Retrieve a cached projection, or selectively retrieve one candidate, "
            "episode, or cited source event without returning the full consultation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "projection_id": {
                    "type": "string",
                    "description": "Session projection id; omit for the last consult in this session",
                },
                "candidate_id": {
                    "type": "string",
                    "description": "Select one exact candidate node_id",
                },
                "source_workspace_root": {
                    "type": "string",
                    "description": "Existing child workspace root for a fresh exact candidate/page materialization",
                },
                "candidate_offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Select a page of candidate details starting at this offset",
                },
                "candidate_limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "Maximum candidates returned by a candidate page",
                },
                "episode_id": {
                    "type": "string",
                    "description": "Select one exact episode_id",
                },
                "source_thread_id": {
                    "type": "string",
                    "description": "Cited source thread_id (requires the other source fields)",
                },
                "source_turn_id": {
                    "type": "string",
                    "description": "Cited source turn_id (requires the other source fields)",
                },
                "source_message_id": {
                    "type": "string",
                    "description": "Cited source message_id (requires the other source fields)",
                },
                "source_sha256": {
                    "type": "string",
                    "description": "Expected text hash for exact source verification",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pecs_explain",
        "description": (
            "Diagnose why PECS returns specific results for a query. Returns "
            "parsing, locality, and topology match analysis."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Query to explain",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pecs_health",
        "description": (
            "PECS diagnostic information: daemon status, workspace "
            "indexed state, version, continuity and graph availability."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "pecs_history_audit",
        "description": "Retrieve sourced, paginated conversation turns and explicit source coverage. Historical context is independent of code-locality validation and does not determine current runtime authority or bug resolution.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "thread_ids": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "minimum": 0},
                "full_text": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pecs_record_locality_access",
        "description": (
            "Record a caller-reported file or range access in the workspace's "
            "existing PECS chat history. This is access telemetry, not proof "
            "of code execution, edit success, or causal identity."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Lowercase short client or IDE identifier (for example codex, cursor, vscode, or other).",
                },
                "signal": {
                    "type": "string",
                    "enum": ["consumer_inspected_range", "consumer_opened_file", "ide_document_open", "ide_active_range"],
                },
                "file": {"type": "string", "description": "Workspace-relative file path"},
                "line_range": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "integer", "minimum": 1},
                        "end": {"type": "integer", "minimum": 1},
                    },
                    "required": ["start", "end"],
                    "additionalProperties": False,
                },
                "source_sha256": {"type": "string"},
                "observed_at": {"type": "string"},
                "source_event_id": {"type": "string"},
            },
            "required": ["source", "signal", "file"],
            "additionalProperties": False,
        },
    },
]

for _tool in TOOLS:
    _tool["inputSchema"]["properties"]["workspace_root"] = {
        "type": "string", "description": "Optional workspace root; must equal the server's pinned workspace"
    }

# ---------------------------------------------------------------------------
# Request handlers
# ---------------------------------------------------------------------------


def _handle_initialize(params: Dict[str, Any]) -> Dict[str, Any]:
    requested = params.get("protocolVersion")
    protocol_version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[-1]
    return {
        "protocolVersion": protocol_version,
        "capabilities": CAPABILITIES,
        "serverInfo": SERVER_INFO,
    }


def _handle_tools_list(params: Dict[str, Any]) -> Dict[str, Any]:
    return {"tools": TOOLS}


def _handle_tools_call(
    params: Dict[str, Any], facade: PECSServiceFacade
) -> Dict[str, Any]:
    if not isinstance(params, dict):
        raise ValueError("Invalid params: params must be an object")

    name = params.get("name", "")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Invalid params: tool name is required")

    raw_arguments = params.get("arguments", {})
    if raw_arguments is None:
        raw_arguments = {}
    if not isinstance(raw_arguments, dict):
        raise ValueError("Invalid params: arguments must be an object")

    arguments = dict(raw_arguments)
    supplied_root = arguments.pop("workspace_root", None)
    if supplied_root is not None:
        if not isinstance(supplied_root, str) or Path(supplied_root).resolve() != facade.workspace_root:
            raise ValueError("workspace_root must match the server's pinned workspace")
    descriptor = next((tool for tool in TOOLS if tool["name"] == name), None)
    if descriptor is None:
        raise ValueError(f"Unknown tool: {name}")
    schema = descriptor["inputSchema"]
    unknown = set(arguments) - set(schema["properties"])
    if unknown:
        raise ValueError("Unknown arguments: " + ", ".join(sorted(unknown)))
    for field in schema.get("required", []):
        if field not in arguments:
            raise ValueError(f"Missing required argument: {field}")
    for field, value in arguments.items():
        spec = schema["properties"][field]
        if spec["type"] == "string" and not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        if spec["type"] == "number" and (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= 1
        ):
            raise ValueError(f"{field} must be a finite number between 0 and 1")
        if spec["type"] == "integer" and (isinstance(value, bool) or not isinstance(value, int)
                                           or value < spec.get("minimum", value) or value > spec.get("maximum", value)):
            raise ValueError(f"Invalid {field}")
        if spec["type"] == "boolean" and not isinstance(value, bool):
            raise ValueError(f"{field} must be a boolean")
        if spec["type"] == "array" and (not isinstance(value, list) or
                                       not all(isinstance(item, str) for item in value)):
            raise ValueError(f"{field} must be a list of strings")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError(f"Invalid {field}")
    if name != "pecs_history_audit" and "query" in arguments and not arguments["query"].strip():
        raise ValueError("query must be nonblank")

    tool_map = {
        "pecs_consult": _exec_consult,
        "pecs_consult_validated": _exec_consult_validated,
        "pecs_projection": _exec_projection,
        "pecs_explain": _exec_explain,
        "pecs_health": _exec_health,
        "pecs_history_audit": _exec_history_audit,
        "pecs_record_locality_access": _exec_record_locality_access,
    }

    executor = tool_map.get(name)
    if executor is None:
        raise ValueError(f"Unknown tool: {name}")

    try:
        no_write = bool(arguments.get("strict_no_write", False))
        with (strict_no_write() if no_write else nullcontext()):
            result = executor(facade, arguments)
        # Ordinary MCP consults use a versioned compact view. The facade and CLI
        # retain the full machine-readable consultation behind projection handles.
        if name in {"pecs_consult", "pecs_consult_validated"}:
            projection_id = str(result.get("projection_id") or "") if isinstance(result, dict) else ""
            view = arguments.get("response_view", "consumer_summary.v1")
            if view == "locality_card.v3" and projection_id:
                facade._remember_projection_response_view(projection_id, view)
            if view == "consumer_summary.v1":
                from integrations.consumer_output import compact_consult_result
                result = _format_without_persistence(
                    no_write, compact_consult_result,
                    result, projection_id=projection_id,
                    workspace_root=str(getattr(facade, "workspace_root", "")),
                    retained_manifest=facade.retained_candidate_manifest(projection_id),
                )
            elif view == "consumer_summary.v2":
                from integrations.consumer_output_v2 import compact_consult_result_v2
                if projection_id:
                    # v2 presents the same bounded, three-row locality order
                    # as v3, so candidate_offset drill-down must use that order
                    # instead of the larger raw source manifest.
                    facade._remember_projection_response_view(projection_id, "locality_card.v3")
                result = _format_without_persistence(
                    no_write, compact_consult_result_v2,
                    result, projection_id=projection_id,
                    workspace_root=str(getattr(facade, "workspace_root", "")),
                )
            elif isinstance(result, dict) and projection_id:
                if view == "locality_card.v1":
                    result = _format_without_persistence(
                        no_write, facade.compact_locality_card_v1,
                        result, projection_id,
                    )
                elif view == "locality_card.v2":
                    result = _format_without_persistence(
                        no_write, facade.compact_locality_card_v2,
                        result, projection_id, str(facade.workspace_root)
                    )
                elif view == "locality_card.v3":
                    from integrations.consumer_output_v3 import compact_locality_card_v3_for_mcp
                    result = _format_without_persistence(
                        no_write, compact_locality_card_v3_for_mcp,
                        result, projection_id=projection_id,
                        workspace_root=str(facade.workspace_root),
                        runtime_log_quality=facade.retained_runtime_log_quality(
                            projection_id
                        ),
                    )
                elif view == "compact_ordinary.v2":
                    result = _format_without_persistence(
                        no_write, facade.compact_ordinary_response_v2,
                        result, projection_id,
                    )
                else:
                    from integrations.consumer_output import failure_consult_result
                    result = failure_consult_result(message="PECS could not safely produce the requested response view.")
            else:
                from integrations.consumer_output import failure_consult_result
                result = failure_consult_result(message="PECS could not safely produce the requested response view.")
        if (name in {"pecs_consult", "pecs_consult_validated"}
                and arguments.get("response_view", "consumer_summary.v1") in {
                    "consumer_summary.v1", "consumer_summary.v2", "locality_card.v3"
                }):
            if arguments.get("response_view") == "locality_card.v3":
                from integrations.consumer_output_v3 import locality_card_v3_text
                return {
                    "content": [{"type": "text", "text": locality_card_v3_text(result)}],
                    "isError": False,
                }
            encoded_result = json.dumps(result, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            from integrations.consumer_output import MAX_CONSUMER_RESPONSE_BYTES, failure_consult_result
            if len(encoded_result.encode("utf-8")) > MAX_CONSUMER_RESPONSE_BYTES:
                encoded_result = json.dumps(
                    failure_consult_result(message="PECS result exceeded the safe response limit."),
                    ensure_ascii=True, separators=(",", ":"), allow_nan=False,
                )
            return {"content": [{"type": "text", "text": encoded_result}], "isError": False}
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=True, allow_nan=False)}],
                "isError": False}
    except Exception as exc:
        # Full detail stays in the server's own log. The client receives the
        # exception type and a path/credential-redacted message so internal
        # locations are never disclosed.
        logger.exception("PECS tool execution failed: %s", name)
        if name in {"pecs_consult", "pecs_consult_validated"}:
            from integrations.consumer_output import failure_consult_result
            text = json.dumps(failure_consult_result(), ensure_ascii=True, separators=(",", ":"))
        else:
            text = f"{type(exc).__name__}: {_public_error_message(exc)}"
        return {"content": [{"type": "text", "text": text}], "isError": True}


def _public_error_message(exc: BaseException) -> str:
    """Return a non-sensitive message for a validated client error.

    Filesystem paths are redacted so a validation message can never disclose
    workspace locations. The full exception is still logged by the caller.
    """
    message = str(exc).strip() or "PECS request rejected"
    message = re.sub(r"(?:/[\w.\-]+)+", "<path>", message)
    message = re.sub(r"(?i)([a-z][a-z0-9+.\-]*://)[^\s/@]+@", r"\1<redacted>@", message)
    original = str(exc)
    if "source_workspace_root" in original and "nested child" in original:
        message += (
            ". This MCP server is pinned to one workspace; use a PECS MCP instance "
            "configured for the requested source workspace. Nested child scopes are "
            "supported only beneath that instance's pinned root."
        )
    return message


def _exec_consult(facade: PECSServiceFacade, args: Dict[str, Any]) -> Dict[str, Any]:
    query = args.get("query", "")
    profile = args.get("profile", "medium")
    kwargs: Dict[str, Any] = {"query": query, "profile": profile}
    if bool(args.get("strict_no_write", False)):
        kwargs["no_write"] = True
    if "source_workspace_root" in args:
        kwargs["source_workspace_root"] = args["source_workspace_root"]
    return facade.consult(**kwargs)


def _exec_consult_validated(
    facade: PECSServiceFacade, args: Dict[str, Any]
) -> Dict[str, Any]:
    query = args.get("query", "")
    profile = args.get("profile", "medium")
    kwargs: Dict[str, Any] = {
        "query": query,
        "profile": profile,
        "acceptance_threshold": args.get("acceptance_threshold", 0.70),
    }
    if bool(args.get("strict_no_write", False)):
        kwargs["no_write"] = True
    if "source_workspace_root" in args:
        kwargs["source_workspace_root"] = args["source_workspace_root"]
    return facade.consult_validated(**kwargs)


def _exec_projection(
    facade: PECSServiceFacade, args: Dict[str, Any]
) -> Dict[str, Any]:
    selector_keys = (
        "candidate_id", "candidate_offset", "candidate_limit", "episode_id",
        "source_thread_id", "source_turn_id", "source_message_id", "source_sha256",
        "source_workspace_root",
    )
    kwargs: Dict[str, Any] = {
        "projection_id": args.get("projection_id", ""),
    }
    if any(key in args for key in selector_keys):
        for key in selector_keys:
            if key in {"candidate_offset", "candidate_limit"}:
                if key in args:
                    kwargs[key] = args[key]
            elif key == "source_workspace_root":
                if args.get(key):
                    kwargs[key] = args[key]
            else:
                kwargs[key] = args.get(key, "")
    return facade.projection(**kwargs)


def _exec_explain(facade: PECSServiceFacade, args: Dict[str, Any]) -> Dict[str, Any]:
    query = args.get("query", "")
    return facade.explain(query=query)


def _exec_health(facade: PECSServiceFacade, args: Dict[str, Any]) -> Dict[str, Any]:
    return facade.health()


def _exec_history_audit(facade: PECSServiceFacade, args: Dict[str, Any]) -> Dict[str, Any]:
    return facade.history_audit(query=args.get("query", ""),
                                thread_ids=args.get("thread_ids", []),
                                limit=args.get("limit", 25), offset=args.get("offset", 0),
                                full_text=args.get("full_text", False))


def _exec_record_locality_access(
    facade: PECSServiceFacade, args: Dict[str, Any]
) -> Dict[str, Any]:
    return facade.record_locality_access(
        source=args.get("source", ""),
        signal=args.get("signal", ""),
        file=args.get("file", ""),
        line_range=args.get("line_range"),
        source_sha256=args.get("source_sha256"),
        observed_at=args.get("observed_at"),
        source_event_id=args.get("source_event_id"),
    )


# ---------------------------------------------------------------------------
# JSON-RPC dispatcher
# ---------------------------------------------------------------------------


def _build_response(
    request_id: Any, result: Any = None, error: Any = None
) -> Dict[str, Any]:
    response: Dict[str, Any] = {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
    }
    if error is not None:
        response["error"] = error
    else:
        response["result"] = result
    return response


def _build_error(
    code: int, message: str, data: Any = None
) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return err


def _dispatch(
    request: Dict[str, Any], facade: PECSServiceFacade
) -> Dict[str, Any] | None:
    if not isinstance(request, dict):
        return _build_response(
            None,
            error=_build_error(-32600, "Invalid Request: request must be an object"),
        )

    method = request.get("method")
    request_id = request.get("id")
    if request.get("jsonrpc") != JSONRPC_VERSION or (
        "id" in request and (isinstance(request_id, bool) or not isinstance(request_id, (str, int)))
    ):
        return _build_response(None, error=_build_error(-32600, "Invalid JSON-RPC request"))
    params = request.get("params", {})

    # Notifications (no id) are not responded to
    if request_id is None:
        return None

    if not isinstance(method, str) or not method.strip():
        return _build_response(
            request_id,
            error=_build_error(-32600, "Invalid Request: missing or invalid method"),
        )

    if not isinstance(params, dict):
        return _build_response(
            request_id,
            error=_build_error(-32602, "Invalid params: params must be an object"),
        )

    try:
        if method == "initialize":
            result = _handle_initialize(params)
        elif method == "tools/list":
            result = _handle_tools_list(params)
        elif method == "tools/call":
            try:
                result = _handle_tools_call(params, facade)
            except ValueError as exc:
                return _build_response(
                    request_id,
                    error=_build_error(-32602, _public_error_message(exc)),
                )
        elif method == "ping":
            result = {}
        else:
            return _build_response(
                request_id,
                error=_build_error(-32601, f"Method not found: {method}"),
            )

        return _build_response(request_id, result=result)

    except Exception as exc:
        logger.error("Error handling %s: %s", method, exc, exc_info=True)
        return _build_response(
            request_id,
            error=_build_error(-32603, "Internal server error"),
        )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


class MCPSession:
    """Only protocol lifecycle state; PECS owns all engineering decisions."""

    def __init__(self, facade: PECSServiceFacade):
        self.facade = facade
        self.initialized = False
        self.ready = False

    def dispatch(self, request: Any) -> Any:
        if not isinstance(request, dict) or request.get("jsonrpc") != JSONRPC_VERSION:
            return _dispatch(request, self.facade)
        method = request.get("method")
        if "id" not in request:
            if method == "notifications/initialized" and self.initialized:
                self.ready = True
            return None
        if method == "initialize" and self.initialized:
            return _build_response(request["id"], error=_build_error(-32600, "Already initialized"))
        if method not in ("initialize", "ping") and not self.ready:
            return _build_response(request["id"], error=_build_error(-32600, "Initialize the session first"))
        response = _dispatch(request, self.facade)
        if method == "initialize" and response and "result" in response:
            self.initialized = True
        return response


def main() -> None:
    """Serve a single pinned workspace; stdout contains only MCP messages."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace_root", nargs="?", default=None)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    facade = PECSServiceFacade(workspace_root=args.workspace_root)
    session = MCPSession(facade)
    wire = sys.stdout
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                request = json.loads(line, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
            except (json.JSONDecodeError, ValueError):
                response = _build_response(None, error=_build_error(-32700, "Parse error"))
            else:
                with redirect_stdout(sys.stderr):
                    response = session.dispatch(request)
            if response is not None:
                wire.write(json.dumps(response, ensure_ascii=True, allow_nan=False) + "\n")
                wire.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        return


if __name__ == "__main__":
    main()

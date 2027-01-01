from __future__ import annotations

import copy
import hashlib
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from execution_graph.graph.workspace_graph import (
    AuthorityLevel,
    Edge,
    EdgeDirection,
    EdgeType,
    Graph,
    GraphMetadata,
    Node,
    NodeType,
)
from execution_graph.indexes.execution_index import ExecutionIndex
from execution_graph.indexes.graph_index import GraphIndex
from execution_graph.indexes.ownership_index import OwnershipIndex
from execution_graph.indexes.runtime_path_index import RuntimePathIndex
from topology.indexing.locality_index import LocalityIndex


class WorkspaceGraphBuilder:
    """
    Build a single Workspace Graph from the same runtime data that
    currently populates PECS graph/index/registry structures.

    The builder is deterministic and read-only with respect to the
    legacy structures: it does not mutate indexes or registries.
    """

    _EDGE_TYPE_MAP: Dict[str, EdgeType] = {
        "import": EdgeType.IMPORT,
        "method_call": EdgeType.METHOD_CALL,
        "callback_execution": EdgeType.CALLBACK_EXECUTION,
        "ownership": EdgeType.OWNERSHIP,
        "qaction_register": EdgeType.QACTION_REGISTER,
        "qaction_factory_register": EdgeType.QACTION_FACTORY_REGISTER,
        "shortcut_register": EdgeType.SHORTCUT_REGISTER,
        "signal_slot": EdgeType.SIGNAL_SLOT,
        "qaction_ownership": EdgeType.QACTION_OWNERSHIP,
        "shortcut_ownership": EdgeType.SHORTCUT_OWNERSHIP,
        "dialog_launch": EdgeType.DIALOG_LAUNCH,
        "subprocess_launch": EdgeType.SUBPROCESS_LAUNCH,
        "overlay_propagation": EdgeType.OVERLAY_PROPAGATION,
        "viewer_propagation": EdgeType.VIEWER_PROPAGATION,
        "state_propagation": EdgeType.STATE_PROPAGATION,
        "execution_chain": EdgeType.EXECUTION_CHAIN,
        "dispatch_chain": EdgeType.DISPATCH_CHAIN,
    }

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root
        self._graph = Graph(workspace_root=str(workspace_root))
        self.last_build_stats: Dict[str, int] = {
            "reused_nodes": 0,
            "rebuilt_nodes": 0,
            "removed_nodes": 0,
        }
        self._source_hashes: Dict[str, str] = {}

    def build(
        self,
        reachable_files: Set[Path],
        runtime_locality_payload: Dict[str, Dict[str, Any]],
        runtime_topology_edges: List[Dict[str, str]],
        entrypoints: Optional[List[Path]] = None,
        graph_index: Optional[GraphIndex] = None,
        execution_index: Optional[ExecutionIndex] = None,
        ownership_index: Optional[OwnershipIndex] = None,
        locality_index: Optional[LocalityIndex] = None,
        runtime_path_index: Optional[RuntimePathIndex] = None,
    ) -> Graph:
        """
        Build the Workspace Graph from existing daemon/index data.

        All index arguments are optional and used only for validation
        comparisons; the graph is built primarily from
        `runtime_locality_payload` and `runtime_topology_edges`.
        """
        previous_graph = self._graph
        graph = Graph(workspace_root=str(self.workspace_root))
        graph.metadata = self._build_metadata(
            entrypoints=entrypoints,
            edge_count=len(runtime_topology_edges),
        )
        reused_nodes = 0
        rebuilt_nodes = 0
        current_source_hashes: Dict[str, str] = {}
        source_hash_snapshot: Dict[str, Optional[str]] = {}

        def source_hash_for_build(source_file: str) -> Optional[str]:
            """Hash each exact source path once in this graph snapshot only."""
            if source_file not in source_hash_snapshot:
                source_hash_snapshot[source_file] = self._source_hash(source_file)
            return source_hash_snapshot[source_file]

        for pecs_id, meta in sorted(runtime_locality_payload.items()):
            previous = previous_graph.nodes.get(pecs_id)
            source_file = str(meta.get("file", "") or "")
            source_hash = source_hash_for_build(source_file)
            if source_hash is not None:
                current_source_hashes[source_file] = source_hash
            node_metadata = dict(meta)
            if source_hash is not None:
                node_metadata["graph_source_sha256"] = source_hash
            can_reuse = (
                previous is not None
                and source_hash is not None
                and self._source_hashes.get(source_file) == source_hash
                and previous.metadata == node_metadata
                and previous.source_file == source_file
            )
            if can_reuse:
                node = copy.copy(previous)
                node.incoming_edges = set(previous.incoming_edges)
                node.outgoing_edges = set(previous.outgoing_edges)
                reused_nodes += 1
            else:
                node = self._node_from_payload(pecs_id, node_metadata)
                rebuilt_nodes += 1
            graph.register_node(node)

        if entrypoints:
            for entrypoint in sorted(entrypoints):
                entry_id = self._pecs_id_from_path(entrypoint)
                graph.register_entrypoint(entry_id)
                if entry_id not in graph.nodes:
                    previous = previous_graph.nodes.get(entry_id)
                    source_file = str(entrypoint.relative_to(self.workspace_root))
                    source_hash = source_hash_for_build(source_file)
                    if source_hash is not None:
                        current_source_hashes[source_file] = source_hash
                    if (
                        previous is not None
                        and source_hash is not None
                        and self._source_hashes.get(source_file) == source_hash
                        and previous.source_file == source_file
                    ):
                        node = copy.copy(previous)
                        node.incoming_edges = set(previous.incoming_edges)
                        node.outgoing_edges = set(previous.outgoing_edges)
                        reused_nodes += 1
                    else:
                        node = self._node_from_path(entrypoint)
                        if source_hash is not None:
                            node.metadata["graph_source_sha256"] = source_hash
                        rebuilt_nodes += 1
                    graph.register_node(node)

        seen_edge_keys: Set[tuple] = set()
        for edge_data in runtime_topology_edges:
            edge = self._edge_from_dict(edge_data)
            if edge is None:
                continue
            key = (
                edge.source_node_id,
                edge.target_node_id,
                edge.edge_type.value,
            )
            if key in seen_edge_keys:
                continue
            seen_edge_keys.add(key)
            graph.register_edge(edge)

        for node_id, node in graph.nodes.items():
            if node.execution_zone:
                graph.register_zone(node.execution_zone, node_id)

        graph.update_graph_hash()
        self.last_build_stats = {
            "reused_nodes": reused_nodes,
            "rebuilt_nodes": rebuilt_nodes,
            "removed_nodes": len(set(previous_graph.nodes) - set(graph.nodes)),
        }
        self._graph = graph
        self._source_hashes = current_source_hashes
        return graph

    def _source_hash(self, source_file: str) -> Optional[str]:
        if not source_file:
            return None
        path = (self.workspace_root / source_file).resolve()
        try:
            path.relative_to(self.workspace_root.resolve())
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, ValueError):
            return None

    def _build_metadata(
        self,
        entrypoints: Optional[List[Path]],
        edge_count: int,
    ) -> GraphMetadata:
        workspace_hash = _workspace_hash(self.workspace_root)
        build_id = _deterministic_build_id(
            self.workspace_root,
            entrypoints or [],
            edge_count,
        )
        return GraphMetadata(
            graph_version="1.0.0",
            workspace_hash=workspace_hash,
            build_id=build_id,
            created_at=_utc_now(),
            last_updated=_utc_now(),
            graph_hash="",
        )

    def _node_from_payload(
        self,
        pecs_id: str,
        meta: Dict[str, Any],
    ) -> Node:
        node_type, canonical_name = _parse_pecs_id(pecs_id)
        source_file = str(meta.get("file", "") or "")
        class_name = meta.get("class")
        method_name = meta.get("method")
        symbol_kind = meta.get("symbol_kind")

        # Aggregate module-locality payloads can carry the class/method names
        # of a representative symbol. Do not let that descriptive metadata
        # override a module ID when the source-file identity exactly matches
        # the PECS ID (for example, hit_test.py and its first method hit_test).
        normalized_source = source_file.replace("\\", "/")
        if normalized_source.endswith(".py"):
            normalized_source = normalized_source[:-3]
        module_object_id = normalized_source.replace("/", ".")
        is_module_anchor = bool(module_object_id) and pecs_id == f"PECS_ID:{module_object_id}"

        if is_module_anchor:
            node_type = NodeType.MODULE
            canonical_name = module_object_id.rsplit(".", 1)[-1]
        elif symbol_kind == "function":
            node_type = NodeType.FUNCTION
            canonical_name = pecs_id.rsplit(".", 1)[-1]
        elif class_name and pecs_id.endswith(f".{class_name}"):
            node_type = NodeType.CLASS
            canonical_name = class_name
        elif method_name and pecs_id.endswith(f".{method_name}"):
            node_type = NodeType.METHOD
            canonical_name = method_name
        runtime_zone = meta.get("runtime_zone")

        module_path: Optional[str] = None
        if source_file:
            module_path = source_file.replace("/", ".").replace("\\", ".")
            if module_path.endswith(".py"):
                module_path = module_path[:-3]

        return Node(
            node_id=pecs_id,
            node_type=node_type,
            canonical_name=canonical_name,
            module_path=module_path,
            class_name=class_name,
            method_name=method_name,
            execution_zone=runtime_zone,
            authority_level=AuthorityLevel.WORKSPACE_STATE,
            confidence=1.0,
            source_file=source_file,
            language="python",
            metadata=dict(meta),
        )

    def _node_from_path(self, path: Path) -> Node:
        pecs_id = self._pecs_id_from_path(path)
        rel = path.relative_to(self.workspace_root)
        return Node(
            node_id=pecs_id,
            node_type=NodeType.MODULE,
            canonical_name=path.stem,
            source_file=str(rel),
            module_path=str(rel.with_suffix("")).replace("/", "."),
            language="python",
            confidence=1.0,
        )

    def _pecs_id_from_path(self, path: Path) -> str:
        rel = path.relative_to(self.workspace_root)
        object_id = ".".join(rel.with_suffix("").parts)
        return f"PECS_ID:{object_id}"

    def _edge_from_dict(self, edge_data: Dict[str, Any]) -> Optional[Edge]:
        source = edge_data.get("from", "")
        target = edge_data.get("to", "")
        edge_type_str = edge_data.get("type", "")
        edge_type = self._EDGE_TYPE_MAP.get(edge_type_str)
        if edge_type is None:
            return None
        edge_id = f"{source}--{edge_type.value}--{target}"
        return Edge(
            edge_id=edge_id,
            source_node_id=source,
            target_node_id=target,
            edge_type=edge_type,
            direction=EdgeDirection.DIRECTED,
            confidence=1.0,
            metadata={
                key: value for key, value in edge_data.items()
                if key not in {"from", "to", "type"}
            },
        )


def _parse_pecs_id(pecs_id: str) -> tuple:
    """
    Infer NodeType and canonical name from a PECS_ID anchor.

    Examples:
        PECS_ID:module.path.file          -> MODULE, file
        PECS_ID:module.path.file.Class    -> CLASS, Class
        PECS_ID:action.save               -> QACTION, save
        PECS_ID:shortcut.quit             -> UNKNOWN, quit
        PECS_ID:callback.on_click         -> CALLBACK, on_click
        PECS_ID:dialog.open_settings      -> DIALOG, open_settings
        PECS_ID:subprocess.launch         -> SUBPROCESS, launch
    """
    if not pecs_id.startswith("PECS_ID:"):
        return NodeType.UNKNOWN, pecs_id

    body = pecs_id[len("PECS_ID:") :]
    parts = body.split(".")

    if len(parts) >= 2 and parts[-1] and parts[-1][0].isupper():
        return NodeType.CLASS, parts[-1]

    layer = parts[0] if parts else ""
    canonical_name = parts[-1] if parts else ""

    mapping = {
        "action": NodeType.QACTION,
        "signal": NodeType.SIGNAL,
        "slot": NodeType.SLOT,
        "callback": NodeType.CALLBACK,
        "dialog": NodeType.DIALOG,
        "subprocess": NodeType.SUBPROCESS,
        "overlay": NodeType.OVERLAY,
        "viewer": NodeType.VIEWER,
    }

    node_type = mapping.get(layer, NodeType.MODULE)
    return node_type, canonical_name


def _workspace_hash(workspace_root: Path) -> str:
    path_bytes = str(workspace_root.resolve()).encode("utf-8")
    return hashlib.sha256(path_bytes).hexdigest()[:16]


def _deterministic_build_id(
    workspace_root: Path,
    entrypoints: List[Path],
    edge_count: int,
) -> str:
    parts = [
        str(workspace_root.resolve()),
        str(edge_count),
    ]
    for entry in sorted(entrypoints):
        parts.append(str(entry))
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"wg-{digest}"


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

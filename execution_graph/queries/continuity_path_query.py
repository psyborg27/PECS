from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..graph.workspace_graph import EdgeDirection, Graph
from ..indexes.execution_index import ExecutionIndex


@dataclass
class ContinuityPathQuery:
    """
    Execution-local continuity query interface.

    Used to reconstruct minimal continuity context for
    targeted engineering operations.
    """

    execution_index: ExecutionIndex

    def resolve_execution_locality(
        self,
        path_id: str,
    ):
        return self.execution_index.get_execution_locality(
            path_id
        )

    @staticmethod
    def resolve_candidate_path(
        graph: Graph,
        candidate_node_id: str,
        producer_node_id: str,
        *,
        workspace_root: Optional[Path] = None,
        max_intermediate_nodes: int = 6,
        max_explored_nodes: int = 128,
        max_examined_edges: int = 512,
    ) -> Dict[str, Any]:
        """Return one deterministic directed path over this workspace graph.

        The legacy execution index stores node lists without edge citations.
        Candidate wiring therefore uses the existing Workspace Graph's actual
        edges. It never fabricates reverse edges, widens the workspace scope,
        or claims that a static path executed.
        """
        limits = {
            "max_intermediate_nodes": max_intermediate_nodes,
            "max_explored_nodes": max_explored_nodes,
            "max_examined_edges": max_examined_edges,
        }

        def unavailable(reason: str, **extra: Any) -> Dict[str, Any]:
            return {
                "state": "unavailable",
                "unavailable_reason": reason,
                "candidate_node_id": candidate_node_id,
                "producer_node_id": producer_node_id,
                "node_ids": [],
                "edges": [],
                "search": {
                    "explored_node_count": 0,
                    "examined_edge_count": 0,
                    "truncated": False,
                    "limits": limits,
                    **extra,
                },
            }

        if max_intermediate_nodes < 0 or max_explored_nodes < 1 or max_examined_edges < 1:
            return unavailable("invalid_search_bounds")

        graph_root = str(graph.workspace_root or "")
        if workspace_root is not None:
            if not graph_root:
                return unavailable("workspace_graph_scope_unavailable")
            try:
                if Path(graph_root).resolve() != Path(workspace_root).resolve():
                    return unavailable("workspace_graph_scope_mismatch")
            except (OSError, RuntimeError, ValueError):
                return unavailable("workspace_graph_scope_unavailable")

        if candidate_node_id not in graph.nodes:
            return unavailable("candidate_node_not_in_workspace_graph")
        if producer_node_id not in graph.nodes:
            return unavailable("producer_anchor_not_in_workspace_graph")
        if candidate_node_id == producer_node_id:
            return {
                "state": "same_node",
                "candidate_node_id": candidate_node_id,
                "producer_node_id": producer_node_id,
                "node_ids": [candidate_node_id],
                "edges": [],
                "search": {
                    "explored_node_count": 0,
                    "examined_edge_count": 0,
                    "truncated": False,
                    "limits": limits,
                },
            }

        max_path_edges = max_intermediate_nodes + 1

        def search_direction(
            start_node_id: str,
            target_node_id: str,
            route_direction: str,
            node_budget: int,
            edge_budget: int,
        ) -> Dict[str, Any]:
            queue = deque([(start_node_id, (start_node_id,), tuple())])
            visited_depth = {start_node_id: 0}
            explored_nodes = 0
            examined_edges = 0
            bound_reached = False

            while queue:
                if explored_nodes >= node_budget:
                    bound_reached = True
                    break
                current, path_nodes, path_edges = queue.popleft()
                explored_nodes += 1
                depth = len(path_edges)
                node = graph.nodes.get(current)
                if node is None:
                    continue
                incident_ids = sorted(node.outgoing_edges | node.incoming_edges)
                neighbors: List[Tuple[str, str, Any]] = []
                for edge_id in incident_ids:
                    if examined_edges >= edge_budget:
                        bound_reached = True
                        break
                    edge = graph.edges.get(edge_id)
                    if edge is None:
                        continue
                    examined_edges += 1
                    direction = edge.direction.value if hasattr(edge.direction, "value") else str(edge.direction)
                    if edge.source_node_id == current and direction in {
                        EdgeDirection.DIRECTED.value, EdgeDirection.BIDIRECTIONAL.value
                    }:
                        neighbors.append((edge.edge_id, edge.target_node_id, edge))
                    elif (
                        edge.target_node_id == current
                        and direction == EdgeDirection.BIDIRECTIONAL.value
                    ):
                        neighbors.append((edge.edge_id, edge.source_node_id, edge))
                neighbors.sort(key=lambda item: (item[0], item[1], item[2].edge_type.value))
                if bound_reached:
                    break
                if depth >= max_path_edges:
                    if neighbors:
                        bound_reached = True
                    continue

                for _edge_id, next_node_id, edge in neighbors:
                    if next_node_id in path_nodes:
                        continue
                    next_depth = depth + 1
                    if next_node_id == target_node_id:
                        return {
                            "state": "available",
                            "candidate_node_id": candidate_node_id,
                            "producer_node_id": producer_node_id,
                            "route_direction": route_direction,
                            "path_source_node_id": start_node_id,
                            "path_target_node_id": target_node_id,
                            "node_ids": [*path_nodes, next_node_id],
                            "edges": [*path_edges, edge.to_dict()],
                            "search": {
                                "explored_node_count": explored_nodes,
                                "examined_edge_count": examined_edges,
                                "truncated": False,
                                "limits": limits,
                            },
                        }
                    prior_depth = visited_depth.get(next_node_id)
                    if prior_depth is not None and prior_depth <= next_depth:
                        continue
                    if next_depth > max_path_edges:
                        bound_reached = True
                        continue
                    visited_depth[next_node_id] = next_depth
                    queue.append((
                        next_node_id,
                        (*path_nodes, next_node_id),
                        (*path_edges, edge.to_dict()),
                    ))

            return {
                "state": "unavailable",
                "unavailable_reason": (
                    "search_bound_reached" if bound_reached else "no_directed_route"
                ),
                "candidate_node_id": candidate_node_id,
                "producer_node_id": producer_node_id,
                "route_direction": route_direction,
                "path_source_node_id": start_node_id,
                "path_target_node_id": target_node_id,
                "node_ids": [],
                "edges": [],
                "search": {
                    "explored_node_count": explored_nodes,
                    "examined_edge_count": examined_edges,
                    "truncated": bound_reached,
                    "limits": limits,
                },
            }

        forward = search_direction(
            candidate_node_id,
            producer_node_id,
            "candidate_to_producer",
            max_explored_nodes,
            max_examined_edges,
        )
        if forward["state"] == "available":
            return forward

        forward_search = forward["search"]
        remaining_nodes = max_explored_nodes - int(
            forward_search.get("explored_node_count") or 0
        )
        remaining_edges = max_examined_edges - int(
            forward_search.get("examined_edge_count") or 0
        )
        if remaining_nodes > 0 and remaining_edges > 0:
            reverse = search_direction(
                producer_node_id,
                candidate_node_id,
                "producer_to_candidate",
                remaining_nodes,
                remaining_edges,
            )
            reverse_search = reverse["search"]
            total_explored = int(forward_search.get("explored_node_count") or 0) + int(
                reverse_search.get("explored_node_count") or 0
            )
            total_examined = int(forward_search.get("examined_edge_count") or 0) + int(
                reverse_search.get("examined_edge_count") or 0
            )
            directional_searches = [
                {
                    "route_direction": forward["route_direction"],
                    "explored_node_count": forward_search.get("explored_node_count", 0),
                    "examined_edge_count": forward_search.get("examined_edge_count", 0),
                    "truncated": forward_search.get("truncated", False),
                    "result": forward.get("unavailable_reason", "available"),
                },
                {
                    "route_direction": reverse["route_direction"],
                    "explored_node_count": reverse_search.get("explored_node_count", 0),
                    "examined_edge_count": reverse_search.get("examined_edge_count", 0),
                    "truncated": reverse_search.get("truncated", False),
                    "result": reverse.get("unavailable_reason", "available"),
                },
            ]
            if reverse["state"] == "available":
                reverse["search"] = {
                    "explored_node_count": total_explored,
                    "examined_edge_count": total_examined,
                    "truncated": False,
                    "limits": limits,
                    "directional_searches": directional_searches,
                }
                return reverse
            bound_reached = bool(
                forward_search.get("truncated") or reverse_search.get("truncated")
            )
            reason = (
                "search_bound_reached" if bound_reached else "no_directed_route"
            )
        else:
            reverse = None
            directional_searches = [{
                "route_direction": forward["route_direction"],
                "explored_node_count": forward_search.get("explored_node_count", 0),
                "examined_edge_count": forward_search.get("examined_edge_count", 0),
                "truncated": forward_search.get("truncated", False),
                "result": forward.get("unavailable_reason", "available"),
            }]
            total_explored = int(forward_search.get("explored_node_count") or 0)
            total_examined = int(forward_search.get("examined_edge_count") or 0)
            bound_reached = True
            reason = "search_bound_reached"

        result = unavailable(
            reason,
            explored_node_count=total_explored,
            examined_edge_count=total_examined,
            truncated=bound_reached,
            directional_searches=directional_searches,
        )
        result["route_direction"] = None
        result["path_source_node_id"] = None
        result["path_target_node_id"] = None
        return result

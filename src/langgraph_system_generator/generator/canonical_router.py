"""Identify executable router routes from canonical graph metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CanonicalRouter:
    source: str
    branches: dict[str, str]
    mechanism: str
    fallback: str | None


def canonical_router(schema: dict[str, Any]) -> CanonicalRouter | None:
    """Resolve a router decision source, its labels, and an explicit safe route.

    Terminal-node metadata describes graph position, not the node's job. A
    fallback is recognized only from an explicit label, node role/name, or END.
    """
    if schema.get("architecture_type") != "router":
        return None
    nodes = [node for node in schema.get("nodes", []) if isinstance(node, dict)]
    roles = {
        str(node.get("name")): str(node.get("role") or "").lower() for node in nodes
    }
    conditional = [
        edge for edge in schema.get("conditional_edges", []) if isinstance(edge, dict)
    ]
    commands = [
        route for route in schema.get("command_routes", []) if isinstance(route, dict)
    ]
    sources = {
        str(edge.get("from") or edge.get("source") or "") for edge in conditional
    }
    sources.update(
        str(route.get("source") or route.get("from") or "") for route in commands
    )
    router_roles = [
        name for name, role in roles.items() if role == "router" and name in sources
    ]
    eligible_sources = {
        source
        for source in sources
        if source in roles and roles[source] in {"", "router"}
    }
    entry = str(schema.get("entry_point") or "")
    if len(router_roles) > 1:
        raise ValueError("Router architecture declares multiple decision sources.")
    if len(router_roles) == 1:
        source = router_roles[0]
    elif entry in eligible_sources:
        source = entry
    elif len(eligible_sources) == 1:
        source = next(iter(eligible_sources))
    elif len(eligible_sources) > 1:
        raise ValueError(
            "Router architecture has ambiguous role-free decision sources."
        )
    else:
        return None

    edges = [
        edge
        for edge in conditional
        if (edge.get("from") or edge.get("source")) == source
    ]
    routes = [
        route
        for route in commands
        if (route.get("source") or route.get("from")) == source
    ]
    if len(edges) > 1 or len(routes) > 1:
        raise ValueError(f"Router {source!r} has multiple routing declarations.")
    edge = edges[0] if edges else None
    route = routes[0] if routes else None
    mechanism = str(
        (edge or {}).get("routing_mechanism")
        or ("command" if route and not edge else "conditional_edge")
    )
    if edge and route and mechanism != "command":
        raise ValueError(
            f"Router {source!r} declares both conditional and Command routing."
        )
    if mechanism not in {"conditional_edge", "command"}:
        raise ValueError(f"Unsupported router mechanism {mechanism!r}.")

    branches = dict((edge or {}).get("branches") or {})
    destinations = (route or {}).get("destinations") or []
    if isinstance(destinations, str):
        destinations = [destinations]
    if not branches and route:
        branches = {str(target): str(target) for target in destinations}
    branches = {str(label): str(target) for label, target in branches.items()}
    if not branches:
        raise ValueError(f"Router {source!r} has no declared routes.")

    def normalize_target(target: Any) -> str:
        return "END" if str(target) in {"END", "__end__"} else str(target)

    if route and {normalize_target(value) for value in branches.values()} != {
        normalize_target(value) for value in destinations
    }:
        raise ValueError(f"Router {source!r} has inconsistent Command destinations.")
    update_fields = (route or {}).get("update_fields") or []
    if isinstance(update_fields, str):
        update_fields = [update_fields]
    supported_updates = {
        "route",
        "next_agent",
        "route_reasoning",
        "route_history",
        "results",
        "final_output",
    }
    unsupported_updates = set(update_fields) - supported_updates
    if unsupported_updates:
        raise ValueError(
            f"Router {source!r} cannot implement Command update fields: "
            f"{sorted(unsupported_updates)}."
        )

    explicit_labels = {
        "fallback",
        "default",
        "general",
        "other",
        "unknown",
        "out_of_scope",
    }
    fallback = next(
        (
            label
            for label, target in branches.items()
            if label.lower() in explicit_labels
            or roles.get(target) in {"fallback", "fallback_handler"}
            or "fallback" in target.lower()
        ),
        None,
    )
    if fallback is None:
        fallback = next(
            (
                label
                for label, target in branches.items()
                if target in {"END", "__end__"}
            ),
            None,
        )
    return CanonicalRouter(source, branches, mechanism, fallback)

"""The physical topology as a graph (#760).

`build` turns the same nodes and edges that `/topology`, the snapshot, and
the MCP `links` tool use into a networkx graph, so the MCP `graph` tool and
other graph queries read one model.
"""
from __future__ import annotations

import sqlite3

import networkx as nx


def build(conn: sqlite3.Connection, settings, *, peaks: bool = False) -> nx.MultiGraph:
    """The topology map's nodes and edges as an undirected multi-graph.
    Nodes carry their role as `type`, plus label, status, parent and
    management address when the map has them. Edges carry both ends' device
    and interface names and the evidence/reporter."""
    from .web import build_topology_graph

    topo = build_topology_graph(conn, settings, peaks=peaks)
    graph = nx.MultiGraph()
    for n in topo["nodes"]:
        graph.add_node(
            n["name"],
            type=n.get("role") or "unknown",
            label=n.get("label"),
            status=n.get("status"),
            parent=n.get("parent"),
            mgmt_ip=n.get("mgmt_ip"),
        )
    for e in topo["links"]:
        graph.add_edge(
            e["source"], e["target"],
            a_device=e["source"], b_device=e["target"],
            a_interface=e.get("a_interface", ""),
            b_interface=e.get("b_interface", ""),
            evidence=e.get("evidence", ""),
        )
    return graph

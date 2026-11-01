"""
SEG Graph — the canonical data structure for a single signoff run.

Every entity from Section 2 of the GLI-FLOW spec is represented as
a node or edge in this graph. Cross-run diffing operates on these.

Node types:
  - DesignObjectNode: net, cell, pin, macro instance, clock tree node
  - ConstraintNode: SDC-derived (clock def, uncertainty, false path, etc.)
  - TimingPathNode: a complete timing path with arrival/required/slack

Edge types:
  - TRAVERSES: timing path → design objects it passes through (ordered)
  - CONSTRAINS: constraint → design objects it applies to
  - DRIVES: cell/pin → net (driver relationship)
  - LOADS: net → cell/pin (sink relationship)
  - CLOCKS: clock tree node → sequential elements
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class NodeType(Enum):
    """Types of nodes in the SEG."""
    CELL = "cell"
    PIN = "pin"
    NET = "net"
    MACRO = "macro"
    CLOCK_TREE_NODE = "clock_tree_node"
    TIMING_PATH = "timing_path"
    CONSTRAINT = "constraint"


class EdgeType(Enum):
    """Types of edges in the SEG."""
    TRAVERSES = "traverses"       # Path → design object (ordered)
    CONSTRAINS = "constrains"     # Constraint → design object
    DRIVES = "drives"             # Cell/pin → net
    LOADS = "loads"               # Net → cell/pin
    CLOCKS = "clocks"             # Clock → sequential


class ConstraintType(Enum):
    """SDC constraint types."""
    CLOCK_DEF = "clock_def"
    CLOCK_UNCERTAINTY = "clock_uncertainty"
    FALSE_PATH = "false_path"
    MULTICYCLE_PATH = "multicycle_path"
    INPUT_DELAY = "input_delay"
    OUTPUT_DELAY = "output_delay"
    MAX_DELAY = "max_delay"
    MIN_DELAY = "min_delay"
    SET_CASE_ANALYSIS = "case_analysis"


@dataclass(frozen=True)
class CanonicalID:
    """
    Stable hierarchy identifier for a design object.

    Ensures the same physical object can be matched across runs
    even if report formatting differs between tool versions.
    Format: "/<hierarchy>/<instance>/<pin>"
    """
    hierarchy: str    # e.g., "top/cpu/alu"
    instance: str     # e.g., "U1234" or "SLICE_X54Y24"
    pin: str = ""     # e.g., "Q" or "I0" (empty for cells/nets)

    @property
    def key(self) -> str:
        parts = [self.hierarchy, self.instance]
        if self.pin:
            parts.append(self.pin)
        return "/".join(parts)

    def __str__(self) -> str:
        return self.key


@dataclass
class SEGNode:
    """A single node in the Semantic Execution Graph."""
    id: CanonicalID
    node_type: NodeType
    properties: dict[str, Any] = field(default_factory=dict)
    # Properties vary by type:
    #   CELL: {cell_type, lib_cell, x, y, width, height}
    #   PIN:  {direction, is_clock}
    #   NET:  {fanout, is_clock}
    #   TIMING_PATH: {startpoint, endpoint, arrival_ns, required_ns, slack_ns,
    #                 path_type, logic_levels, data_delay_ns, logic_delay_ns,
    #                 route_delay_ns, logic_pct, route_pct}
    #   CONSTRAINT: {constraint_type, value, source_sdc_line}

    @property
    def key(self) -> str:
        return self.id.key


@dataclass
class SEGEdge:
    """A directed edge in the SEG."""
    source_id: str          # CanonicalID.key of source node
    target_id: str          # CanonicalID.key of target node
    edge_type: EdgeType
    properties: dict[str, Any] = field(default_factory=dict)
    # Properties:
    #   TRAVERSES: {order: int, incr_delay_ns, cumulative_delay_ns, edge_type: "r"/"f"}
    #   DRIVES/LOADS: {net_delay_ns}
    #   CONSTRAINS: {constraint_value}

    @property
    def key(self) -> str:
        return f"{self.source_id}--{self.edge_type.value}-->{self.target_id}"


@dataclass
class SEGRun:
    """
    A complete SEG for a single signoff run.

    Immutable after construction. Versioned. Checksummed.
    """
    run_id: str
    design_name: str
    tool: str                   # "opensta", "primetime", "tempus", "vivado"
    tool_version: str
    timestamp: str              # ISO timestamp of the signoff run
    baseline_run_id: str | None = None  # Run this is compared against

    # The graph
    nodes: dict[str, SEGNode] = field(default_factory=dict)  # key → node
    edges: list[SEGEdge] = field(default_factory=list)

    # Metadata
    clock_period_ns: float = 0.0
    total_paths: int = 0
    violating_paths: int = 0
    wns_ns: float = 0.0
    tns_ns: float = 0.0

    # Integrity
    _checksum: str = ""
    _validated: bool = False

    def add_node(self, node: SEGNode) -> None:
        """Add a node. Raises if duplicate key."""
        if node.key in self.nodes:
            raise ValueError(f"Duplicate node: {node.key}")
        self.nodes[node.key] = node

    def add_edge(self, edge: SEGEdge) -> None:
        """Add an edge. Source and target must exist."""
        if edge.source_id not in self.nodes:
            raise ValueError(f"Edge source not in graph: {edge.source_id}")
        if edge.target_id not in self.nodes:
            raise ValueError(f"Edge target not in graph: {edge.target_id}")
        self.edges.append(edge)

    def get_node(self, key: str) -> SEGNode | None:
        return self.nodes.get(key)

    def get_nodes_by_type(self, node_type: NodeType) -> list[SEGNode]:
        return [n for n in self.nodes.values() if n.node_type == node_type]

    def get_timing_paths(self) -> list[SEGNode]:
        return self.get_nodes_by_type(NodeType.TIMING_PATH)

    def get_violating_paths(self) -> list[SEGNode]:
        return [
            n for n in self.get_timing_paths()
            if n.properties.get("slack_ns", 0) < 0
        ]

    def get_edges_from(self, node_key: str, edge_type: EdgeType | None = None) -> list[SEGEdge]:
        """Get all outgoing edges from a node, optionally filtered by type."""
        edges = [e for e in self.edges if e.source_id == node_key]
        if edge_type:
            edges = [e for e in edges if e.edge_type == edge_type]
        return edges

    def get_edges_to(self, node_key: str, edge_type: EdgeType | None = None) -> list[SEGEdge]:
        """Get all incoming edges to a node, optionally filtered by type."""
        edges = [e for e in self.edges if e.target_id == node_key]
        if edge_type:
            edges = [e for e in edges if e.edge_type == edge_type]
        return edges

    def get_path_design_objects(self, path_key: str) -> list[SEGNode]:
        """Get ordered list of design objects on a timing path."""
        traversal_edges = self.get_edges_from(path_key, EdgeType.TRAVERSES)
        traversal_edges.sort(key=lambda e: e.properties.get("order", 0))
        return [self.nodes[e.target_id] for e in traversal_edges if e.target_id in self.nodes]

    def validate(self) -> list[str]:
        """
        Self-consistency validation gate (Section 3, step 4).

        Returns list of errors. Empty = valid.
        Malformed input fails loudly, never produces partial graph.
        """
        errors = []

        # Check timing path consistency
        for path_node in self.get_timing_paths():
            p = path_node.properties
            # The data-arrival value printed by OpenSTA is not necessarily the
            # effective arrival used by its slack equation (clock latency,
            # uncertainty, and report rounding can separate the two). Prefer
            # the explicitly reconstructed effective arrival when available.
            arrival = p.get("effective_arrival_ns")
            if arrival is None:
                arrival = p.get("arrival_ns")
            required = p.get("required_ns")
            slack = p.get("slack_ns")

            if arrival is not None and required is not None and slack is not None:
                computed_slack = required - arrival
                if abs(computed_slack - slack) > 0.002:  # 2ps tolerance
                    errors.append(
                        f"Path {path_node.key}: slack inconsistency: "
                        f"required({required}) - arrival({arrival}) = {computed_slack}, "
                        f"but reported slack = {slack}"
                    )

            # Check delay breakdown consistency
            logic_delay = p.get("logic_delay_ns", 0)
            route_delay = p.get("route_delay_ns", 0)
            data_delay = p.get("data_delay_ns", 0)
            if logic_delay and route_delay and data_delay:
                computed_total = logic_delay + route_delay
                if abs(computed_total - data_delay) > 0.01:
                    errors.append(
                        f"Path {path_node.key}: delay breakdown inconsistency: "
                        f"logic({logic_delay}) + route({route_delay}) = {computed_total}, "
                        f"but data_delay = {data_delay}"
                    )

        # Check edge references
        for edge in self.edges:
            if edge.source_id not in self.nodes:
                errors.append(f"Dangling edge source: {edge.source_id}")
            if edge.target_id not in self.nodes:
                errors.append(f"Dangling edge target: {edge.target_id}")

        # Check traversal order continuity
        for path_node in self.get_timing_paths():
            trav_edges = self.get_edges_from(path_node.key, EdgeType.TRAVERSES)
            orders = sorted(e.properties.get("order", 0) for e in trav_edges)
            for i in range(1, len(orders)):
                if orders[i] != orders[i-1] + 1:
                    errors.append(
                        f"Path {path_node.key}: traversal order gap at {orders[i-1]}→{orders[i]}"
                    )

        self._validated = len(errors) == 0
        return errors

    def compute_checksum(self) -> str:
        """
        Determinism guarantee: identical inputs → identical checksum.

        Serializes the graph in a canonical order and hashes it.
        """
        canonical = {
            "run_id": self.run_id,
            "design": self.design_name,
            "tool": self.tool,
            "nodes": {k: {"type": v.node_type.value, "props": v.properties}
                      for k, v in sorted(self.nodes.items())},
            "edges": [{"s": e.source_id, "t": e.target_id, "type": e.edge_type.value,
                       "props": e.properties}
                      for e in sorted(self.edges, key=lambda e: e.key)],
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        self._checksum = hashlib.sha256(raw.encode()).hexdigest()
        return self._checksum

    @property
    def is_valid(self) -> bool:
        return self._validated

    @property
    def checksum(self) -> str:
        if not self._checksum:
            self.compute_checksum()
        return self._checksum

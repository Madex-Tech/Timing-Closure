"""
SEG Diff Engine — computes structural delta between two SEG runs.

Per Section 4, Step 1: "Compute the structural delta between the
baseline and current graph: every Diff Event, typed and localized
to specific design objects and constraints."

Diff events are the input to CCR's causal scoring.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.seg.graph import EdgeType, NodeType, SEGNode, SEGRun


class DiffEventType(Enum):
    """Types of changes detected between runs."""
    NODE_ADDED = "node_added"
    NODE_REMOVED = "node_removed"
    NODE_MODIFIED = "node_modified"
    CONSTRAINT_ADDED = "constraint_added"
    CONSTRAINT_REMOVED = "constraint_removed"
    CONSTRAINT_MODIFIED = "constraint_modified"
    TIMING_DEGRADED = "timing_degraded"
    TIMING_IMPROVED = "timing_improved"
    PLACEMENT_CHANGED = "placement_changed"
    FANOUT_CHANGED = "fanout_changed"
    CELL_TYPE_CHANGED = "cell_type_changed"


@dataclass
class DiffEvent:
    """
    A single detected change between baseline and current run.

    This is the atomic unit that CCR scores for causality.
    """
    event_type: DiffEventType
    node_key: str                       # Which design object changed
    node_type: NodeType                 # What kind of object
    description: str                    # Human-readable description
    properties_before: dict[str, Any] = field(default_factory=dict)
    properties_after: dict[str, Any] = field(default_factory=dict)
    magnitude: float = 0.0             # Quantified size of the change

    # Which timing paths this diff event touches (populated by CCR)
    affected_path_keys: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        """
        Normalized signature for Failure Atlas pattern matching.
        Strips run-specific noise, keeps structural shape.
        """
        return f"{self.event_type.value}::{self.node_type.value}::{self._structural_key()}"

    def _structural_key(self) -> str:
        """Extract the structural essence of this change."""
        if self.event_type in (DiffEventType.CONSTRAINT_ADDED,
                               DiffEventType.CONSTRAINT_REMOVED,
                               DiffEventType.CONSTRAINT_MODIFIED):
            ctype = (self.properties_after.get("constraint_type") or
                     self.properties_before.get("constraint_type", "unknown"))
            return f"constraint:{ctype}"

        if self.event_type == DiffEventType.PLACEMENT_CHANGED:
            return "placement_change"

        if self.event_type == DiffEventType.FANOUT_CHANGED:
            fo_before = self.properties_before.get("fanout", 0)
            fo_after = self.properties_after.get("fanout", 0)
            # Bucket: small (<10), medium (10-50), large (>50)
            bucket = "large" if fo_after > 50 else "medium" if fo_after > 10 else "small"
            return f"fanout:{bucket}"

        if self.event_type == DiffEventType.CELL_TYPE_CHANGED:
            return (f"cell_type:{self.properties_before.get('cell_type', '?')}"
                    f"->{self.properties_after.get('cell_type', '?')}")

        return self.event_type.value


@dataclass
class SEGDiff:
    """
    Complete diff between two SEG runs.

    Contains all detected changes, organized for CCR consumption.
    """
    baseline_run_id: str
    current_run_id: str
    events: list[DiffEvent] = field(default_factory=list)

    # Summary
    nodes_added: int = 0
    nodes_removed: int = 0
    nodes_modified: int = 0
    constraints_changed: int = 0
    paths_degraded: int = 0
    paths_improved: int = 0

    def get_events_by_type(self, event_type: DiffEventType) -> list[DiffEvent]:
        return [e for e in self.events if e.event_type == event_type]

    def get_events_touching_node(self, node_key: str) -> list[DiffEvent]:
        return [e for e in self.events if e.node_key == node_key]

    def get_events_affecting_path(self, path_key: str) -> list[DiffEvent]:
        return [e for e in self.events if path_key in e.affected_path_keys]


def compute_diff(baseline: SEGRun, current: SEGRun) -> SEGDiff:
    """
    Compute the structural delta between two SEG runs.

    Deterministic: same inputs always produce same diff.
    """
    diff = SEGDiff(
        baseline_run_id=baseline.run_id,
        current_run_id=current.run_id,
    )

    baseline_keys = set(baseline.nodes.keys())
    current_keys = set(current.nodes.keys())

    # --- Nodes added ---
    for key in sorted(current_keys - baseline_keys):
        node = current.nodes[key]
        if node.node_type == NodeType.TIMING_PATH:
            # Path records are a report sample, not proof that a design object
            # was added to the implemented netlist.
            continue
        event_type = (DiffEventType.CONSTRAINT_ADDED
                      if node.node_type == NodeType.CONSTRAINT
                      else DiffEventType.NODE_ADDED)
        diff.events.append(DiffEvent(
            event_type=event_type,
            node_key=key,
            node_type=node.node_type,
            description=f"{node.node_type.value} added: {key}",
            properties_after=dict(node.properties),
        ))
        diff.nodes_added += 1
        if node.node_type == NodeType.CONSTRAINT:
            diff.constraints_changed += 1

    # --- Nodes removed ---
    for key in sorted(baseline_keys - current_keys):
        node = baseline.nodes[key]
        if node.node_type == NodeType.TIMING_PATH:
            continue
        event_type = (DiffEventType.CONSTRAINT_REMOVED
                      if node.node_type == NodeType.CONSTRAINT
                      else DiffEventType.NODE_REMOVED)
        diff.events.append(DiffEvent(
            event_type=event_type,
            node_key=key,
            node_type=node.node_type,
            description=f"{node.node_type.value} removed: {key}",
            properties_before=dict(node.properties),
        ))
        diff.nodes_removed += 1
        if node.node_type == NodeType.CONSTRAINT:
            diff.constraints_changed += 1

    # --- Nodes modified ---
    for key in sorted(baseline_keys & current_keys):
        b_node = baseline.nodes[key]
        c_node = current.nodes[key]

        if b_node.node_type == NodeType.TIMING_PATH or c_node.node_type == NodeType.TIMING_PATH:
            # Timing is represented by typed degradation/improvement events
            # below; generic property changes here would rank the symptom.
            continue
        if b_node.properties == c_node.properties:
            continue

        changes = _detect_property_changes(b_node, c_node)
        for event in changes:
            diff.events.append(event)
            diff.nodes_modified += 1

    # --- Timing path degradation/improvement ---
    for b_path, c_path in _match_timing_paths(baseline, current):
        b_slack = b_path.properties.get("slack_ns", 0)
        c_slack = c_path.properties.get("slack_ns", 0)
        delta = c_slack - b_slack  # Positive = improved

        if abs(delta) <= 0.001:  # 1 ps noise tolerance
            continue

        path_label = (
            f"{c_path.properties.get('startpoint', '')}→"
            f"{c_path.properties.get('endpoint', '')}"
        )
        if delta < 0:
            diff.events.append(DiffEvent(
                event_type=DiffEventType.TIMING_DEGRADED,
                node_key=c_path.key,
                node_type=NodeType.TIMING_PATH,
                description=(f"Path {path_label}: slack degraded "
                             f"{b_slack:.3f}ns → {c_slack:.3f}ns "
                             f"(Δ={delta:.3f}ns)"),
                properties_before={"slack_ns": b_slack},
                properties_after={"slack_ns": c_slack},
                magnitude=abs(delta),
            ))
            diff.paths_degraded += 1
        else:
            diff.events.append(DiffEvent(
                event_type=DiffEventType.TIMING_IMPROVED,
                node_key=c_path.key,
                node_type=NodeType.TIMING_PATH,
                description=(f"Path {path_label}: slack improved "
                             f"{b_slack:.3f}ns → {c_slack:.3f}ns "
                             f"(Δ=+{delta:.3f}ns)"),
                properties_before={"slack_ns": b_slack},
                properties_after={"slack_ns": c_slack},
                magnitude=abs(delta),
            ))
            diff.paths_improved += 1

    return diff


def _match_timing_paths(baseline: SEGRun, current: SEGRun) -> list[tuple[SEGNode, SEGNode]]:
    """Match reported paths by endpoints/group/type and ordered path structure.

    The report index is intentionally excluded: tools can reorder path blocks
    when slack changes. For a unique endpoint/group/type tuple, the paths are
    paired directly so topology changes remain comparable. Duplicate tuples
    are disambiguated by their ordered traversed objects. Ambiguous, unmatched
    duplicate samples are left unmatched rather than guessed.
    """
    baseline_groups: dict[tuple[str, str, str, str], list[SEGNode]] = defaultdict(list)
    current_groups: dict[tuple[str, str, str, str], list[SEGNode]] = defaultdict(list)
    for node in baseline.get_timing_paths():
        baseline_groups[_path_group_key(node)].append(node)
    for node in current.get_timing_paths():
        current_groups[_path_group_key(node)].append(node)

    matched: list[tuple[SEGNode, SEGNode]] = []
    for group_key in sorted(set(baseline_groups) & set(current_groups)):
        before = baseline_groups[group_key]
        after = current_groups[group_key]
        if len(before) == 1 and len(after) == 1:
            matched.append((before[0], after[0]))
            continue

        before_by_path: dict[tuple[tuple[str, str], ...], list[SEGNode]] = defaultdict(list)
        after_by_path: dict[tuple[tuple[str, str], ...], list[SEGNode]] = defaultdict(list)
        for node in before:
            before_by_path[_traversal_signature(baseline, node)].append(node)
        for node in after:
            after_by_path[_traversal_signature(current, node)].append(node)

        unmatched_before: list[SEGNode] = []
        unmatched_after: list[SEGNode] = []
        for signature in sorted(set(before_by_path) | set(after_by_path)):
            left = sorted(before_by_path.get(signature, []), key=_path_order)
            right = sorted(after_by_path.get(signature, []), key=_path_order)
            if not signature and (len(left) > 1 or len(right) > 1):
                unmatched_before.extend(left)
                unmatched_after.extend(right)
                continue
            count = min(len(left), len(right))
            matched.extend(zip(left[:count], right[:count]))
            unmatched_before.extend(left[count:])
            unmatched_after.extend(right[count:])

        # One remaining path on either side is unambiguous even if its
        # traversal changed. Multiple unmatched paths are not guessed.
        if len(unmatched_before) == 1 and len(unmatched_after) == 1:
            matched.append((unmatched_before[0], unmatched_after[0]))

    return sorted(
        matched,
        key=lambda pair: (_path_group_key(pair[0]), pair[0].key, pair[1].key),
    )


def _path_group_key(node: SEGNode) -> tuple[str, str, str, str]:
    properties = node.properties
    return (
        str(properties.get("startpoint") or ""),
        str(properties.get("endpoint") or ""),
        str(properties.get("path_group") or "default"),
        str(properties.get("path_type") or "max").lower(),
    )


def _traversal_signature(
    run: SEGRun, node: SEGNode,
) -> tuple[tuple[str, str], ...]:
    edges = sorted(
        run.get_edges_from(node.key, EdgeType.TRAVERSES),
        key=lambda edge: (int(edge.properties.get("order", 0)), edge.target_id),
    )
    return tuple(
        (edge.target_id, str(edge.properties.get("edge_polarity") or ""))
        for edge in edges
    )


def _path_order(node: SEGNode) -> tuple[float, str]:
    try:
        slack = float(node.properties.get("slack_ns"))
    except (TypeError, ValueError, OverflowError):
        slack = float("inf")
    return slack, node.key


def _detect_property_changes(baseline: SEGNode, current: SEGNode) -> list[DiffEvent]:
    """Detect specific property changes between two versions of a node."""
    events = []
    b = baseline.properties
    c = current.properties

    # Placement change
    if (b.get("x") != c.get("x") or b.get("y") != c.get("y")):
        if b.get("x") is not None and c.get("x") is not None:
            events.append(DiffEvent(
                event_type=DiffEventType.PLACEMENT_CHANGED,
                node_key=baseline.key,
                node_type=baseline.node_type,
                description=(f"Placement changed: ({b.get('x')},{b.get('y')}) "
                             f"→ ({c.get('x')},{c.get('y')})"),
                properties_before={"x": b.get("x"), "y": b.get("y")},
                properties_after={"x": c.get("x"), "y": c.get("y")},
                magnitude=_placement_distance(b, c),
            ))

    # Fanout change
    if b.get("fanout") != c.get("fanout"):
        fo_b = b.get("fanout", 0)
        fo_c = c.get("fanout", 0)
        events.append(DiffEvent(
            event_type=DiffEventType.FANOUT_CHANGED,
            node_key=baseline.key,
            node_type=baseline.node_type,
            description=f"Fanout changed: {fo_b} → {fo_c}",
            properties_before={"fanout": fo_b},
            properties_after={"fanout": fo_c},
            magnitude=abs(fo_c - fo_b),
        ))

    # Cell type change
    if b.get("cell_type") != c.get("cell_type"):
        events.append(DiffEvent(
            event_type=DiffEventType.CELL_TYPE_CHANGED,
            node_key=baseline.key,
            node_type=baseline.node_type,
            description=f"Cell type changed: {b.get('cell_type')} → {c.get('cell_type')}",
            properties_before={"cell_type": b.get("cell_type")},
            properties_after={"cell_type": c.get("cell_type")},
        ))

    # Constraint value change
    if baseline.node_type == NodeType.CONSTRAINT:
        changed_props = {k: (b.get(k), c.get(k)) for k in set(b) | set(c)
                         if b.get(k) != c.get(k)}
        if changed_props:
            events.append(DiffEvent(
                event_type=DiffEventType.CONSTRAINT_MODIFIED,
                node_key=baseline.key,
                node_type=baseline.node_type,
                description=f"Constraint modified: {changed_props}",
                properties_before={k: v[0] for k, v in changed_props.items()},
                properties_after={k: v[1] for k, v in changed_props.items()},
            ))

    # Generic property diff (catch-all for other changes)
    if not events:
        changed = {k for k in set(b) | set(c) if b.get(k) != c.get(k)}
        if changed:
            events.append(DiffEvent(
                event_type=DiffEventType.NODE_MODIFIED,
                node_key=baseline.key,
                node_type=baseline.node_type,
                description=f"Properties changed: {', '.join(sorted(changed))}",
                properties_before={k: b.get(k) for k in changed},
                properties_after={k: c.get(k) for k in changed},
            ))

    return events


def _placement_distance(b: dict, c: dict) -> float:
    """Manhattan distance between two placements."""
    bx, by = b.get("x", 0) or 0, b.get("y", 0) or 0
    cx, cy = c.get("x", 0) or 0, c.get("y", 0) or 0
    return abs(cx - bx) + abs(cy - by)

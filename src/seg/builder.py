"""
SEG Builder — constructs a Semantic Execution Graph from parsed timing data.

This is the bridge between format-specific parsers (Vivado, OpenSTA, PrimeTime)
and the canonical graph that CCR operates on.

Pipeline (Section 3):
  1. Format-specific parser extracts raw data
  2. Canonical ID resolution maps objects to stable identifiers
  3. Graph construction emits a versioned SEGRun
  4. Validation gate checks self-consistency
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from src.parsers.vivado_timing import (
    TimingPathDetail,
    TimingSummary,
    load_and_parse_report,
)
from src.seg.graph import (
    CanonicalID,
    ConstraintType,
    EdgeType,
    NodeType,
    SEGEdge,
    SEGNode,
    SEGRun,
)

logger = logging.getLogger(__name__)


def _canonicalize_vivado_instance(instance: str) -> tuple[str, str]:
    """
    Resolve a Vivado hierarchical instance name to (hierarchy, leaf).

    e.g., "u_cpu/u_ibex_core/ex_block_i/alu_i/result_reg[3]"
      → hierarchy="u_cpu/u_ibex_core/ex_block_i/alu_i", instance="result_reg[3]"
    """
    parts = instance.rsplit("/", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return "", parts[0]


def _canonicalize_location(location: str) -> str:
    """Normalize a Vivado location (SLICE_XnYm) to a stable ID."""
    return location  # Already canonical for Vivado/FPGA


def build_from_vivado_paths(
    paths: list[TimingPathDetail],
    summary: TimingSummary | None = None,
    design_name: str = "unknown",
    run_id: str | None = None,
    baseline_run_id: str | None = None,
) -> SEGRun:
    """
    Build an SEGRun from parsed Vivado timing path data.

    This is the Vivado-specific adapter (equivalent to SEG v0.1's
    OpenSTA parser in the spec, adapted for Vivado).
    """
    if run_id is None:
        run_id = f"vivado_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"

    seg = SEGRun(
        run_id=run_id,
        design_name=design_name,
        tool="vivado",
        tool_version="2025.2",
        timestamp=datetime.now(timezone.utc).isoformat(),
        baseline_run_id=baseline_run_id,
    )

    # Set summary metrics
    if summary:
        seg.clock_period_ns = summary.clock_period_ns
        seg.wns_ns = summary.wns_ns
        seg.tns_ns = summary.tns_ns
        seg.total_paths = summary.tns_total_endpoints
        seg.violating_paths = summary.tns_failing_endpoints

    # Track seen nodes to avoid duplicates
    seen_nodes: set[str] = set()

    for path_idx, path in enumerate(paths):
        # --- Create timing path node ---
        path_id = CanonicalID(
            hierarchy="timing_paths",
            instance=f"path_{path_idx}",
        )
        path_node = SEGNode(
            id=path_id,
            node_type=NodeType.TIMING_PATH,
            properties={
                "startpoint": path.source,
                "endpoint": path.destination,
                "slack_ns": path.slack_ns,
                # Reconstruct the effective arrival from the report's required
                # time and slack. data_delay_ns below keeps the reported data
                # path delay separately (these differ when clock effects apply).
                "arrival_ns": path.requirement_ns - path.slack_ns,
                "required_ns": path.requirement_ns,
                "path_type": path.path_type,
                "status": path.status,
                "logic_levels": path.logic_levels,
                "data_delay_ns": path.data_path_delay_ns,
                "logic_delay_ns": path.logic_delay_ns,
                "route_delay_ns": path.route_delay_ns,
                "logic_pct": path.logic_pct,
                "route_pct": path.route_pct,
                "clock_skew_ns": path.clock_skew_ns,
                "max_net_fanout": path.max_net_fanout,
                "placement_span_x": path.placement_span_x,
                "placement_span_y": path.placement_span_y,
                "cell_type_counts": path.cell_type_counts,
                "path_group": path.path_group,
            },
        )
        seg.add_node(path_node)
        seg.total_paths += 1
        if path.slack_ns < 0:
            seg.violating_paths += 1

        # --- Create cell nodes and TRAVERSES edges ---
        for cell_idx, cell in enumerate(path.cells):
            hierarchy, instance = _canonicalize_vivado_instance(cell.instance)
            cell_id = CanonicalID(
                hierarchy=hierarchy or "design",
                instance=instance,
            )

            if cell_id.key not in seen_nodes:
                cell_node = SEGNode(
                    id=cell_id,
                    node_type=NodeType.CELL,
                    properties={
                        "cell_type": cell.cell_type,
                        "location": cell.location,
                        "x": cell.x,
                        "y": cell.y,
                        "prop_type": cell.prop_type,
                    },
                )
                seg.add_node(cell_node)
                seen_nodes.add(cell_id.key)

            # Traversal edge: path → cell
            seg.add_edge(SEGEdge(
                source_id=path_id.key,
                target_id=cell_id.key,
                edge_type=EdgeType.TRAVERSES,
                properties={
                    "order": cell_idx,
                    "incr_delay_ns": cell.incr_ns,
                    "cumulative_delay_ns": cell.path_ns,
                    "edge_polarity": cell.edge,
                },
            ))

        # --- Create net nodes and DRIVES/LOADS edges ---
        for net in path.nets:
            net_hierarchy, net_instance = _canonicalize_vivado_instance(net.name)
            net_id = CanonicalID(
                hierarchy=net_hierarchy or "nets",
                instance=net_instance,
            )

            if net_id.key not in seen_nodes:
                net_node = SEGNode(
                    id=net_id,
                    node_type=NodeType.NET,
                    properties={
                        "fanout": net.fanout,
                        "route_type": net.route_type,
                    },
                )
                seg.add_node(net_node)
                seen_nodes.add(net_id.key)

    # --- Add clock constraint node if we have summary ---
    if summary and summary.clock_name:
        clk_id = CanonicalID(hierarchy="constraints", instance=summary.clock_name)
        clk_node = SEGNode(
            id=clk_id,
            node_type=NodeType.CONSTRAINT,
            properties={
                "constraint_type": ConstraintType.CLOCK_DEF.value,
                "period_ns": summary.clock_period_ns,
                "frequency_mhz": summary.clock_frequency_mhz,
            },
        )
        seg.add_node(clk_node)

    # Update WNS/TNS from paths if no summary
    if not summary and paths:
        slacks = [p.slack_ns for p in paths]
        seg.wns_ns = min(slacks) if slacks else 0.0
        seg.tns_ns = sum(s for s in slacks if s < 0)

    return seg


def _canonicalize_opensta_instance(instance: str) -> tuple[str, str]:
    """Resolve OpenSTA hierarchical instance name."""
    parts = instance.rsplit("/", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return "", parts[0]

def build_from_opensta_paths(
    paths: list[TimingPathDetail],
    summary: TimingSummary | None = None,
    design_name: str = "unknown",
    run_id: str | None = None,
    baseline_run_id: str | None = None,
) -> SEGRun:
    """Build an SEGRun from parsed OpenSTA timing path data."""
    if run_id is None:
        run_id = f"opensta_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"

    seg = SEGRun(
        run_id=run_id,
        design_name=design_name,
        tool="opensta",
        tool_version="unknown",
        timestamp=datetime.now(timezone.utc).isoformat(),
        baseline_run_id=baseline_run_id,
    )

    if summary:
        seg.clock_period_ns = summary.clock_period_ns
        seg.wns_ns = summary.wns_ns
        seg.tns_ns = summary.tns_ns
        seg.total_paths = summary.tns_total_endpoints
        seg.violating_paths = summary.tns_failing_endpoints

    seen_nodes: set[str] = set()

    for path_idx, path in enumerate(paths):
        path_id = CanonicalID(hierarchy="timing_paths", instance=f"path_{path_idx}")
        path_node = SEGNode(
            id=path_id,
            node_type=NodeType.TIMING_PATH,
            properties={
                "startpoint": path.source,
                "endpoint": path.destination,
                "slack_ns": path.slack_ns,
                "arrival_ns": path.data_path_delay_ns or None,
                "effective_arrival_ns": (
                    path.requirement_ns - path.slack_ns if path.requirement_ns else None
                ),
                "required_ns": path.requirement_ns or None,
                "data_delay_ns": path.data_path_delay_ns,
                # OpenSTA's table parser does not currently distinguish every
                # cell arc from routed net delay; leave the split unavailable
                # instead of presenting parser defaults as measured zeroes.
                "logic_delay_ns": None,
                "route_delay_ns": None,
                "reported_cell_arc_count": path.logic_levels,
                "path_group": path.path_group,
                "status": path.status,
                "path_type": path.path_type,
            },
        )
        seg.add_node(path_node)
        seg.total_paths += 1
        if path.slack_ns < 0:
            seg.violating_paths += 1

        for cell_idx, cell in enumerate(path.cells):
            hierarchy, instance = _canonicalize_opensta_instance(cell.instance)
            cell_id = CanonicalID(hierarchy=hierarchy or "design", instance=instance)

            if cell_id.key not in seen_nodes:
                cell_node = SEGNode(
                    id=cell_id,
                    node_type=NodeType.CELL,
                    properties={
                        "cell_type": cell.cell_type,
                        "location": cell.location,
                    },
                )
                seg.add_node(cell_node)
                seen_nodes.add(cell_id.key)

            seg.add_edge(SEGEdge(
                source_id=path_id.key,
                target_id=cell_id.key,
                edge_type=EdgeType.TRAVERSES,
                properties={
                    "order": cell_idx,
                    "incr_delay_ns": cell.incr_ns,
                    "cumulative_delay_ns": cell.path_ns,
                    "edge_polarity": cell.edge,
                },
            ))

    if not summary and paths:
        slacks = [p.slack_ns for p in paths]
        seg.wns_ns = min(slacks) if slacks else 0.0
        seg.tns_ns = sum(s for s in slacks if s < 0)

    return seg

def build_from_report_file(
    filepath: str,
    design_name: str = "unknown",
    run_id: str | None = None,
    baseline_run_id: str | None = None,
) -> SEGRun:
    """
    Build SEG from a raw timing report file (Vivado or OpenSTA).
    """
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    if "Startpoint:" in content:
        from src.parsers.opensta_timing import load_and_parse_opensta
        parsed = load_and_parse_opensta(filepath)
        seg = build_from_opensta_paths(
            paths=parsed.get("paths", []),
            summary=parsed.get("summary", None),
            design_name=design_name,
            run_id=run_id,
            baseline_run_id=baseline_run_id,
        )
    else:
        parsed = load_and_parse_report(filepath)
        seg = build_from_vivado_paths(
            paths=parsed.get("paths", []),
            summary=parsed.get("summary", None),
            design_name=design_name,
            run_id=run_id,
            baseline_run_id=baseline_run_id,
        )

    errors = seg.validate()
    if errors:
        logger.warning(f"SEG validation found {len(errors)} issues:")
        for e in errors[:10]:
            logger.warning(f"  {e}")
    else:
        logger.info(f"SEG built: {len(seg.nodes)} nodes, {len(seg.edges)} edges, checksum={seg.checksum[:12]}")

    return seg

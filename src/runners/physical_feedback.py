"""Build SEG/CCR feedback from real OpenROAD timing reports.

This adapter deliberately keeps full-design timing metrics from ORFS separate
from the limited set of detailed paths printed in the report. SEG/CCR explain
the reported path changes; they do not replace ORFS signoff metrics.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from src.ccr.resolver import (
    CCR_CANDIDATE_FILTER_POLICY,
    CCRResult,
    resolve as ccr_resolve,
)
from src.optimization.optimizer import GroundedOptimizer
from src.parsers.opensta_timing import parse_opensta_report
from src.runners.orfs_runner import ORFSRunResult
from src.seg.builder import build_from_opensta_paths
from src.seg.diff import SEGDiff, compute_diff
from src.seg.graph import CanonicalID, NodeType, SEGNode, SEGRun


_SAFE_ORFS_FEEDBACK_PARAMETERS = {
    "PLACE_DENSITY",
    "CORE_UTILIZATION",
    "CTS_BUF_DISTANCE",
    "MAX_FANOUT",
    "SETUP_SLACK_MARGIN",
    "HOLD_SLACK_MARGIN",
    "CELL_SIZING",
    "CTS_CLUSTER_SIZE",
    "CTS_CLUSTER_DIAMETER",
}


def _validated_orfs_changes(proposals: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    """Limit feedback to known ORFS variables and conservative value ranges."""
    accepted: dict[str, str] = {}
    rejected: list[str] = []
    for raw_name, raw_value in proposals.items():
        name = str(raw_name).strip().upper()
        value = str(raw_value).strip()
        if name not in _SAFE_ORFS_FEEDBACK_PARAMETERS:
            rejected.append(f"{name or '<empty>'}: unsupported physical override")
            continue
        if not value or any(char in value for char in "\n\r;$`\\"):
            rejected.append(f"{name}: invalid value syntax")
            continue
        if name == "CELL_SIZING":
            if value.lower() not in {"aggressive", "area"}:
                rejected.append(f"{name}: expected aggressive or area")
                continue
            value = value.lower()
        else:
            try:
                numeric = float(value)
            except ValueError:
                rejected.append(f"{name}: expected a numeric value")
                continue
            bounds = {
                "PLACE_DENSITY": (0.30, 0.98),
                "CORE_UTILIZATION": (1.0, 100.0),
                "CTS_BUF_DISTANCE": (1.0, 10000.0),
                "MAX_FANOUT": (1.0, 1000000.0),
                "SETUP_SLACK_MARGIN": (0.0, 1.0),
                "HOLD_SLACK_MARGIN": (0.0, 1.0),
                "CTS_CLUSTER_SIZE": (1.0, 100000.0),
                "CTS_CLUSTER_DIAMETER": (1.0, 1000000.0),
            }
            low, high = bounds[name]
            if not low <= numeric <= high:
                rejected.append(f"{name}: value outside the supported range")
                continue
            value = str(raw_value).strip()
        accepted[name] = value
    return accepted, rejected


def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _serialize_setup_path(seg: SEGRun, path_node) -> dict[str, Any]:
    """Return a JSON-safe view of one detailed setup path and its cells."""
    traversals = sorted(
        seg.get_edges_from(path_node.key),
        key=lambda edge: int(edge.properties.get("order", 0)),
    )
    cells = []
    for edge in traversals:
        node = seg.get_node(edge.target_id)
        if node is None:
            continue
        cells.append({
            "id": node.key,
            "cell_type": str(node.properties.get("cell_type") or "cell"),
            "incremental_delay_ns": _finite_number(edge.properties.get("incr_delay_ns")),
            "order": int(edge.properties.get("order", 0)),
        })

    properties = path_node.properties
    return {
        "path_key": path_node.key,
        "source": str(properties.get("startpoint") or "Unknown"),
        "endpoint": str(properties.get("endpoint") or "Unknown"),
        "path_group": str(properties.get("path_group") or "default"),
        "path_type": str(properties.get("path_type") or "max"),
        "ordered_traversal_ids": [str(cell["id"]) for cell in cells],
        "slack_ns": _finite_number(properties.get("slack_ns")),
        "arrival_ns": _finite_number(properties.get("arrival_ns")),
        "effective_arrival_ns": _finite_number(properties.get("effective_arrival_ns")),
        "required_ns": _finite_number(properties.get("required_ns")),
        "data_delay_ns": _finite_number(properties.get("data_delay_ns")),
        "logic_delay_ns": _finite_number(properties.get("logic_delay_ns")),
        "route_delay_ns": _finite_number(properties.get("route_delay_ns")),
        "reported_cell_arc_count": properties.get("reported_cell_arc_count"),
        "path_group": properties.get("path_group"),
        "path_type": str(properties.get("path_type") or "max"),
        "cell_count": len(cells),
        "cells": cells,
        "traversal_edge_count": len(traversals),
        "scope": "reported detailed setup path; full-design WNS/TNS are separate metrics",
    }


def _serialize_setup_paths(seg: SEGRun) -> list[dict[str, Any]]:
    """Serialize every detailed setup path printed in the timing report.

    These paths remain a report sample, not an enumeration of every design path.
    """
    path_nodes = [
        node for node in seg.get_timing_paths()
        if node.properties.get("path_role") != "full_design_summary"
    ]
    def slack_key(node):
        slack = _finite_number(node.properties.get("slack_ns"))
        return (slack if slack is not None else float("inf"), node.key)

    return [_serialize_setup_path(seg, node) for node in sorted(path_nodes, key=slack_key)]


@dataclass
class PhysicalFeedbackSnapshot:
    """SEG and causal diagnosis from one successful physical run."""

    seg: SEGRun | None
    diff: SEGDiff | None
    ccr: CCRResult | None
    summary: dict[str, Any]


class PhysicalFeedbackTracker:
    """Accumulate real-run SEG/CCR evidence and grounded PnR proposals."""

    def __init__(self, design_name: str, llm_call_fn=None):
        self.design_name = design_name
        self.optimizer = GroundedOptimizer(llm_call_fn=llm_call_fn, auto_discover=False)
        self.previous_seg: SEGRun | None = None
        self.history: list[dict[str, Any]] = []
        self.pending_changes: dict[str, str] = {}

    def record(
        self,
        result: ORFSRunResult,
        iteration: int,
        clock_period_ns: float,
        config: dict[str, Any] | None = None,
    ) -> PhysicalFeedbackSnapshot:
        """Parse a physical report, build an SEG, and diagnose its delta."""
        run_id = f"{self.design_name}_openroad_{iteration}"
        if not result.success:
            summary = {
                "iteration": iteration,
                "status": "physical_run_failed",
                "error": result.error,
            }
            self.history.append(summary)
            self.previous_seg = None
            self.pending_changes = {}
            return PhysicalFeedbackSnapshot(None, None, None, summary)

        report = result.timing_report_text or ""
        try:
            parsed = parse_opensta_report(report)
            paths = [
                path for path in parsed.get("paths", [])
                if str(getattr(path, "path_type", "max")).lower() in {"max", "setup"}
                and str(getattr(path, "source", ""))
                and str(getattr(path, "destination", ""))
            ]
        except (TypeError, ValueError, IndexError, AttributeError) as exc:
            paths = []
            parse_error = str(exc)
        else:
            parse_error = ""

        try:
            seg = build_from_opensta_paths(
                paths=paths,
                summary=None,
                design_name=self.design_name,
                run_id=run_id,
                baseline_run_id=self.previous_seg.run_id if self.previous_seg else None,
            )
        except Exception as exc:
            summary = {
                "iteration": iteration,
                "status": "seg_build_failed",
                "wns_ns": result.wns_ns,
                "tns_ns": result.tns_ns,
                "timing_report_path": result.timing_report_path,
                "detail": str(exc),
            }
            self.history.append(summary)
            self.previous_seg = None
            self.pending_changes = {}
            return PhysicalFeedbackSnapshot(None, None, None, summary)
        # WNS and TNS come from ORFS's full-design summary. The path graph is
        # the detailed critical-path sample included in the timing report.
        seg.clock_period_ns = float(clock_period_ns)
        seg.wns_ns = float(result.wns_ns)
        seg.tns_ns = float(result.tns_ns)
        # This stable summary node lets CCR compare the actual full-design WNS
        # even when the worst endpoint changes or the report prints only a
        # limited set of detailed timing paths.
        summary_node = SEGNode(
            id=CanonicalID("timing_paths", "orfs_full_design_wns"),
            node_type=NodeType.TIMING_PATH,
            properties={
                "startpoint": "__ORFS_FULL_DESIGN_WNS__",
                "endpoint": "__ORFS_FULL_DESIGN_WNS__",
                "slack_ns": seg.wns_ns,
                "status": "MET" if seg.wns_ns >= 0 else "VIOLATED",
                "path_type": "max",
                "path_role": "full_design_summary",
            },
        )
        seg.add_node(summary_node)
        seg.total_paths = len(seg.get_timing_paths())
        seg.violating_paths = sum(
            1 for path in seg.get_timing_paths()
            if float(path.properties.get("slack_ns", 0.0)) < 0
        )
        for name, value in sorted((config or {}).items()):
            normalized_name = str(name).strip().upper()
            if not normalized_name:
                continue
            constraint = SEGNode(
                id=CanonicalID("constraints", f"orfs_{normalized_name.lower()}"),
                node_type=NodeType.CONSTRAINT,
                properties={
                    "constraint_type": "physical_parameter",
                    "parameter": normalized_name,
                    "value": str(value),
                },
            )
            seg.add_node(constraint)

        validation_errors = seg.validate()
        seg.compute_checksum()
        serialized_path_graphs = _serialize_setup_paths(seg)
        diff = None
        ccr = None
        diagnosis_error = ""
        if self.previous_seg is not None and not validation_errors:
            try:
                diff = compute_diff(self.previous_seg, seg)
                ccr = ccr_resolve(
                    baseline=self.previous_seg,
                    current=seg,
                    diff=diff,
                )
            except Exception as exc:
                diagnosis_error = str(exc)

        summary: dict[str, Any] = {
            "iteration": iteration,
            "status": (
                "seg_built" if paths else "seg_built_metrics_only"
            ) if not validation_errors else "seg_validation_failed",
            "run_id": seg.run_id,
            "seg_checksum": seg.checksum,
            "wns_ns": seg.wns_ns,
            "tns_ns": seg.tns_ns,
            "clock_period_context_ns": seg.clock_period_ns,
            "clock_period_context_note": "GLI input/report context; the staged SDC controls physical timing.",
            "reported_setup_path_count": len(paths),
            "detail": parse_error or (
                "" if paths else "Only full-design metrics were available; no detailed setup paths were parsed."
            ),
            "reported_path_scope": "detailed paths printed by the ORFS/OpenSTA report",
            "metric_scope": "full-design metrics parsed by ORFSRunner",
            "setup_violation_count": result.setup_violation_count,
            "hold_violation_count": result.hold_violation_count,
            "timing_evidence_complete": result.timing_evidence_complete,
            "timing_report_path": result.timing_report_path,
            "validation_errors": validation_errors,
            "seg_path_graphs": serialized_path_graphs,
            "seg_path_graph": serialized_path_graphs[0] if serialized_path_graphs else None,
        }
        if diff is not None:
            summary["diff"] = {
                "event_count": len(diff.events),
                "paths_degraded": diff.paths_degraded,
                "paths_improved": diff.paths_improved,
                "constraints_changed": diff.constraints_changed,
            }
        if diagnosis_error:
            summary["diagnosis_error"] = diagnosis_error
        if ccr is not None:
            summary["ccr"] = {
                "analysis_status": ccr.analysis_status,
                "scoring_method": "deterministic weighted heuristic; scores are not probabilities or proof of causation",
                "scoring_weights": dict(ccr.scoring_weights),
                "diagnosis": ccr.to_diagnosis_text(),
                "degraded_paths": ccr.total_degraded_paths,
                "candidate_cause_count": ccr.candidate_cause_count,
                "candidate_exclusion_counts": dict(ccr.candidate_exclusion_counts),
                "candidate_filter_policy": CCR_CANDIDATE_FILTER_POLICY,
                "ranked_cause_count": len(ccr.get_cause_rankings()),
                "cause_rankings": ccr.get_cause_rankings(),
                "scored_path_edge_count": len(ccr.causal_edges),
                "causal_edges": [
                    {
                        "rank": edge.rank,
                        "fingerprint": edge.fingerprint,
                        "event_type": edge.diff_event.event_type.value,
                        "node_key": edge.diff_event.node_key,
                        "path_key": edge.path_key,
                        "cause": edge.diff_event.description,
                        "score": edge.total_score,
                        "component_scores": {
                            "proximity": edge.proximity_score,
                            "magnitude": edge.magnitude_score,
                            "breadth": edge.breadth_score,
                            "precedent": edge.precedent_score,
                        },
                        "evidence": list(edge.evidence),
                    }
                    for edge in ccr.get_top_causes(len(ccr.causal_edges))
                ],
            }
            self.pending_changes = {}
            if ccr.causal_edges:
                try:
                    plan = self.optimizer.optimize(
                        ccr_result=ccr,
                        current_config=config or {},
                        iteration=iteration,
                    )
                    proposed, rejected = _validated_orfs_changes(plan.to_config_changes())
                    self.pending_changes = proposed
                    summary["optimization_plan"] = plan.to_dict()
                    summary["validated_pnr_changes"] = proposed
                    summary["rejected_pnr_changes"] = rejected
                except Exception as exc:
                    summary["optimization_error"] = str(exc)
        else:
            self.pending_changes = {}

        self.history.append(summary)
        self.previous_seg = seg if not validation_errors else None
        return PhysicalFeedbackSnapshot(seg, diff, ccr, summary)

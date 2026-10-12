"""
Execution Engine — runs EDA tools and captures timing reports.

Modes:
  1. Simulation: Models how parameter changes affect timing
     (for testing without real tools)
  2. Vivado Local: Runs Vivado on the host machine via Tcl batch
  3. Report-only: User provides pre-run .rpt files

The engine returns an SEGRun so GLI-FLOW can diff/score immediately.
"""

from __future__ import annotations

import logging
import math
import random
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.seg.graph import (
    CanonicalID, ConstraintType, EdgeType, NodeType,
    SEGEdge, SEGNode, SEGRun,
)
from src.seg.builder import build_from_report_file
from src.runners.constraint_writer import ConstraintPatch, ConstraintWriter

logger = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    """Result of an EDA tool execution."""
    success: bool
    seg: SEGRun | None = None
    report_path: str = ""
    log: str = ""
    runtime_seconds: float = 0.0
    error: str = ""


class ExecutionEngine:
    """
    Runs EDA tools (or simulates them) and returns SEG graphs.
    """

    def __init__(
        self,
        mode: str = "simulation",
        work_dir: str = "./gli_flow_runs",
        vivado_path: str = "vivado",
    ):
        """
        Args:
            mode: "simulation", "vivado", "report_only"
        """
        self.mode = mode
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.vivado_path = vivado_path
        self.writer = ConstraintWriter(tool="vivado" if mode == "vivado" else "orfs")

        # Simulation state
        self._sim_state: dict[str, Any] = {}

    def execute(
        self,
        patch: ConstraintPatch,
        iteration: int,
        design_name: str = "design",
        baseline_seg: SEGRun | None = None,
        report_path: str | None = None,
    ) -> ExecutionResult:
        """
        Execute one PnR run with the given constraint patch.

        Returns an ExecutionResult containing the new SEG.
        """
        if self.mode == "simulation":
            return self._execute_simulation(patch, iteration, design_name, baseline_seg)
        elif self.mode == "report_only" and report_path:
            return self._execute_report_only(report_path, iteration, design_name)
        elif self.mode == "vivado":
            return self._execute_vivado(patch, iteration, design_name)
        else:
            return ExecutionResult(
                success=False,
                error=f"Unknown mode: {self.mode}"
            )

    # ------------------------------------------------------------------
    # Simulation mode — models timing response to parameter changes
    # ------------------------------------------------------------------

    def _execute_simulation(
        self,
        patch: ConstraintPatch,
        iteration: int,
        design_name: str,
        baseline: SEGRun | None,
    ) -> ExecutionResult:
        """
        Simulate a PnR run by modeling how parameters affect timing.

        The simulation is deliberately imperfect — it models the
        general direction of changes but adds noise, just like
        real EDA tools have run-to-run variation.
        """
        logger.info(f"[Simulation] Executing iteration {iteration}")

        # Initialize simulation state from baseline
        if not self._sim_state:
            if baseline:
                self._sim_state = {
                    "wns_ns": baseline.wns_ns,
                    "original_wns": baseline.wns_ns,
                    "cells": {},
                    "fanouts": {},
                    "baseline_paths": [],
                    "place_density": 0.70,
                    "clock_period_ns": baseline.clock_period_ns or 10.0,
                }
                # Extract cell positions from baseline
                for key, node in baseline.nodes.items():
                    if node.node_type == NodeType.CELL:
                        self._sim_state["cells"][key] = {
                            "x": node.properties.get("x", 0),
                            "y": node.properties.get("y", 0),
                            "cell_type": node.properties.get("cell_type", "FDRE"),
                            "is_sequential": node.properties.get("is_sequential", False),
                        }
                    elif node.node_type == NodeType.NET:
                        self._sim_state["fanouts"][key] = node.properties.get("fanout", 1)

                # Preserve baseline path structure for RTL feedback
                for node in baseline.get_timing_paths():
                    self._sim_state["baseline_paths"].append(dict(node.properties))
            else:
                self._sim_state = {
                    "wns_ns": -2.0,
                    "cells": {
                        "alu/add_reg": {"x": 10, "y": 20, "cell_type": "FDRE"},
                        "alu/result_reg": {"x": 30, "y": 50, "cell_type": "FDRE"},
                        "ctrl/state_reg": {"x": 50, "y": 60, "cell_type": "FDRE"},
                        "ctrl/next_state": {"x": 52, "y": 62, "cell_type": "FDRE"},
                        "decoder/instr_reg": {"x": 30, "y": 40, "cell_type": "FDRE"},
                    },
                    "fanouts": {
                        "nets/clk_net": 100,
                        "nets/reset_net": 50,
                        "nets/data_bus": 8,
                    },
                    "place_density": 0.70,
                    "clock_period_ns": 10.0,
                }

        # Apply parameter changes and model their effect on timing
        wns_delta = 0.0

        for param, value in patch.changes.items():
            p = param.upper()

            if p == "PLACE_DENSITY":
                old_density = self._sim_state["place_density"]
                new_density = float(value)
                # Higher density → cells closer → shorter wires → better timing
                # But diminishing returns above 0.85, and congestion above 0.90
                density_delta = new_density - old_density
                if new_density < 0.90:
                    wns_delta += density_delta * 3.0  # ~3ns per 1.0 density change
                else:
                    wns_delta += density_delta * 1.0  # Congestion kills gains
                self._sim_state["place_density"] = new_density

                # Simulate cells moving closer together
                if density_delta > 0:
                    center_x = sum(c["x"] for c in self._sim_state["cells"].values()) / max(1, len(self._sim_state["cells"]))
                    center_y = sum(c["y"] for c in self._sim_state["cells"].values()) / max(1, len(self._sim_state["cells"]))
                    shrink = 1.0 - density_delta * 0.5
                    for cell in self._sim_state["cells"].values():
                        cell["x"] = center_x + (cell["x"] - center_x) * shrink
                        cell["y"] = center_y + (cell["y"] - center_y) * shrink

            elif p == "MAX_FANOUT":
                max_fo = int(float(value))
                # Buffer insertion reduces fanout → better timing
                for net_key, fo in self._sim_state["fanouts"].items():
                    if fo > max_fo:
                        old_fo = fo
                        self._sim_state["fanouts"][net_key] = max_fo
                        # Each halving of fanout ≈ 0.1ns improvement
                        wns_delta += 0.1 * math.log2(max(1, old_fo / max_fo))

            elif p == "CTS_BUF_DISTANCE":
                buf_dist = int(float(value))
                # Smaller buffer distance → more buffers → better clock distribution
                wns_delta += max(0, (100 - buf_dist)) * 0.005

            elif p == "CLOCK_PERIOD":
                new_period = float(value)
                old_period = self._sim_state["clock_period_ns"]
                # Relaxing clock → directly improves slack
                wns_delta += (new_period - old_period)
                self._sim_state["clock_period_ns"] = new_period

            elif p == "CELL_SIZING" and value == "aggressive":
                # Aggressive sizing → larger cells → faster but more area
                wns_delta += 0.3

            elif p == "SETUP_SLACK_MARGIN":
                # Adding margin makes the tool try harder
                margin = float(value)
                wns_delta += margin * 0.5

        # Add realistic noise (EDA tools aren't perfectly predictable)
        noise = random.gauss(0, 0.05)  # ±50ps noise
        wns_delta += noise

        # Apply diminishing returns near closure
        old_wns = self._sim_state["wns_ns"]
        if old_wns > -0.5 and wns_delta > 0:
            # Last 500ps is hardest — diminishing returns
            wns_delta *= 0.6

        new_wns = old_wns + wns_delta
        self._sim_state["wns_ns"] = new_wns

        # Build new SEG from simulated state
        seg = self._build_seg_from_sim(iteration, design_name)

        logger.info(
            f"[Simulation] WNS: {old_wns:.3f}ns → {new_wns:.3f}ns "
            f"(Δ={wns_delta:+.3f}ns)"
        )

        return ExecutionResult(
            success=True,
            seg=seg,
            runtime_seconds=random.uniform(60, 300),
        )

    def _build_seg_from_sim(self, iteration: int, design_name: str) -> SEGRun:
        """Build an SEG from the current simulation state."""
        run_id = f"{design_name}_sim_iter{iteration}"
        seg = SEGRun(
            run_id=run_id,
            design_name=design_name,
            tool="simulation",
            tool_version="1.0",
            timestamp=f"2026-07-16T00:00:{iteration:02d}Z",
        )

        wns = self._sim_state["wns_ns"]
        seg.wns_ns = wns
        seg.clock_period_ns = self._sim_state["clock_period_ns"]

        # Add cells
        for key, cell_data in self._sim_state["cells"].items():
            hier, inst = key.rsplit("/", 1)
            cid = CanonicalID(hierarchy=hier, instance=inst)
            seg.add_node(SEGNode(
                id=cid,
                node_type=NodeType.CELL,
                properties={
                    "cell_type": cell_data["cell_type"],
                    "x": round(cell_data["x"], 1),
                    "y": round(cell_data["y"], 1),
                },
            ))

        # Add nets
        for key, fanout in self._sim_state["fanouts"].items():
            hier, inst = key.rsplit("/", 1)
            nid = CanonicalID(hierarchy=hier, instance=inst)
            seg.add_node(SEGNode(
                id=nid,
                node_type=NodeType.NET,
                properties={"fanout": fanout},
            ))

        # Add clock constraint
        clk_id = CanonicalID(hierarchy="constraints", instance="sys_clk")
        seg.add_node(SEGNode(
            id=clk_id,
            node_type=NodeType.CONSTRAINT,
            properties={
                "constraint_type": ConstraintType.CLOCK_DEF.value,
                "period_ns": self._sim_state["clock_period_ns"],
            },
        ))

        # Add timing paths — preserve baseline path structure if available
        baseline_paths = self._sim_state.get("baseline_paths", [])
        cell_keys = list(self._sim_state["cells"].keys())

        if baseline_paths:
            # Carry forward structural path info from the original design.
            # Logic depth, start/end points don't change at PnR level —
            # only slack changes based on placement/routing.
            for idx, bp in enumerate(baseline_paths):
                path_id = CanonicalID(
                    hierarchy="timing_paths", instance=f"path_{idx}"
                )
                # Scale original slack proportionally to WNS improvement
                original_slack = bp.get("slack_ns", -1.0)
                original_wns = self._sim_state.get("original_wns", original_slack)
                if original_wns != 0:
                    ratio = wns / original_wns
                else:
                    ratio = 1.0
                slack = original_slack * ratio

                data_delay = bp.get("data_delay_ns", 5.0)
                logic_delay = bp.get("logic_delay_ns", 2.0)
                route_delay = bp.get("route_delay_ns", 3.0)

                seg.add_node(SEGNode(
                    id=path_id,
                    node_type=NodeType.TIMING_PATH,
                    properties={
                        "startpoint": bp.get("startpoint", ""),
                        "endpoint": bp.get("endpoint", ""),
                        "slack_ns": round(slack, 4),
                        "arrival_ns": round(data_delay, 4),
                        "required_ns": round(data_delay - slack, 4),
                        "logic_levels": bp.get("logic_levels", 10),
                        "data_delay_ns": round(data_delay, 4),
                        "logic_delay_ns": round(logic_delay, 4),
                        "route_delay_ns": round(route_delay, 4),
                        "logic_pct": bp.get("logic_pct", 50),
                        "route_pct": bp.get("route_pct", 50),
                        "path_group": bp.get("path_group", "clk"),
                    },
                ))

                # Traversal edges to available cells
                for order, ck in enumerate(cell_keys[:2]):
                    seg.add_edge(SEGEdge(
                        source_id=path_id.key, target_id=ck,
                        edge_type=EdgeType.TRAVERSES,
                        properties={"order": order, "incr_delay_ns": data_delay / 2},
                    ))
        else:
            # Fallback: generate synthetic paths
            for i in range(0, min(len(cell_keys) - 1, 4), 2):
                path_id = CanonicalID(
                    hierarchy="timing_paths", instance=f"path_{i // 2}"
                )
                slack = wns + (i // 2) * 0.5
                seg.add_node(SEGNode(
                    id=path_id,
                    node_type=NodeType.TIMING_PATH,
                    properties={
                        "startpoint": cell_keys[i],
                        "endpoint": cell_keys[i + 1],
                        "slack_ns": slack,
                        "arrival_ns": seg.clock_period_ns - slack,
                        "required_ns": seg.clock_period_ns,
                        "logic_levels": 5 - i,
                        "data_delay_ns": seg.clock_period_ns - slack,
                        "logic_delay_ns": 4.0,
                        "route_delay_ns": seg.clock_period_ns - slack - 4.0,
                    },
                ))

                seg.add_edge(SEGEdge(
                    source_id=path_id.key, target_id=cell_keys[i],
                    edge_type=EdgeType.TRAVERSES,
                    properties={"order": 0, "incr_delay_ns": 0.5},
                ))
                seg.add_edge(SEGEdge(
                    source_id=path_id.key, target_id=cell_keys[i + 1],
                    edge_type=EdgeType.TRAVERSES,
                    properties={"order": 1, "incr_delay_ns": 0.8},
                ))

        # Drive/load edges for first cell pair
        if len(cell_keys) >= 2:
            net_keys = list(self._sim_state["fanouts"].keys())
            if net_keys:
                seg.add_edge(SEGEdge(
                    source_id=cell_keys[0], target_id=net_keys[-1],
                    edge_type=EdgeType.DRIVES, properties={},
                ))
                seg.add_edge(SEGEdge(
                    source_id=net_keys[-1], target_id=cell_keys[1],
                    edge_type=EdgeType.LOADS, properties={},
                ))

        seg.total_paths = len(seg.get_timing_paths())
        seg.violating_paths = len(seg.get_violating_paths())
        seg.tns_ns = sum(
            n.properties.get("slack_ns", 0)
            for n in seg.get_timing_paths()
            if n.properties.get("slack_ns", 0) < 0
        )

        seg.validate()
        seg.compute_checksum()
        return seg

    # ------------------------------------------------------------------
    # Report-only mode — user provides pre-run reports
    # ------------------------------------------------------------------

    def _execute_report_only(
        self,
        report_path: str,
        iteration: int,
        design_name: str,
    ) -> ExecutionResult:
        """Parse a user-provided timing report into an SEG."""
        try:
            seg = build_from_report_file(
                filepath=report_path,
                design_name=design_name,
                run_id=f"{design_name}_iter{iteration}",
            )
            return ExecutionResult(success=True, seg=seg, report_path=report_path)
        except Exception as e:
            return ExecutionResult(success=False, error=str(e))

    # ------------------------------------------------------------------
    # Vivado mode — runs real Vivado
    # ------------------------------------------------------------------

    def _execute_vivado(
        self,
        patch: ConstraintPatch,
        iteration: int,
        design_name: str,
    ) -> ExecutionResult:
        """
        Run Vivado synthesis + implementation with modified constraints.

        Requires Vivado installed and a project directory.
        """
        run_dir = self.work_dir / f"iter_{iteration}"
        run_dir.mkdir(parents=True, exist_ok=True)

        # Write Tcl override
        tcl_path = run_dir / "gli_flow_overrides.tcl"
        self.writer.write_vivado_tcl(patch, tcl_path)

        # Write batch Tcl script
        batch_tcl = run_dir / "run_impl.tcl"
        batch_tcl.write_text(f"""
# GLI-FLOW automated run — iteration {iteration}
open_project {{project.xpr}}
source {tcl_path}
reset_run impl_1
launch_runs impl_1 -to_step write_bitstream
wait_on_run impl_1
open_run impl_1
report_timing_summary -file {run_dir / 'timing_summary.rpt'} -delay_type max
report_timing -of_objects [get_timing_paths -max_paths 20 -slack_lesser_than 0] \\
    -file {run_dir / 'timing_paths.rpt'}
close_project
""")

        try:
            result = subprocess.run(
                [self.vivado_path, "-mode", "batch", "-source", str(batch_tcl)],
                capture_output=True, text=True, timeout=7200,
                cwd=str(self.work_dir),
            )

            if result.returncode != 0:
                return ExecutionResult(
                    success=False,
                    error=f"Vivado failed: {result.stderr[:500]}",
                    log=result.stdout,
                )

            # Parse the generated timing report
            rpt_path = run_dir / "timing_paths.rpt"
            if rpt_path.exists():
                seg = build_from_report_file(
                    filepath=str(rpt_path),
                    design_name=design_name,
                    run_id=f"{design_name}_iter{iteration}",
                )
                return ExecutionResult(
                    success=True, seg=seg,
                    report_path=str(rpt_path),
                    log=result.stdout,
                    runtime_seconds=0,
                )
            else:
                return ExecutionResult(
                    success=False,
                    error="Vivado ran but no timing report generated",
                    log=result.stdout,
                )

        except FileNotFoundError:
            return ExecutionResult(
                success=False,
                error=f"Vivado not found at: {self.vivado_path}",
            )
        except subprocess.TimeoutExpired:
            return ExecutionResult(
                success=False,
                error="Vivado timed out (>2h)",
            )


"""
Constraint Writer — translates optimizer fix proposals into
actual EDA tool constraint files.

Supports:
  - Vivado XDC/Tcl
  - ORFS Makefile overrides (config_override.mk)
  - Generic SDC

The writer never invents constraints — it only applies
what the GLI-FLOW optimizer explicitly proposed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Map optimizer parameter names → ORFS Makefile variables
PARAM_TO_ORFS = {
    "PLACE_DENSITY":        "PLACE_DENSITY",
    "CORE_UTILIZATION":     "CORE_UTILIZATION",
    "CTS_BUF_DISTANCE":     "CTS_BUF_DISTANCE",
    "CTS_CLUSTER_SIZE":     "CTS_CLUSTER_SIZE",
    "CTS_CLUSTER_DIAMETER": "CTS_CLUSTER_DIAMETER",
    "MAX_FANOUT":           "MAX_FANOUT",
    "CELL_SIZING":          "ABC_AREA",  # Aggressive sizing → set ABC_AREA=0
    "SETUP_SLACK_MARGIN":   "SETUP_SLACK_MARGIN",
    "HOLD_SLACK_MARGIN":    "HOLD_SLACK_MARGIN",
    "MIN_ROUTING_LAYER":    "MIN_ROUTING_LAYER",
    "MAX_ROUTING_LAYER":    "MAX_ROUTING_LAYER",
    "GRT_LAYER_ADJUSTMENTS":"GRT_LAYER_ADJUSTMENTS",
    "CLOCK_PERIOD":         "CLOCK_PERIOD",
}

# Map optimizer parameter names → Vivado Tcl commands
PARAM_TO_VIVADO_TCL = {
    "PLACE_DENSITY":        "set_property STEPS.PLACE_DESIGN.ARGS.DIRECTIVE {directive}",
    "MAX_FANOUT":           "set_property MAX_FANOUT {value} [current_design]",
    "CLOCK_PERIOD":         "create_clock -period {value} [get_ports clk]",
    "SETUP_SLACK_MARGIN":   "set_clock_uncertainty {value} [get_clocks *]",
}


@dataclass
class ConstraintPatch:
    """A set of constraint modifications to apply."""
    changes: dict[str, str] = field(default_factory=dict)
    tool: str = "orfs"  # "orfs", "vivado", "generic_sdc"
    iteration: int = 0

    def summary(self) -> str:
        lines = [f"Constraint patch (iter {self.iteration}, tool={self.tool}):"]
        for k, v in self.changes.items():
            lines.append(f"  {k} = {v}")
        return "\n".join(lines)


class ConstraintWriter:
    """Writes optimizer proposals into constraint files."""

    def __init__(self, tool: str = "orfs"):
        """
        Args:
            tool: "orfs" for OpenROAD-flow-scripts, "vivado" for Vivado Tcl
        """
        self.tool = tool

    def build_patch(
        self,
        fix_proposals: list[dict[str, str]],
        iteration: int = 0,
    ) -> ConstraintPatch:
        """
        Convert optimizer fix proposals into a ConstraintPatch.

        Deduplicates: if multiple fixes target the same parameter,
        the highest-confidence one wins.
        """
        changes: dict[str, str] = {}
        seen_params: dict[str, str] = {}  # param → confidence

        for fix in fix_proposals:
            param = fix.get("parameter", "")
            value = fix.get("proposed_value", "")
            confidence = fix.get("confidence", "low")

            if not param or not value:
                continue

            # Confidence ranking
            conf_rank = {"high": 3, "medium": 2, "low": 1}.get(confidence, 0)
            prev_conf = {"high": 3, "medium": 2, "low": 1}.get(
                seen_params.get(param, ""), -1
            )

            if conf_rank > prev_conf:
                changes[param] = value
                seen_params[param] = confidence

        return ConstraintPatch(
            changes=changes,
            tool=self.tool,
            iteration=iteration,
        )

    def write_orfs_config(
        self,
        patch: ConstraintPatch,
        output_path: Path,
        base_config: dict[str, str] | None = None,
    ) -> Path:
        """
        Write an ORFS config_override.mk file.

        Merges patch changes with any base configuration.
        """
        config = dict(base_config or {})

        for param, value in patch.changes.items():
            orfs_var = PARAM_TO_ORFS.get(param, param)
            config[orfs_var] = value

        output_path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f"# GLI-FLOW auto-generated config — iteration {patch.iteration}",
            f"# DO NOT EDIT — regenerated each iteration",
            "",
        ]
        for var, val in sorted(config.items()):
            lines.append(f"export {var} = {val}")

        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info(f"Wrote ORFS config: {output_path} ({len(config)} vars)")
        return output_path

    def write_vivado_tcl(
        self,
        patch: ConstraintPatch,
        output_path: Path,
        base_xdc_path: Path | None = None,
    ) -> Path:
        """
        Write a Vivado Tcl override script.

        This is sourced AFTER the main XDC to override specific constraints.
        """
        output_path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f"# GLI-FLOW auto-generated overrides — iteration {patch.iteration}",
            f"# Source this after your main XDC file",
            "",
        ]

        for param, value in patch.changes.items():
            tcl_cmd = self._param_to_vivado_tcl(param, value)
            if tcl_cmd:
                lines.append(tcl_cmd)

        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info(f"Wrote Vivado Tcl: {output_path}")
        return output_path

    def write_sdc(
        self,
        patch: ConstraintPatch,
        output_path: Path,
    ) -> Path:
        """Write generic SDC constraint overrides."""
        output_path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f"# GLI-FLOW SDC overrides — iteration {patch.iteration}",
            "",
        ]

        for param, value in patch.changes.items():
            sdc_cmd = self._param_to_sdc(param, value)
            if sdc_cmd:
                lines.append(sdc_cmd)

        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info(f"Wrote SDC: {output_path}")
        return output_path

    def apply_to_design_config(
        self,
        patch: ConstraintPatch,
        config: Any,
    ) -> Any:
        """
        Apply patch directly to a DesignConfig object (in-memory).

        For in-memory parameter proposals and analysis-only workflows.
        """
        for param, value in patch.changes.items():
            param_lower = param.lower()

            if param_lower == "place_density":
                config.place_density = float(value)
            elif param_lower == "core_utilization":
                config.core_utilization = float(value)
            elif param_lower == "cts_buf_distance":
                config.cts_buf_distance = int(float(value))
            elif param_lower == "cts_cluster_size":
                config.cts_cluster_size = int(float(value))
            elif param_lower == "clock_period":
                config.clock_period_ps = float(value)
            elif param_lower == "setup_slack_margin":
                config.setup_slack_margin = float(value)
            elif param_lower == "hold_slack_margin":
                config.hold_slack_margin = float(value)
            elif param_lower == "max_fanout":
                config.extra_params["MAX_FANOUT"] = value
            elif param_lower == "cell_sizing":
                config.extra_params["ABC_AREA"] = "0" if value == "aggressive" else "1"
            else:
                config.extra_params[param] = value

        return config

    def _param_to_vivado_tcl(self, param: str, value: str) -> str | None:
        """Convert a parameter change to a Vivado Tcl command."""
        p = param.upper()

        if p == "CLOCK_PERIOD":
            return f"create_clock -period {value} -name sys_clk [get_ports clk]"
        elif p == "MAX_FANOUT":
            return f"set_max_fanout {value} [current_design]"
        elif p == "SETUP_SLACK_MARGIN":
            return f"set_clock_uncertainty {value} -setup [get_clocks *]"
        elif p == "HOLD_SLACK_MARGIN":
            return f"set_clock_uncertainty {value} -hold [get_clocks *]"
        elif p == "PLACE_DENSITY":
            # Map density to Vivado directive
            density = float(value)
            if density >= 0.85:
                directive = "ExtraTimingOpt"
            elif density >= 0.75:
                directive = "ExtraPostPlacementOpt"
            else:
                directive = "Default"
            return (f"# PLACE_DENSITY={value} → directive={directive}\n"
                    f"set_property STEPS.PLACE_DESIGN.ARGS.DIRECTIVE {directive} "
                    f"[get_runs impl_1]")
        else:
            return f"# Unmapped parameter: {param} = {value}"

    def _param_to_sdc(self, param: str, value: str) -> str | None:
        """Convert a parameter change to an SDC command."""
        p = param.upper()

        if p == "CLOCK_PERIOD":
            return f"create_clock -period {value} -name sys_clk [get_ports clk]"
        elif p == "MAX_FANOUT":
            return f"set_max_fanout {value} [current_design]"
        elif p == "SETUP_SLACK_MARGIN":
            return f"set_clock_uncertainty {value} -setup [all_clocks]"
        else:
            return f"# {param} = {value}  (no SDC equivalent)"

"""
Timing Agent — the specialist for setup/hold timing closure.

This agent:
  1. Reads timing reports (WNS, TNS, critical path details)
  2. Diagnoses WHY timing is failing (path structure, cell sizing, placement)
  3. Proposes config changes to fix violations
  4. Decides whether a violation is fixable at the current stage or needs escalation
"""

from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.base import BaseAgent
from src.core.config import LLMConfig
from src.core.models import (
    AgentMessage,
    DesignConfig,
    DesignResult,
    DesignTopologyCard,
    MessageType,
    TimingPath,
)

logger = logging.getLogger(__name__)


TIMING_SYSTEM_PROMPT = """You are an expert VLSI physical design timing engineer with 20 years of experience
in timing closure at advanced nodes (28nm through 3nm).

You are given:
1. A Design Topology Card describing the design's characteristics
2. Current timing results (WNS, TNS, critical paths with slack details)
3. The current PnR configuration parameters
4. Timing trajectory showing how timing evolved through PnR stages

Your job is to:
1. DIAGNOSE: Identify the root cause of timing violations. Is it:
   - Placement distance (endpoints too far apart)?
   - Cell sizing (cells too weak for the load)?
   - Clock skew (CTS imbalance)?
   - Routing detour (congestion forcing long paths)?
   - Fundamentally impossible at this clock frequency?

2. PROPOSE: Suggest specific parameter changes to the ORFS config that would
   improve timing. Be precise — don't say "increase placement density",
   say "set PLACE_DENSITY to 0.78 because the critical paths between
   the AES SubBytes and MixColumns stages need cells clustered tighter."

3. ESCALATE: If a violation cannot be fixed at the current stage, say so explicitly.
   "This -300ps violation through the SRAM read path requires the macro to be
   moved closer to the datapath — this is a floorplan problem, not a placement
   or routing problem."

4. PREDICT: Estimate what WNS you expect after your proposed changes and why.

Respond in JSON format:
{
    "diagnosis": {
        "root_cause": "string describing the primary timing failure mechanism",
        "contributing_factors": ["list of secondary factors"],
        "fixable_at_current_stage": true/false,
        "escalation_target": "floorplan/placement/cts/routing/none"
    },
    "proposals": [
        {
            "parameter": "ORFS parameter name",
            "current_value": "current setting",
            "proposed_value": "new setting",
            "rationale": "why this change helps timing"
        }
    ],
    "predicted_wns_ps": float,
    "confidence": "high/medium/low",
    "reasoning": "step-by-step reasoning for your proposals"
}
"""


class TimingAgent(BaseAgent):
    """Specialist agent for timing analysis and closure."""

    def __init__(self, llm_config: LLMConfig | None = None):
        super().__init__(name="timing_agent", llm_config=llm_config)

    def system_prompt(self) -> str:
        return TIMING_SYSTEM_PROMPT

    def analyze(self, message: AgentMessage) -> dict[str, Any]:
        """
        Analyze timing results and produce diagnosis + proposals.

        Expected payload: {
            "topology_card": DesignTopologyCard,
            "result": DesignResult,
            "config": DesignConfig,
        }
        """
        payload = message.payload
        topology: DesignTopologyCard = payload["topology_card"]
        result: DesignResult = payload["result"]
        config: DesignConfig = payload["config"]

        # Build the user prompt with all timing context
        user_prompt = self._build_prompt(topology, result, config)

        # Call LLM
        response_text = self.call_llm(self.system_prompt(), user_prompt)

        # Parse response
        try:
            cleaned = self._strip_markdown_fences(response_text)
            analysis = json.loads(cleaned)
        except json.JSONDecodeError:
            logger.warning(f"[{self.name}] Failed to parse LLM JSON, using raw text")
            analysis = {"raw_response": response_text, "parse_error": True}

        return analysis

    def propose(self, analysis: dict[str, Any], iteration: int = 0) -> AgentMessage:
        """Package timing analysis into a message for the optimizer."""
        return self.make_message(
            msg_type=MessageType.CONFIG_PROPOSAL,
            receiver="optimizer",
            payload={
                "agent": self.name,
                "analysis": analysis,
                "proposals": analysis.get("proposals", []),
                "predicted_wns_ps": analysis.get("predicted_wns_ps", 0),
                "escalation": analysis.get("diagnosis", {}).get("escalation_target", "none"),
            },
            iteration=iteration,
        )

    def _build_prompt(
        self,
        topology: DesignTopologyCard,
        result: DesignResult,
        config: DesignConfig,
    ) -> str:
        """Build the detailed user prompt for the LLM."""
        critical_paths = result.timing.critical_paths[:10]
        path_text = self._format_paths(critical_paths)
        trajectory_text = self._format_trajectory(result.timing_trajectory)

        return f"""{topology.to_prompt_text()}

=== Current Configuration ===
Strategy: {config.name} — {config.strategy_description}
Core utilization: {config.core_utilization}
Placement density: {config.place_density}
CTS buffer distance: {config.cts_buf_distance}
CTS cluster size: {config.cts_cluster_size}
Routing layers: {config.min_routing_layer} to {config.max_routing_layer}
Clock period: {config.clock_period_ps} ps

=== Timing Results ===
WNS (setup): {result.timing.wns_ps:.1f} ps ({result.timing.wns_ps/1000:.3f} ns)
TNS (setup): {result.timing.tns_ps:.1f} ps
WHS (hold):  {result.timing.whs_ps:.1f} ps
Setup violations: {result.timing.setup_violations}
Hold violations:  {result.timing.hold_violations}

=== Timing Trajectory (WNS through stages) ===
{trajectory_text}

=== Top 10 Critical Paths ===
{path_text}

=== Other Metrics ===
DRC violations: {result.routing.drc_violations}
Total power: {result.power.total_power_mw:.2f} mW
Die area: {result.area.die_area_um2:.0f} um²
Congestion: {result.routing.congestion_score:.2f}

Analyze the timing violations, diagnose root causes, and propose specific
parameter changes. If any violation requires upstream escalation, say so explicitly.
"""

    @staticmethod
    def _format_paths(paths: list[TimingPath]) -> str:
        if not paths:
            return "  No timing paths available."
        lines = []
        for i, p in enumerate(paths, 1):
            lines.append(
                f"  [{i}] {p.startpoint} → {p.endpoint}\n"
                f"      Type: {p.path_type} | Slack: {p.slack_ps:.0f} ps "
                f"({p.slack_ns:.3f} ns) | Delay: {p.path_delay_ps:.0f} ps | "
                f"Cells: {len(p.cells_on_path)}"
            )
        return "\n".join(lines)

    @staticmethod
    def _format_trajectory(trajectory: dict[str, float]) -> str:
        if not trajectory:
            return "  No trajectory data available."
        lines = []
        for stage, wns in trajectory.items():
            status = "✓ MET" if wns >= 0 else "✗ VIOLATED"
            lines.append(f"  {stage}: WNS = {wns:.0f} ps  [{status}]")
        return "\n".join(lines)

    def _stub_response(self, prompt: str) -> str:
        """Stub response for testing without LLM."""
        return json.dumps({
            "diagnosis": {
                "root_cause": "Stub: placement distance on critical path exceeds timing budget",
                "contributing_factors": ["high fanout on clock net", "suboptimal cell sizing"],
                "fixable_at_current_stage": True,
                "escalation_target": "none",
            },
            "proposals": [
                {
                    "parameter": "PLACE_DENSITY",
                    "current_value": "0.70",
                    "proposed_value": "0.78",
                    "rationale": "Stub: increase density to reduce wirelength on critical paths",
                },
                {
                    "parameter": "CTS_BUF_DISTANCE",
                    "current_value": "100",
                    "proposed_value": "60",
                    "rationale": "Stub: reduce buffer spacing to lower clock insertion delay",
                },
            ],
            "predicted_wns_ps": -50.0,
            "confidence": "medium",
            "reasoning": "Stub analysis — replace with real LLM reasoning.",
        })

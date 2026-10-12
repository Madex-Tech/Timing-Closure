"""
Holistic Review Agent — the 'experienced engineer' (Layer 5).

This agent thinks like a 20-year PD veteran doing a tapeout review.
It catches cross-domain risks that individual metric agents miss.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.base import BaseAgent
from src.core.config import LLMConfig
from src.core.models import AgentMessage, DesignResult, MessageType

logger = logging.getLogger(__name__)


REVIEWER_SYSTEM_PROMPT = """You are a 20-year veteran VLSI physical design engineer performing a pre-tapeout
review. You have seen hundreds of chips through tapeout and know where designs
fail in ways that automated metrics don't catch.

You receive:
1. The final design metrics (timing, power, area, DRC)
2. The PnR configuration that produced this design
3. The timing trajectory (how timing evolved through stages)
4. Comparison data against alternative design variants

Your job is an ADVERSARIAL review — you are trying to FIND problems, not
confirm the design is good. For each risk category below, assign a status:
  🟢 GREEN — no concern
  🟡 YELLOW — potential issue, warrants investigation
  🔴 RED — likely failure, must fix before tapeout

RISK CATEGORIES:
1. TIMING FRAGILITY — Is WNS barely passing? Will it fail with metal fill or
   process variation? Check if slack margin < 50ps.
2. HOLD VIOLATION EXPLOSION — Are there excessive hold buffers? (>5% of total
   cell count = warning). This means CTS is fundamentally wrong.
3. CLOCK POWER RATIO — Is clock network consuming >40% of total power?
   Sign of over-buffered CTS.
4. CONGESTION vs UTILIZATION MISMATCH — High utilization but low congestion
   (or vice versa) means the tool is hiding a problem.
5. DRC CLUSTERING — Are DRC violations concentrated in one region? Systemic
   problem vs random noise. >20 violations in one region = structural issue.
6. TIMING TRAJECTORY REVERSAL — Did timing get WORSE after a stage that should
   improve it? (e.g., WNS worse after CTS optimization = clock tree fighting
   placement).
7. POWER-TIMING TRADE-OFF — Did timing closure cost excessive power? Compare
   power vs. the power-optimized variant.
8. ANTENNA RISK — Long wires on lower metals without protection.
   Estimated from wire_length / via_count ratio.
9. IR DROP CORRELATION — High-toggle-rate logic placed far from power pads.
   Check if power density correlates with power mesh coverage.
10. CORNER SPREAD — If timing data across corners is available, large spread
    (>2x) between typical and worst corner = fragile design.

Respond in JSON:
{
    "overall_verdict": "PASS/CONDITIONAL_PASS/FAIL",
    "risk_assessment": [
        {
            "category": "string",
            "status": "green/yellow/red",
            "finding": "specific finding with evidence from the metrics",
            "recommendation": "what to fix or investigate"
        }
    ],
    "top_concerns": ["ranked list of the 3 biggest risks"],
    "sign_off_blockers": ["list of RED items that must be resolved"],
    "general_observations": "overall design quality assessment"
}
"""


class ReviewerAgent(BaseAgent):
    """Holistic design reviewer — the experienced engineer agent."""

    def __init__(self, llm_config: LLMConfig | None = None):
        super().__init__(name="reviewer_agent", llm_config=llm_config)

    def system_prompt(self) -> str:
        return REVIEWER_SYSTEM_PROMPT

    def analyze(self, message: AgentMessage) -> dict[str, Any]:
        """
        Perform holistic review of the final design.

        Expected payload: {
            "result": DesignResult,           # The design being reviewed
            "all_results": [DesignResult],    # All variants for comparison
        }
        """
        payload = message.payload
        result: DesignResult = payload["result"]
        all_results: list[DesignResult] = payload.get("all_results", [result])

        user_prompt = self._build_review_prompt(result, all_results)
        response_text = self.call_llm(self.system_prompt(), user_prompt)

        try:
            cleaned = self._strip_markdown_fences(response_text)
            review = json.loads(cleaned)
        except json.JSONDecodeError:
            logger.warning(f"[{self.name}] Failed to parse review JSON")
            review = {"raw_response": response_text, "parse_error": True}

        return review

    def propose(self, analysis: dict[str, Any], iteration: int = 0) -> AgentMessage:
        """Package the review report."""
        return self.make_message(
            msg_type=MessageType.REVIEW_REPORT,
            receiver="pipeline",
            payload=analysis,
            iteration=iteration,
        )

    def _build_review_prompt(
        self, result: DesignResult, all_results: list[DesignResult]
    ) -> str:
        """Build the comprehensive review prompt."""
        metrics = result.to_metrics_dict()
        trajectory = result.timing_trajectory

        # Build comparison table
        comparison_lines = []
        for r in all_results:
            m = r.to_metrics_dict()
            comparison_lines.append(
                f"  {r.config.name:25s} | WNS: {m['wns_ps']:8.0f} ps | "
                f"Power: {m['total_power_mw']:6.2f} mW | "
                f"Area: {m['die_area_um2']:10.0f} um² | "
                f"DRC: {m['drc_violations']:4.0f}"
            )
        comparison = "\n".join(comparison_lines)

        # Trajectory
        traj_lines = []
        for stage, wns in trajectory.items():
            traj_lines.append(f"  {stage}: {wns:.0f} ps")
        traj_text = "\n".join(traj_lines) if traj_lines else "  No trajectory data"

        return f"""=== DESIGN UNDER REVIEW: {result.config.name} ===

CONFIGURATION:
  Strategy: {result.config.strategy_description}
  Utilization: {result.config.core_utilization}
  Placement density: {result.config.place_density}
  CTS buffer distance: {result.config.cts_buf_distance}

METRICS:
  WNS (setup): {metrics['wns_ps']:.0f} ps
  TNS (setup): {metrics['tns_ps']:.0f} ps
  WHS (hold): {metrics['whs_ps']:.0f} ps
  Setup violations: {metrics['setup_violations']:.0f}
  Hold violations: {metrics['hold_violations']:.0f}
  Total power: {metrics['total_power_mw']:.2f} mW
  Leakage: {metrics['leakage_power_mw']:.3f} mW
  Clock power: {metrics.get('clock_power_pct', 0):.1f}%
  Die area: {metrics['die_area_um2']:.0f} um²
  Utilization: {metrics['utilization']:.2f}
  DRC violations: {metrics['drc_violations']:.0f}
  Wire length: {metrics['wire_length_um']:.0f} um
  Congestion: {metrics['congestion_score']:.2f}

TIMING TRAJECTORY:
{traj_text}

COMPARISON WITH OTHER VARIANTS:
{comparison}

Perform your adversarial 10-category risk review. Be specific — cite numbers
from the metrics above as evidence for each finding.
"""

    def _stub_response(self, prompt: str) -> str:
        """Stub review for testing."""
        return json.dumps({
            "overall_verdict": "CONDITIONAL_PASS",
            "risk_assessment": [
                {"category": "TIMING FRAGILITY", "status": "yellow",
                 "finding": "Stub: WNS margin is thin", "recommendation": "Add 50ps margin"},
                {"category": "HOLD VIOLATION EXPLOSION", "status": "green",
                 "finding": "Stub: Hold count within normal range", "recommendation": "None"},
                {"category": "CLOCK POWER RATIO", "status": "green",
                 "finding": "Stub: Clock power at 28%", "recommendation": "None"},
            ],
            "top_concerns": ["Timing fragility at worst corner"],
            "sign_off_blockers": [],
            "general_observations": "Stub review — connect LLM for real analysis.",
        })

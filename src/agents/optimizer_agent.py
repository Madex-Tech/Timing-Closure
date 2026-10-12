"""
Optimizer Agent — the 'Big Brain' (Layer 4).

Takes evaluation results from ALL parallel runs, identifies Pareto-optimal
designs, and performs intelligent recombination to produce the next iteration's
configs.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.base import BaseAgent
from src.core.config import LLMConfig
from src.core.models import AgentMessage, DesignConfig, DesignResult, MessageType

logger = logging.getLogger(__name__)


OPTIMIZER_SYSTEM_PROMPT = """You are an optimization strategist for VLSI physical design. You see the complete
results from multiple parallel PnR runs, each with a different design strategy.

Your job is INTELLIGENT RECOMBINATION — not just picking the best run, but
understanding WHY each run succeeded or failed on each metric, and combining
the winning strategies into a new design.

CRITICAL RULE: Parameters are interdependent. You cannot simply take placement
density from run A and CTS settings from run B without reasoning about whether
they're compatible. For example:
- High placement density + small CTS buffer distance = congestion
- Low utilization + aggressive routing = wasted area
- Tight timing margin + minimal buffers = hold violations after fill

You receive:
1. Results from all runs (metrics + configs)
2. Pareto front analysis (which runs are non-dominated)
3. Per-metric breakdown of which run won on which metric

Respond in JSON:
{
    "analysis": {
        "pareto_front_runs": ["list of non-dominated run names"],
        "metric_winners": {
            "wns": "run_name that had best WNS",
            "power": "run_name that had best power",
            "area": "run_name that had best area"
        },
        "key_insights": ["what worked and why, what failed and why"]
    },
    "recombined_configs": [
        {
            "name": "string",
            "description": "why this combination should work",
            "source_runs": {"placement_from": "run_A", "cts_from": "run_B", ...},
            "config": { ... full ORFS config ... },
            "predicted_improvement": "what metrics should improve and by how much"
        }
    ]
}
"""


class OptimizerAgent(BaseAgent):
    """Cross-design optimizer that recombines the best traits."""

    def __init__(self, llm_config: LLMConfig | None = None):
        super().__init__(name="optimizer_agent", llm_config=llm_config)

    def system_prompt(self) -> str:
        return OPTIMIZER_SYSTEM_PROMPT

    def analyze(self, message: AgentMessage) -> dict[str, Any]:
        """
        Analyze all run results and produce recombined configs.

        Expected payload: {
            "results": [DesignResult, ...],
            "pareto_front": [run_id, ...],
        }
        """
        results: list[DesignResult] = message.payload["results"]
        pareto_ids: list[str] = message.payload.get("pareto_front", [])

        user_prompt = self._build_prompt(results, pareto_ids)
        response_text = self.call_llm(self.system_prompt(), user_prompt)

        try:
            cleaned = self._strip_markdown_fences(response_text)
            analysis = json.loads(cleaned)
        except json.JSONDecodeError:
            logger.warning(f"[{self.name}] Failed to parse optimizer JSON")
            analysis = {"raw_response": response_text, "parse_error": True}

        return analysis

    def propose(self, analysis: dict[str, Any], iteration: int = 0) -> AgentMessage:
        """Package recombined configs for the next iteration."""
        recombined = analysis.get("recombined_configs", [])

        configs = []
        for rc in recombined:
            cfg = rc.get("config", {})
            configs.append(DesignConfig(
                name=rc.get("name", "recombined"),
                strategy_description=rc.get("description", ""),
                core_utilization=cfg.get("core_utilization", 0.55),
                core_aspect_ratio=cfg.get("core_aspect_ratio", 1.0),
                place_density=cfg.get("place_density", 0.70),
                place_density_lb_addon=cfg.get("place_density_lb_addon", 0.05),
                cts_buf_distance=cfg.get("cts_buf_distance", 100),
                cts_cluster_size=cfg.get("cts_cluster_size", 30),
                cts_cluster_diameter=cfg.get("cts_cluster_diameter", 100),
                min_routing_layer=cfg.get("min_routing_layer", "met1"),
                max_routing_layer=cfg.get("max_routing_layer", "met5"),
                routing_layer_adjustment=cfg.get("routing_layer_adjustment", 0.5),
                setup_slack_margin=cfg.get("setup_slack_margin", 0.0),
                hold_slack_margin=cfg.get("hold_slack_margin", 0.0),
            ))

        return self.make_message(
            msg_type=MessageType.CONFIG_PROPOSAL,
            receiver="pipeline",
            payload={"configs": configs, "analysis": analysis.get("analysis", {})},
            iteration=iteration,
        )

    def _build_prompt(self, results: list[DesignResult], pareto_ids: list[str]) -> str:
        """Build comparison prompt for the optimizer."""
        run_details = []
        for r in results:
            m = r.to_metrics_dict()
            on_pareto = "✓ PARETO" if r.run_id in pareto_ids else ""
            run_details.append(f"""
--- Run: {r.config.name} {on_pareto} ---
Strategy: {r.config.strategy_description}
Config: util={r.config.core_utilization}, density={r.config.place_density}, \
cts_buf={r.config.cts_buf_distance}, cluster={r.config.cts_cluster_size}
Results: WNS={m['wns_ps']:.0f}ps, Power={m['total_power_mw']:.2f}mW, \
Area={m['die_area_um2']:.0f}um², DRC={m['drc_violations']:.0f}, \
Congestion={m['congestion_score']:.2f}
""")

        return f"""=== OPTIMIZATION ROUND ===
{len(results)} design variants evaluated.
Pareto front: {', '.join(pareto_ids) if pareto_ids else 'Not computed'}

{''.join(run_details)}

Analyze why each run succeeded or failed on each metric.
Then produce 2-3 recombined configs that take the best traits from the winners
while respecting parameter interdependencies.
"""

    def _stub_response(self, prompt: str) -> str:
        return json.dumps({
            "analysis": {
                "pareto_front_runs": ["timing_aggressive", "power_optimized"],
                "metric_winners": {"wns": "timing_aggressive", "power": "power_optimized", "area": "area_compact"},
                "key_insights": ["Stub: timing and power are the primary trade-off axis"],
            },
            "recombined_configs": [{
                "name": "balanced_recombined",
                "description": "Stub: combines timing placement with power CTS",
                "source_runs": {"placement_from": "timing_aggressive", "cts_from": "power_optimized"},
                "config": {
                    "core_utilization": 0.50, "core_aspect_ratio": 1.0,
                    "place_density": 0.78, "place_density_lb_addon": 0.05,
                    "cts_buf_distance": 100, "cts_cluster_size": 35,
                    "cts_cluster_diameter": 120, "min_routing_layer": "met1",
                    "max_routing_layer": "met5", "routing_layer_adjustment": 0.45,
                    "setup_slack_margin": 50, "hold_slack_margin": 20,
                },
                "predicted_improvement": "Stub: WNS ~-50ps with 10% less power",
            }],
        })

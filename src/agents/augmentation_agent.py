"""
Design Augmentation Agent — generates structurally different design variants.

This is Layer 1 of the system. Given a Design Topology Card, it produces
N fundamentally different PnR strategies — not parameter sweeps, but
distinct design philosophies.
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
    DesignTopologyCard,
    MessageType,
)

logger = logging.getLogger(__name__)


AUGMENTATION_SYSTEM_PROMPT = """You are a senior VLSI physical design architect. Given a design's topology
(cell count, timing constraints, connectivity, clock structure), you generate
FUNDAMENTALLY DIFFERENT physical design strategies.

Each strategy should represent a distinct engineering philosophy, not just
small parameter tweaks. Think of them as different engineers approaching
the same design with different priorities:

Examples of genuinely different strategies:
- "Timing-first": Cluster critical paths aggressively, sacrifice area
- "Power-optimized": Low utilization, minimal buffers, let timing close with margin
- "Area-compact": Push utilization high, optimize routing resources
- "Congestion-aware": Leave whitespace in predicted hotspots, spread cells
- "Clock-balanced": Prioritize CTS quality, accept suboptimal placement

For each strategy, produce a complete ORFS configuration with specific values
(not ranges). Every parameter must be a concrete number.

Respond in JSON format:
{
    "strategies": [
        {
            "name": "strategy_name",
            "description": "One paragraph explaining the philosophy and WHY these parameters",
            "config": {
                "core_utilization": float (0.3-0.9),
                "core_aspect_ratio": float (0.5-2.0),
                "place_density": float (0.5-0.95),
                "place_density_lb_addon": float (0.01-0.2),
                "cts_buf_distance": int (30-200),
                "cts_cluster_size": int (10-100),
                "cts_cluster_diameter": int (50-300),
                "min_routing_layer": "met1" or "met2",
                "max_routing_layer": "met4" or "met5",
                "routing_layer_adjustment": float (0.2-0.8),
                "setup_slack_margin": float (0-200, in ps),
                "hold_slack_margin": float (0-100, in ps)
            },
            "expected_tradeoffs": {
                "timing": "better/neutral/worse",
                "power": "better/neutral/worse",
                "area": "better/neutral/worse",
                "congestion": "better/neutral/worse"
            }
        }
    ]
}
"""


class AugmentationAgent(BaseAgent):
    """Generates diverse design variant strategies."""

    def __init__(self, num_variants: int = 5, llm_config: LLMConfig | None = None):
        super().__init__(name="augmentation_agent", llm_config=llm_config)
        self.num_variants = num_variants

    def system_prompt(self) -> str:
        return AUGMENTATION_SYSTEM_PROMPT

    def analyze(self, message: AgentMessage) -> list[DesignConfig]:
        """
        Generate N design variant configs from a topology card.

        Expected payload: {"topology_card": DesignTopologyCard}
        """
        topology: DesignTopologyCard = message.payload["topology_card"]

        user_prompt = f"""{topology.to_prompt_text()}

Generate exactly {self.num_variants} fundamentally different design strategies
for this design. Each strategy should be a distinct engineering philosophy
with concrete ORFS parameter values.

The clock period is {topology.clock_period_ps:.0f} ps.
The design has {topology.cell_count:,} cells and {topology.macro_count} macros.
"""

        response_text = self.call_llm(self.system_prompt(), user_prompt)

        try:
            cleaned = self._strip_markdown_fences(response_text)
            data = json.loads(cleaned)
            strategies = data.get("strategies", [])
        except json.JSONDecodeError:
            logger.warning(f"[{self.name}] Failed to parse LLM JSON: {response_text[:200]}")
            strategies = []

        # Convert to DesignConfig objects
        configs = []
        for s in strategies:
            cfg = s.get("config", {})
            configs.append(DesignConfig(
                name=s.get("name", "unnamed"),
                strategy_description=s.get("description", ""),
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
                clock_period_ps=topology.clock_period_ps,
            ))

        return configs

    def propose(self, analysis: list[DesignConfig], iteration: int = 0) -> AgentMessage:
        """Send generated configs to the pipeline."""
        return self.make_message(
            msg_type=MessageType.CONFIG_PROPOSAL,
            receiver="pipeline",
            payload={"configs": analysis, "count": len(analysis)},
            iteration=iteration,
        )

    def _stub_response(self, prompt: str) -> str:
        """Stub: generate 3 canned strategies for testing."""
        return json.dumps({"strategies": [
            {
                "name": "timing_aggressive",
                "description": "Front-load timing closure by clustering critical paths and using wide clock buffers.",
                "config": {
                    "core_utilization": 0.50, "core_aspect_ratio": 1.0,
                    "place_density": 0.82, "place_density_lb_addon": 0.05,
                    "cts_buf_distance": 50, "cts_cluster_size": 20,
                    "cts_cluster_diameter": 80, "min_routing_layer": "met1",
                    "max_routing_layer": "met5", "routing_layer_adjustment": 0.4,
                    "setup_slack_margin": 100, "hold_slack_margin": 50,
                },
                "expected_tradeoffs": {"timing": "better", "power": "worse", "area": "worse", "congestion": "neutral"},
            },
            {
                "name": "power_optimized",
                "description": "Minimize power by using low utilization and minimal buffering.",
                "config": {
                    "core_utilization": 0.40, "core_aspect_ratio": 1.0,
                    "place_density": 0.60, "place_density_lb_addon": 0.10,
                    "cts_buf_distance": 150, "cts_cluster_size": 50,
                    "cts_cluster_diameter": 200, "min_routing_layer": "met1",
                    "max_routing_layer": "met5", "routing_layer_adjustment": 0.5,
                    "setup_slack_margin": 0, "hold_slack_margin": 0,
                },
                "expected_tradeoffs": {"timing": "neutral", "power": "better", "area": "worse", "congestion": "better"},
            },
            {
                "name": "area_compact",
                "description": "Push utilization high for smallest die size.",
                "config": {
                    "core_utilization": 0.75, "core_aspect_ratio": 1.0,
                    "place_density": 0.88, "place_density_lb_addon": 0.02,
                    "cts_buf_distance": 80, "cts_cluster_size": 40,
                    "cts_cluster_diameter": 120, "min_routing_layer": "met1",
                    "max_routing_layer": "met5", "routing_layer_adjustment": 0.6,
                    "setup_slack_margin": 0, "hold_slack_margin": 0,
                },
                "expected_tradeoffs": {"timing": "worse", "power": "neutral", "area": "better", "congestion": "worse"},
            },
        ]})

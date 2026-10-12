"""
Grounded Optimizer — LLM proposes fixes based on CCR's diagnosis.

The LLM NEVER:
  - Sees raw timing report text
  - Alters the causal ranking
  - Invents root causes

The LLM ALWAYS:
  - Receives CCR's scored, ranked CausalEdges
  - Maps causes to actionable parameter changes
  - Explains its reasoning in terms of CCR evidence
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from src.ccr.resolver import CCRResult, CausalEdge
from src.core.llm_client import (
    LLMCaller, LLMEndpoint, AICREDITS_OPTIMIZER,
    create_llm_caller, create_best_available_caller, strip_markdown_fences,
)

logger = logging.getLogger(__name__)


OPTIMIZER_SYSTEM_PROMPT = """You are a senior VLSI physical design optimization engine.

You receive a DETERMINISTIC DIAGNOSIS from the Constraint Causality Resolver (CCR).
The diagnosis contains:
  - Ranked root causes with 4-component scores (proximity, magnitude, breadth, precedent)
  - Evidence trails for each cause
  - Diff events showing exactly what changed between runs

YOUR RULES:
1. You CANNOT dispute the causal ranking. CCR's scores are ground truth.
2. Every fix you propose MUST reference a specific CausalEdge by rank number.
3. You MUST explain how your proposed parameter change addresses the identified cause.
4. If the top cause is a constraint issue, recommend constraint changes, not placement hacks.
5. If multiple causes share a common upstream (e.g., same high-fanout net), address the root.

Respond in JSON:
{
    "assessment": "One paragraph: what CCR tells us about this design's timing story",
    "fixes": [
        {
            "target_cause_rank": 1,
            "parameter": "ORFS/Vivado parameter name",
            "current_value": "string",
            "proposed_value": "string",
            "rationale": "How this addresses CCR cause #N's evidence",
            "expected_improvement_ns": float,
            "confidence": "high/medium/low"
        }
    ],
    "hold_steady": [
        {"parameter": "name", "reason": "Why not to change this"}
    ],
    "escalations": [
        "Issues CCR identified that cannot be fixed at PD stage"
    ],
    "prediction": {
        "expected_wns_ns": float,
        "reasoning": "Based on CCR scores and proposed fixes"
    }
}
"""


@dataclass
class FixProposal:
    """A single proposed parameter change, traceable to a CCR cause."""
    target_cause_rank: int
    parameter: str
    current_value: str
    proposed_value: str
    rationale: str
    expected_improvement_ns: float = 0.0
    confidence: str = "medium"

    # Back-reference to the CCR edge that motivated this fix
    causal_edge: CausalEdge | None = None


@dataclass
class OptimizationPlan:
    """Complete optimization plan grounded in CCR diagnosis."""
    assessment: str = ""
    fixes: list[FixProposal] = field(default_factory=list)
    hold_steady: list[dict[str, str]] = field(default_factory=list)
    escalations: list[str] = field(default_factory=list)
    predicted_wns_ns: float = 0.0
    prediction_reasoning: str = ""

    # Source diagnosis
    ccr_result: CCRResult | None = None
    inference_source: str = "deterministic"
    inference_provider: str = ""

    def to_config_changes(self) -> dict[str, str]:
        """Extract parameter→value map for applying fixes."""
        return {f.parameter: f.proposed_value for f in self.fixes}

    def to_dict(self) -> dict[str, Any]:
        """Return the user-facing plan without serializing the CCR object graph."""
        return {
            "summary": self.assessment or self.prediction_reasoning,
            "constraint_changes": [
                {
                    "parameter": fix.parameter,
                    "current": fix.current_value,
                    "proposed": fix.proposed_value,
                    "category": "physical implementation",
                    "rationale": fix.rationale,
                    "confidence": fix.confidence,
                }
                for fix in self.fixes
            ],
            "risk_assessment": "; ".join(self.escalations),
            "predicted_wns_ns": self.predicted_wns_ns,
            "inference_source": self.inference_source,
            "inference_provider": self.inference_provider,
        }


class GroundedOptimizer:
    """
    LLM-powered optimizer that only operates on CCR output.

    The key architectural constraint: the LLM never sees raw reports.
    It receives CCR's scored diagnosis and proposes actionable fixes.
    """

    def __init__(
        self,
        llm_call_fn: LLMCaller | None = None,
        endpoint: LLMEndpoint | None = None,
        auto_discover: bool = True,
    ):
        """
        Args:
            llm_call_fn: Explicit callable(system_prompt, user_prompt) -> str.
            endpoint: Explicit LLMEndpoint to use.
            auto_discover: If True and no llm_call_fn/endpoint given,
                           try to find an available API key automatically.
        """
        self._endpoint_info: str = "deterministic fallback"

        if llm_call_fn:
            self._llm_call = llm_call_fn
            caller_endpoint = getattr(llm_call_fn, "endpoint", None)
            self._endpoint_info = (
                f"{caller_endpoint.provider}/{caller_endpoint.model}"
                if caller_endpoint else "custom caller"
            )
        elif endpoint:
            self._llm_call = create_llm_caller(endpoint)
            self._endpoint_info = f"{endpoint.provider}/{endpoint.model}"
        elif auto_discover:
            caller, ep = create_best_available_caller()
            self._llm_call = caller
            if ep:
                self._endpoint_info = f"{ep.provider}/{ep.model}"
        else:
            self._llm_call = None

        logger.info(f"[GroundedOptimizer] Using: {self._endpoint_info}")

    def optimize(
        self,
        ccr_result: CCRResult,
        current_config: dict[str, Any] | None = None,
        iteration: int = 0,
        memory_context: str = "",
    ) -> OptimizationPlan:
        """
        Generate an optimization plan grounded in CCR's diagnosis.

        Args:
            ccr_result: The CCR diagnosis (ranked causes + evidence)
            current_config: Current design parameters
            iteration: Which iteration we're on
            memory_context: Previous attempts summary from Failure Atlas
        """
        # Build prompt from CCR output — NOT from raw reports
        prompt = self._build_prompt(ccr_result, current_config, iteration, memory_context)

        inference_source = "deterministic"
        if self._llm_call:
            try:
                response = self._llm_call(OPTIMIZER_SYSTEM_PROMPT, prompt)
                cleaned = strip_markdown_fences(response)
                raw = json.loads(cleaned)
                inference_source = "llm"
                logger.info(f"[GroundedOptimizer] LLM proposed {len(raw.get('fixes', []))} fixes")
            except Exception as e:
                logger.warning(f"LLM optimization failed: {e}, using deterministic fallback")
                raw = self._deterministic_fallback(ccr_result)
                inference_source = "deterministic_fallback"
        else:
            raw = self._deterministic_fallback(ccr_result)

        plan = self._parse_plan(raw, ccr_result)
        plan.inference_source = inference_source
        plan.inference_provider = self._endpoint_info if inference_source != "deterministic" else ""
        return plan

    def _build_prompt(
        self,
        ccr_result: CCRResult,
        current_config: dict[str, Any] | None,
        iteration: int,
        memory_context: str,
    ) -> str:
        """Build prompt from CCR's diagnosis text — the ONLY data the LLM sees."""
        sections = [
            f"=== Iteration {iteration + 1} ===",
            "",
            ccr_result.to_diagnosis_text(),
        ]

        if current_config:
            sections.append("\n=== Current Configuration ===")
            for k, v in current_config.items():
                sections.append(f"  {k}: {v}")

        if memory_context:
            sections.append(f"\n=== History ===\n{memory_context}")

        sections.append(
            "\nPropose fixes grounded in the CCR diagnosis above. "
            "Reference cause ranks explicitly."
        )

        return "\n".join(sections)

    def _deterministic_fallback(self, ccr_result: CCRResult) -> dict:
        """
        When LLM is unavailable, map CCR causes to fixes deterministically.

        This is the zero-ML fallback — purely rule-based.
        """
        fixes = []
        escalations = []

        top_causes = ccr_result.get_top_causes(5)

        for edge in top_causes:
            evt = edge.diff_event
            evt_type = evt.event_type.value

            if "placement" in evt_type:
                fixes.append({
                    "target_cause_rank": edge.rank,
                    "parameter": "PLACE_DENSITY",
                    "current_value": "auto",
                    "proposed_value": "0.80",
                    "rationale": (
                        f"CCR #{edge.rank} (score={edge.total_score:.3f}): "
                        f"{evt.description}. Increasing placement density "
                        f"to reduce wire lengths."
                    ),
                    "expected_improvement_ns": edge.diff_event.magnitude * 0.001,
                    "confidence": "medium",
                })

            elif "fanout" in evt_type:
                fixes.append({
                    "target_cause_rank": edge.rank,
                    "parameter": "MAX_FANOUT",
                    "current_value": "auto",
                    "proposed_value": str(min(
                        evt.properties_after.get("fanout", 100) // 2, 50
                    )),
                    "rationale": (
                        f"CCR #{edge.rank} (score={edge.total_score:.3f}): "
                        f"{evt.description}. Limiting fanout to force buffer insertion."
                    ),
                    "expected_improvement_ns": 0.1,
                    "confidence": "medium",
                })

            elif "constraint" in evt_type:
                escalations.append(
                    f"CCR #{edge.rank}: {evt.description} — "
                    f"requires SDC constraint review"
                )

            elif "cell_type" in evt_type:
                fixes.append({
                    "target_cause_rank": edge.rank,
                    "parameter": "CELL_SIZING",
                    "current_value": "auto",
                    "proposed_value": "aggressive",
                    "rationale": (
                        f"CCR #{edge.rank} (score={edge.total_score:.3f}): "
                        f"{evt.description}. Cell type change degraded timing — "
                        f"enable aggressive sizing to compensate."
                    ),
                    "expected_improvement_ns": 0.15,
                    "confidence": "low",
                })

        top = top_causes[0] if top_causes else None
        expected_wns = 0.0
        if top and ccr_result.diff:
            degraded = ccr_result.diff.get_events_by_type(
                __import__("src.seg.diff", fromlist=["DiffEventType"]).DiffEventType.TIMING_DEGRADED
            )
            if degraded:
                worst = max(d.magnitude for d in degraded)
                expected_improvement = sum(f.get("expected_improvement_ns", 0) for f in fixes)
                expected_wns = -(worst - expected_improvement)

        return {
            "assessment": (
                f"Deterministic fallback: CCR identified {len(top_causes)} potential causes. "
                f"Top cause: {top.diff_event.description if top else 'none'} "
                f"(score={top.total_score:.3f})" if top else "No causes identified."
            ),
            "fixes": fixes[:3],  # Cap at 3 fixes
            "hold_steady": [],
            "escalations": escalations,
            "prediction": {
                "expected_wns_ns": expected_wns,
                "reasoning": "Deterministic estimate from CCR magnitudes",
            },
        }

    def _parse_plan(self, raw: dict, ccr_result: CCRResult) -> OptimizationPlan:
        """Parse LLM/fallback response into an OptimizationPlan."""
        plan = OptimizationPlan(
            assessment=raw.get("assessment", ""),
            ccr_result=ccr_result,
        )

        # Parse fixes
        for fix_data in raw.get("fixes", []):
            if not isinstance(fix_data, dict):
                continue
            rank = fix_data.get("target_cause_rank", 0)

            # Link back to the CCR edge
            matching_edge = None
            for edge in ccr_result.causal_edges:
                if edge.rank == rank:
                    matching_edge = edge
                    break

            plan.fixes.append(FixProposal(
                target_cause_rank=rank,
                parameter=fix_data.get("parameter", ""),
                current_value=fix_data.get("current_value", ""),
                proposed_value=fix_data.get("proposed_value", ""),
                rationale=fix_data.get("rationale", ""),
                expected_improvement_ns=fix_data.get("expected_improvement_ns", 0),
                confidence=fix_data.get("confidence", "low"),
                causal_edge=matching_edge,
            ))

        plan.hold_steady = raw.get("hold_steady", [])
        plan.escalations = raw.get("escalations", [])

        pred = raw.get("prediction", {})
        if isinstance(pred, dict):
            plan.predicted_wns_ns = pred.get("expected_wns_ns", 0)
            plan.prediction_reasoning = pred.get("reasoning", "")

        return plan

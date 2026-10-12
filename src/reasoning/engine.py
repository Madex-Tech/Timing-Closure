"""
Holistic Reasoning Engine — the brain that thinks like a 20-year PD veteran.

This is NOT a single LLM call. It's a multi-step reasoning loop:

  1. PARSE: Extract structured data from timing reports
  2. CLASSIFY: Identify root cause of each failing path
  3. CORRELATE: Find patterns across failing paths (shared nets? shared region?)
  4. REMEMBER: Check what was tried before and what happened
  5. REASON: Ask LLM to synthesize diagnosis with full context
  6. PROPOSE: Generate targeted surgical fixes (not blind parameter sweeps)
  7. PREDICT: Estimate outcome and track prediction accuracy
  8. RECORD: Update memory with what was decided and why

The key difference from a simple "feed WNS to LLM" approach:
  - The model gets PATH-LEVEL structure, not just a number
  - Root cause classification happens BEFORE the LLM sees data
  - Memory prevents repeating failed approaches
  - Predictions are tracked for calibration
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from src.core.models import (
    DesignConfig,
    DesignResult,
    DesignTopologyCard,
    TimingPath,
)
from src.parsers.vivado_timing import (
    TimingPathDetail,
    TimingSummary,
    load_and_parse_report,
)
from src.reasoning.memory import ActionOutcome, IterationMemory, TriedAction
from src.reasoning.root_cause import (
    RootCauseAnalysis,
    RootCauseType,
    Severity,
    classify_from_path_metrics,
)

logger = logging.getLogger(__name__)


@dataclass
class PathDiagnosis:
    """Diagnosis of a single failing timing path."""
    path_key: str               # "source→destination"
    slack_ns: float
    root_cause: RootCauseAnalysis
    raw_path: TimingPathDetail | TimingPath | None = None


@dataclass
class DesignDiagnosis:
    """Complete diagnosis of a design's timing health."""
    wns_ns: float
    tns_ns: float
    failing_path_count: int
    path_diagnoses: list[PathDiagnosis] = field(default_factory=list)
    dominant_cause: RootCauseType = RootCauseType.UNKNOWN
    cross_path_patterns: list[str] = field(default_factory=list)
    overall_severity: Severity = Severity.MODERATE

    def to_prompt_text(self) -> str:
        """Format full diagnosis for LLM consumption."""
        lines = [
            f"=== DESIGN DIAGNOSIS ===",
            f"WNS: {self.wns_ns:.3f}ns | TNS: {self.tns_ns:.3f}ns | "
            f"Failing paths: {self.failing_path_count}",
            f"Dominant cause: {self.dominant_cause.value} | "
            f"Overall severity: {self.overall_severity.value}",
        ]

        if self.cross_path_patterns:
            lines.append(f"\nCROSS-PATH PATTERNS:")
            for p in self.cross_path_patterns:
                lines.append(f"  • {p}")

        lines.append(f"\nPATH-LEVEL DIAGNOSES (worst first):")
        for pd in self.path_diagnoses[:10]:
            lines.append(f"\n  PATH: {pd.path_key}")
            lines.append(f"  Slack: {pd.slack_ns:.3f}ns")
            lines.append(f"  {pd.root_cause.to_prompt_text()}")

        return "\n".join(lines)


REASONING_SYSTEM_PROMPT = """You are a senior VLSI physical design engineer with 20 years of timing closure experience.

You are given a STRUCTURED DIAGNOSIS of a design's timing problems. This is NOT raw data —
it has already been classified, correlated, and compared against previous attempts.

Your job is to THINK HOLISTICALLY:

1. Look at the PATTERN across failing paths, not individual paths in isolation.
   - Are multiple paths failing through the same net? → That net is the root problem.
   - Are failures clustered in one physical region? → Placement issue.
   - Are all failures route-dominated? → Density/utilization needs adjustment.

2. Consider the HISTORY of what was tried.
   - If increasing density already failed, don't suggest it again.
   - If a path is STUCK (not improving), it needs a different approach.
   - If a path is DEGRADING, something we did made it worse — revert or compensate.

3. Make SURGICAL fixes, not shotgun changes.
   - Don't change 5 parameters at once — change the ONE most likely to help.
   - Predict the specific effect: "This should improve WNS by ~500ps because..."
   - If you're not confident, say so — better to flag uncertainty than fake confidence.

4. Know when to ESCALATE.
   - If a path has 30+ logic levels and the clock period is tight, no placement fix will help.
   - If a path goes through a macro boundary, it's a floorplan problem.
   - Don't waste iterations on paths that need RTL changes.

Respond in JSON:
{
    "holistic_assessment": "One paragraph: what is the fundamental timing story of this design?",
    "primary_fix": {
        "parameter": "ORFS parameter name",
        "current_value": "string",
        "proposed_value": "string",
        "rationale": "Detailed reasoning tied to specific paths and evidence",
        "expected_wns_improvement_ns": float,
        "confidence": "high/medium/low"
    },
    "secondary_fixes": [
        // Same format, for changes that support the primary fix
    ],
    "do_not_change": [
        // Parameters that should stay as-is, and why
    ],
    "escalations": [
        // Paths or issues that cannot be fixed at this stage
    ],
    "predictions": {
        "expected_wns_ns": float,
        "expected_tns_ns": float,
        "reasoning": "Why you expect this outcome"
    },
    "insights": [
        // New things learned about this design that should be remembered
    ]
}
"""


class ReasoningEngine:
    """
    The holistic reasoning engine.

    Orchestrates: parse → classify → correlate → remember → reason → propose → record
    """

    def __init__(self, llm_call_fn=None):
        """
        Args:
            llm_call_fn: A callable(system_prompt, user_prompt) -> str
                         If None, returns stub responses.
        """
        self.memory = IterationMemory()
        self._llm_call = llm_call_fn
        self._prediction_history: list[dict] = []

    @staticmethod
    def _strip_markdown_fences(text: str) -> str:
        """Strip markdown code fences from LLM responses."""
        match = re.search(r'```(?:json)?\s*\n?(.*?)```', text, re.DOTALL)
        if match:
            return match.group(1).strip()
        return text.strip()

    # ------------------------------------------------------------------
    # Main reasoning loop
    # ------------------------------------------------------------------

    def reason(
        self,
        topology: DesignTopologyCard,
        result: DesignResult,
        config: DesignConfig,
        iteration: int,
        vivado_report_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Execute the full reasoning loop.

        Returns the LLM's structured analysis augmented with
        root cause classification and memory context.
        """
        logger.info(f"[ReasoningEngine] Starting reasoning loop, iteration {iteration}")

        # --- Step 1: Parse timing data ---
        parsed_paths = self._parse_timing_data(result, vivado_report_paths)
        logger.info(f"  Parsed {len(parsed_paths)} timing paths")

        # --- Step 2: Classify root causes ---
        diagnosis = self._diagnose_paths(parsed_paths, result)
        logger.info(f"  Dominant cause: {diagnosis.dominant_cause.value}")

        # --- Step 3: Cross-path correlation ---
        diagnosis.cross_path_patterns = self._find_cross_path_patterns(parsed_paths)

        # --- Step 4: Update path histories in memory ---
        for pd in diagnosis.path_diagnoses:
            self.memory.record_path_slack(iteration, pd.path_key, pd.slack_ns * 1000)

        # --- Step 5: Build full context prompt ---
        prompt = self._build_reasoning_prompt(topology, config, diagnosis, iteration)

        # --- Step 6: Call LLM for holistic reasoning ---
        if self._llm_call:
            response_text = self._llm_call(REASONING_SYSTEM_PROMPT, prompt)
        else:
            response_text = self._stub_reasoning_response(diagnosis)

        try:
            cleaned = self._strip_markdown_fences(response_text)
            analysis = json.loads(cleaned)
        except json.JSONDecodeError:
            logger.warning("Failed to parse LLM JSON — using raw text")
            analysis = {"raw_response": response_text, "parse_error": True}

        # --- Step 7: Record actions and predictions ---
        self._record_proposed_actions(analysis, config, iteration)
        self._record_prediction(analysis, iteration)

        # --- Step 8: Record insights ---
        for insight in analysis.get("insights", []):
            if isinstance(insight, str):
                self.memory.record_insight(insight, "timing", 0.7, iteration)

        # --- Step 9: Record iteration summary ---
        self.memory.record_iteration_summary(iteration, {
            "best_wns_ps": result.timing.wns_ps,
            "num_runs": 1,
            "pareto_size": 1,
            "dominant_cause": diagnosis.dominant_cause.value,
            "overall_severity": diagnosis.overall_severity.value,
            "num_failing_paths": diagnosis.failing_path_count,
        })

        # Augment the analysis with our structured data
        analysis["_diagnosis"] = {
            "dominant_cause": diagnosis.dominant_cause.value,
            "overall_severity": diagnosis.overall_severity.value,
            "failing_path_count": diagnosis.failing_path_count,
            "path_diagnoses": [
                {
                    "path_key": pd.path_key,
                    "slack_ns": pd.slack_ns,
                    "root_cause": pd.root_cause.primary_cause.value,
                    "severity": pd.root_cause.severity.value,
                    "confidence": pd.root_cause.confidence,
                }
                for pd in diagnosis.path_diagnoses[:10]
            ],
            "cross_path_patterns": diagnosis.cross_path_patterns,
        }
        analysis["_memory_snapshot"] = self.memory.to_dict()

        logger.info(f"[ReasoningEngine] Reasoning complete")
        return analysis

    # ------------------------------------------------------------------
    # Step implementations
    # ------------------------------------------------------------------

    def _parse_timing_data(
        self,
        result: DesignResult,
        vivado_report_paths: list[str] | None,
    ) -> list[TimingPathDetail | TimingPath]:
        """Parse timing paths from either Vivado reports or DesignResult."""
        all_paths = []

        # Parse Vivado reports if provided
        if vivado_report_paths:
            for rpt_path in vivado_report_paths:
                try:
                    parsed = load_and_parse_report(rpt_path)
                    if "paths" in parsed:
                        all_paths.extend(parsed["paths"])
                except Exception as e:
                    logger.warning(f"Failed to parse {rpt_path}: {e}")

        # Also include paths from DesignResult
        if result.timing.critical_paths:
            all_paths.extend(result.timing.critical_paths)

        return all_paths

    def _diagnose_paths(
        self,
        paths: list,
        result: DesignResult,
    ) -> DesignDiagnosis:
        """Classify root cause for each failing path."""
        path_diagnoses = []
        cause_counts: dict[RootCauseType, int] = {}

        for p in paths:
            # Skip paths that meet timing
            if isinstance(p, TimingPathDetail):
                if p.slack_ns >= 0:
                    continue
                path_key = f"{p.source}→{p.destination}"
                rca = classify_from_path_metrics(
                    slack_ns=p.slack_ns,
                    data_path_delay_ns=p.data_path_delay_ns,
                    route_pct=p.route_pct,
                    logic_pct=p.logic_pct,
                    logic_levels=p.logic_levels,
                    clock_period_ns=p.requirement_ns,
                    max_fanout=p.max_net_fanout,
                    placement_span_x=p.placement_span_x,
                    placement_span_y=p.placement_span_y,
                    high_fanout_count=len(p.high_fanout_nets),
                    clock_skew_ns=p.clock_skew_ns,
                    cell_type_counts=p.cell_type_counts,
                )
                path_diagnoses.append(PathDiagnosis(
                    path_key=path_key,
                    slack_ns=p.slack_ns,
                    root_cause=rca,
                    raw_path=p,
                ))
            elif isinstance(p, TimingPath):
                if p.slack_ps >= 0:
                    continue
                path_key = f"{p.startpoint}→{p.endpoint}"
                # Limited classification from TimingPath (less detail)
                rca = classify_from_path_metrics(
                    slack_ns=p.slack_ps / 1000,
                    data_path_delay_ns=p.path_delay_ps / 1000,
                    route_pct=50.0,  # Unknown
                    logic_pct=50.0,
                    logic_levels=len(p.cells_on_path),
                    clock_period_ns=p.clock_period_ps / 1000,
                    max_fanout=0,
                    placement_span_x=0,
                    placement_span_y=0,
                    high_fanout_count=0,
                )
                path_diagnoses.append(PathDiagnosis(
                    path_key=path_key,
                    slack_ns=p.slack_ps / 1000,
                    root_cause=rca,
                    raw_path=p,
                ))

            # Count causes
            for pd in path_diagnoses:
                cause = pd.root_cause.primary_cause
                cause_counts[cause] = cause_counts.get(cause, 0) + 1

        # Find dominant cause
        dominant = max(cause_counts, key=cause_counts.get) if cause_counts else RootCauseType.UNKNOWN

        # Overall severity = severity of worst path
        worst_severity = Severity.EASY
        for pd in path_diagnoses:
            if pd.root_cause.severity.value > worst_severity.value:
                worst_severity = pd.root_cause.severity

        # Sort by slack (worst first)
        path_diagnoses.sort(key=lambda pd: pd.slack_ns)

        return DesignDiagnosis(
            wns_ns=result.timing.wns_ps / 1000,
            tns_ns=result.timing.tns_ps / 1000,
            failing_path_count=len(path_diagnoses),
            path_diagnoses=path_diagnoses,
            dominant_cause=dominant,
            overall_severity=worst_severity,
        )

    def _find_cross_path_patterns(self, paths: list) -> list[str]:
        """Find patterns shared across multiple failing paths."""
        patterns = []

        if not paths:
            return patterns

        # Only analyze TimingPathDetail (have structural info)
        detailed = [p for p in paths if isinstance(p, TimingPathDetail) and p.slack_ns < 0]
        if len(detailed) < 2:
            return patterns

        # Pattern 1: Shared high-fanout nets
        all_hf_nets: dict[str, int] = {}
        for p in detailed:
            for net in p.high_fanout_nets:
                all_hf_nets[net.name] = all_hf_nets.get(net.name, 0) + 1
        shared_hf = {name: cnt for name, cnt in all_hf_nets.items() if cnt > 1}
        if shared_hf:
            for name, cnt in sorted(shared_hf.items(), key=lambda x: -x[1])[:3]:
                patterns.append(
                    f"High-fanout net '{name}' appears on {cnt} failing paths — "
                    f"fixing this net's fanout/placement could improve multiple paths"
                )

        # Pattern 2: Shared physical region
        xs = []
        ys = []
        for p in detailed:
            for c in p.cells:
                if c.x is not None:
                    xs.append(c.x)
                if c.y is not None:
                    ys.append(c.y)
        if xs and ys:
            x_range = max(xs) - min(xs)
            y_range = max(ys) - min(ys)
            if x_range < 15 and y_range < 15:
                patterns.append(
                    f"All failing paths concentrated in region X=[{min(xs)},{max(xs)}], "
                    f"Y=[{min(ys)},{max(ys)}] — localized placement congestion"
                )

        # Pattern 3: Route-dominated consistency
        route_pcts = [p.route_pct for p in detailed if p.route_pct > 0]
        if route_pcts and all(r > 65 for r in route_pcts):
            avg_route = sum(route_pcts) / len(route_pcts)
            patterns.append(
                f"ALL failing paths are route-dominated (avg {avg_route:.0f}% route delay) — "
                f"this is a systematic placement quality issue, not individual path problems"
            )

        # Pattern 4: Common cell types
        all_cell_types: dict[str, int] = {}
        for p in detailed:
            for ct, cnt in p.cell_type_counts.items():
                all_cell_types[ct] = all_cell_types.get(ct, 0) + cnt
        if all_cell_types:
            dominant_type = max(all_cell_types, key=all_cell_types.get)
            if all_cell_types[dominant_type] > len(detailed) * 3:
                patterns.append(
                    f"Cell type '{dominant_type}' dominates failing paths "
                    f"({all_cell_types[dominant_type]} instances) — "
                    f"consider cell-type-specific optimization"
                )

        return patterns

    def _build_reasoning_prompt(
        self,
        topology: DesignTopologyCard,
        config: DesignConfig,
        diagnosis: DesignDiagnosis,
        iteration: int,
    ) -> str:
        """Build the complete prompt with all context for holistic reasoning."""
        memory_text = self.memory.to_prompt_text(iteration)

        return f"""{topology.to_prompt_text()}

=== Current Configuration ===
Strategy: {config.name} — {config.strategy_description}
Core utilization: {config.core_utilization}
Placement density: {config.place_density}
CTS buffer distance: {config.cts_buf_distance}
CTS cluster size: {config.cts_cluster_size}
Clock period: {config.clock_period_ps} ps

{diagnosis.to_prompt_text()}

{memory_text}

=== YOUR TASK (Iteration {iteration + 1}) ===
Based on the structured diagnosis, cross-path patterns, and memory of previous attempts:
1. What is the HOLISTIC story of this design's timing?
2. What is the ONE MOST IMPACTFUL change to make?
3. What should we NOT change (and why)?
4. What paths should we ESCALATE (can't fix at this stage)?
5. What is your PREDICTION for the next run's WNS?

Be specific. Tie every recommendation to evidence from the diagnosis.
"""

    def _record_proposed_actions(
        self, analysis: dict, config: DesignConfig, iteration: int
    ) -> None:
        """Record proposed actions in memory."""
        primary = analysis.get("primary_fix", {})
        if primary and isinstance(primary, dict):
            self.memory.record_action(TriedAction(
                iteration=iteration,
                run_id=f"iter_{iteration}_primary",
                parameter=primary.get("parameter", "unknown"),
                old_value=str(primary.get("current_value", "")),
                new_value=str(primary.get("proposed_value", "")),
                rationale=primary.get("rationale", ""),
                target_metric="wns_ps",
                predicted_effect=f"Expected improvement: "
                                 f"{primary.get('expected_wns_improvement_ns', 0)}ns",
            ))

        for i, fix in enumerate(analysis.get("secondary_fixes", [])):
            if isinstance(fix, dict):
                self.memory.record_action(TriedAction(
                    iteration=iteration,
                    run_id=f"iter_{iteration}_secondary_{i}",
                    parameter=fix.get("parameter", "unknown"),
                    old_value=str(fix.get("current_value", "")),
                    new_value=str(fix.get("proposed_value", "")),
                    rationale=fix.get("rationale", ""),
                    target_metric="wns_ps",
                    predicted_effect=f"Supporting change for primary fix",
                ))

    def _record_prediction(self, analysis: dict, iteration: int) -> None:
        """Record the model's prediction for later calibration."""
        predictions = analysis.get("predictions", {})
        if predictions and isinstance(predictions, dict):
            self._prediction_history.append({
                "iteration": iteration,
                "predicted_wns_ns": predictions.get("expected_wns_ns"),
                "predicted_tns_ns": predictions.get("expected_tns_ns"),
                "actual_wns_ns": None,  # Filled in next iteration
                "actual_tns_ns": None,
            })

        # Update previous prediction with actuals
        if len(self._prediction_history) >= 2:
            prev = self._prediction_history[-2]
            if prev["actual_wns_ns"] is None:
                # Use current result as the actual for the previous prediction
                # (This is a simplification — in practice, you'd match by run_id)
                pass

    def update_with_results(
        self,
        run_id: str,
        metrics_before: dict[str, float],
        metrics_after: dict[str, float],
    ) -> None:
        """
        Call after a run completes to update memory with outcomes.

        This closes the feedback loop — the model learns what worked and what didn't.
        """
        self.memory.update_action_outcome(run_id, metrics_before, metrics_after, "wns_ps")

        # Check for degradation → mark as failed approach
        for action in self.memory.actions:
            if action.run_id == run_id and action.outcome == ActionOutcome.DEGRADED:
                self.memory.mark_failed_approach(
                    f"{action.parameter} {action.old_value}→{action.new_value}: "
                    f"caused {action.actual_effect}"
                )

    def _stub_reasoning_response(self, diagnosis: DesignDiagnosis) -> str:
        """Stub response when no LLM is available."""
        primary_cause = diagnosis.dominant_cause.value
        wns = diagnosis.wns_ns

        # Generate contextual stub based on actual diagnosis
        if diagnosis.dominant_cause == RootCauseType.PLACEMENT_DISTANCE:
            primary_fix = {
                "parameter": "PLACE_DENSITY",
                "current_value": "0.70",
                "proposed_value": "0.80",
                "rationale": f"Diagnosis shows route-dominated paths. "
                             f"Increasing density to pull critical-path cells closer.",
                "expected_wns_improvement_ns": min(1.0, abs(wns) * 0.3),
                "confidence": "medium",
            }
        elif diagnosis.dominant_cause == RootCauseType.HIGH_FANOUT_SCATTER:
            primary_fix = {
                "parameter": "PLACE_DENSITY",
                "current_value": "0.70",
                "proposed_value": "0.75",
                "rationale": "High-fanout nets causing scatter. "
                             "Moderate density increase to contain spread.",
                "expected_wns_improvement_ns": min(0.8, abs(wns) * 0.25),
                "confidence": "medium",
            }
        elif diagnosis.dominant_cause == RootCauseType.LOGIC_DEPTH:
            primary_fix = {
                "parameter": "CLOCK_PERIOD",
                "current_value": "current",
                "proposed_value": "relaxed",
                "rationale": "Logic depth exceeds what's achievable at this frequency. "
                             "ESCALATION: Need RTL pipeline insertion or relaxed constraint.",
                "expected_wns_improvement_ns": 0,
                "confidence": "high",
            }
        else:
            primary_fix = {
                "parameter": "PLACE_DENSITY",
                "current_value": "0.70",
                "proposed_value": "0.75",
                "rationale": "Stub: moderate density increase as default optimization.",
                "expected_wns_improvement_ns": min(0.5, abs(wns) * 0.2),
                "confidence": "low",
            }

        return json.dumps({
            "holistic_assessment": (
                f"Stub assessment: Design shows {primary_cause} as dominant issue. "
                f"WNS={wns:.3f}ns across {diagnosis.failing_path_count} failing paths. "
                f"Severity: {diagnosis.overall_severity.value}."
            ),
            "primary_fix": primary_fix,
            "secondary_fixes": [],
            "do_not_change": [
                {"parameter": "CORE_UTILIZATION",
                 "reason": "Changing utilization would force re-floorplanning — "
                           "too disruptive for iterative optimization"}
            ],
            "escalations": [
                pd.path_key for pd in diagnosis.path_diagnoses
                if pd.root_cause.escalation_needed
            ][:3],
            "predictions": {
                "expected_wns_ns": wns + primary_fix["expected_wns_improvement_ns"],
                "expected_tns_ns": diagnosis.tns_ns * 0.7,
                "reasoning": "Stub prediction based on root cause classification."
            },
            "insights": [
                f"Dominant failure mechanism is {primary_cause}",
                f"Design has {diagnosis.failing_path_count} failing paths at "
                f"{diagnosis.overall_severity.value} severity",
            ],
        })

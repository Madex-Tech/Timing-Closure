"""
GLI-FLOW Pipeline — the end-to-end orchestrator.

Layers (bottom to top):
  1. Execution Runtime (native ORFS and report parsers)
  2. SEG — deterministic parser → canonical versioned graph
  3. CCR — deterministic 4-component scoring, zero ML
  4. Failure Atlas — persistent human-confirmed pattern memory
  5. Optimization Engine — LLM-powered but GROUNDED in CCR's diagnosis
  6. Engineering Experience — CLI/API/Dashboard

This module wires layers 2-5 together:
  parse report → build SEG → diff against baseline → CCR score →
  consult Failure Atlas → LLM optimize → emit fix proposals
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.seg.graph import SEGRun
from src.seg.builder import build_from_vivado_paths, build_from_report_file
from src.seg.diff import SEGDiff, compute_diff
from src.ccr.resolver import CCRResult, resolve as ccr_resolve
from src.ccr.failure_atlas import FailureAtlas
from src.optimization.optimizer import GroundedOptimizer, OptimizationPlan

logger = logging.getLogger(__name__)


@dataclass
class GLIFlowResult:
    """Complete output of one GLI-FLOW iteration."""
    iteration: int
    seg: SEGRun
    diff: SEGDiff | None = None
    ccr: CCRResult | None = None
    optimization: OptimizationPlan | None = None

    # Summary
    wns_ns: float = 0.0
    tns_ns: float = 0.0
    num_violations: int = 0
    top_cause: str = ""
    proposed_fixes: list[dict[str, str]] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"=== GLI-FLOW Iteration {self.iteration} ===",
            f"WNS: {self.wns_ns:.3f}ns | TNS: {self.tns_ns:.3f}ns | "
            f"Violations: {self.num_violations}",
        ]
        if self.top_cause:
            lines.append(f"Top cause: {self.top_cause}")
        if self.proposed_fixes:
            lines.append("Proposed fixes:")
            for f in self.proposed_fixes[:5]:
                lines.append(f"  {f.get('parameter')}: {f.get('proposed_value')} "
                             f"— {f.get('rationale', '')[:80]}")
        return "\n".join(lines)


class GLIFlowPipeline:
    """
    Orchestrates the full GLI-FLOW loop.

    Usage:
        pipeline = GLIFlowPipeline(project="ibex_soc")
        result = pipeline.run_iteration(
            report_path="path/to/vivado_timing.rpt",
            design_name="ibex_soc",
        )
        print(result.summary())
        # Apply result.optimization.to_config_changes() to design
        # Re-run synthesis/PnR
        # Feed new report back into pipeline.run_iteration()
    """

    def __init__(
        self,
        project: str = "default",
        atlas_path: str | None = None,
        llm_call_fn=None,
        auto_discover: bool = True,
    ):
        self.project = project
        self.atlas = FailureAtlas(
            project=project,
            store_path=atlas_path,
        )
        self.optimizer = GroundedOptimizer(
            llm_call_fn=llm_call_fn,
            auto_discover=auto_discover,
        )

        # Run history (SEG snapshots)
        self._baseline: SEGRun | None = None
        self._history: list[SEGRun] = []
        self._iteration = 0

    def run_iteration(
        self,
        report_path: str | None = None,
        seg: SEGRun | None = None,
        design_name: str = "unknown",
        current_config: dict[str, Any] | None = None,
    ) -> GLIFlowResult:
        """
        Run one GLI-FLOW iteration.

        Either provide a report_path (raw Vivado report) or a pre-built SEG.
        """
        self._iteration += 1
        logger.info(f"[GLI-FLOW] Starting iteration {self._iteration}")

        # --- Layer 2: SEG ---
        if seg is None and report_path:
            seg = build_from_report_file(
                filepath=report_path,
                design_name=design_name,
                run_id=f"{self.project}_iter{self._iteration}",
                baseline_run_id=self._baseline.run_id if self._baseline else None,
            )
        elif seg is None:
            raise ValueError("Must provide either report_path or seg")

        result = GLIFlowResult(
            iteration=self._iteration,
            seg=seg,
            wns_ns=seg.wns_ns,
            tns_ns=seg.tns_ns,
            num_violations=seg.violating_paths,
        )

        # --- Layer 3: CCR (only if we have a baseline to diff against) ---
        if self._baseline is not None:
            # Diff
            diff = compute_diff(self._baseline, seg)
            result.diff = diff
            logger.info(
                f"[GLI-FLOW] Diff: {diff.nodes_added} added, {diff.nodes_removed} removed, "
                f"{diff.nodes_modified} modified, {diff.paths_degraded} degraded"
            )

            # CCR scoring
            ccr = ccr_resolve(
                baseline=self._baseline,
                current=seg,
                diff=diff,
                failure_atlas=self.atlas,
            )
            result.ccr = ccr
            result.top_cause = ccr.top_cause_description

            logger.info(
                f"[GLI-FLOW] CCR: {len(ccr.causal_edges)} causal edges, "
                f"top cause: {ccr.top_cause_description[:60]}"
            )

            # Record patterns in Failure Atlas
            for edge in ccr.get_top_causes(10):
                self.atlas.record(
                    fingerprint=edge.diff_event.fingerprint,
                    description=edge.diff_event.description,
                    affected_paths=[edge.path_key],
                    evidence=edge.evidence,
                )

            # --- Layer 5: Optimization (LLM grounded in CCR) ---
            optimization = self.optimizer.optimize(
                ccr_result=ccr,
                current_config=current_config,
                iteration=self._iteration,
                memory_context=self.atlas.summary(),
            )
            result.optimization = optimization
            result.proposed_fixes = [
                {
                    "parameter": f.parameter,
                    "current_value": f.current_value,
                    "proposed_value": f.proposed_value,
                    "rationale": f.rationale,
                    "confidence": f.confidence,
                    "cause_rank": str(f.target_cause_rank),
                }
                for f in optimization.fixes
            ]

        else:
            logger.info("[GLI-FLOW] First run — establishing baseline, no diff/CCR/optimization")

        # Update state
        self._baseline = seg
        self._history.append(seg)

        # Persist atlas
        if self.atlas.store_path:
            self.atlas.save()

        logger.info(f"[GLI-FLOW] Iteration {self._iteration} complete")
        return result

    def get_diagnosis_text(self) -> str:
        """Get the latest CCR diagnosis as text (for display/debugging)."""
        if not self._history:
            return "No iterations run yet"
        last = self._history[-1]
        # Find the CCR result for the last iteration
        # (In practice this would be cached on the result)
        return f"Latest SEG: {len(last.nodes)} nodes, WNS={last.wns_ns:.3f}ns"

    @property
    def iteration_count(self) -> int:
        return self._iteration

    @property
    def baseline(self) -> SEGRun | None:
        return self._baseline

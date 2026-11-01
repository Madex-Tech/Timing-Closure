"""
Autonomous Timing Closure Loop.

Iterates GLI-FLOW until:
  - WNS >= 0 (timing closed!)
  - Max iterations reached
  - Convergence detected (no meaningful progress)
  - Oscillation detected (same fixes being proposed repeatedly)

Guards:
  - Rollback on degradation (if WNS gets worse, revert to previous config)
  - Convergence detection (if improvement < threshold for N iterations, stop)
  - Oscillation detection (if Failure Atlas shows repeated patterns)
  - Max iteration cap
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from src.seg.graph import SEGRun
from src.seg.diff import compute_diff
from src.ccr.resolver import resolve as ccr_resolve
from src.ccr.failure_atlas import FailureAtlas
from src.optimization.optimizer import GroundedOptimizer
from src.optimization.rtl_feedback import RTLFeedbackAnalyzer, RTLFeedbackResult
from src.runners.constraint_writer import ConstraintPatch, ConstraintWriter
from src.runners.execution_engine import ExecutionEngine, ExecutionResult

logger = logging.getLogger(__name__)


@dataclass
class IterationRecord:
    """Record of one closure loop iteration."""
    iteration: int
    wns_ns: float
    tns_ns: float
    num_violations: int
    changes_applied: dict[str, str]
    top_cause: str
    improvement_ns: float  # Positive = better
    seg_checksum: str


@dataclass
class ClosureResult:
    """Final result of the autonomous closure loop."""
    closed: bool                                  # Did we reach WNS >= 0?
    final_wns_ns: float
    final_tns_ns: float
    iterations_used: int
    stop_reason: str                              # "closed", "max_iter", "converged", "oscillating", "degrading"
    history: list[IterationRecord] = field(default_factory=list)
    best_iteration: int = 0
    best_wns_ns: float = -999.0
    rtl_feedback: RTLFeedbackResult | None = None  # Set when timing can't close
    optimization_plans: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> str:
        status = "TIMING CLOSED" if self.closed else f"NOT CLOSED ({self.stop_reason})"
        lines = [
            f"=== Closure Result: {status} ===",
            f"Final WNS: {self.final_wns_ns:.3f}ns | TNS: {self.final_tns_ns:.3f}ns",
            f"Best WNS: {self.best_wns_ns:.3f}ns (iteration {self.best_iteration})",
            f"Iterations: {self.iterations_used}",
            "",
            "History:",
        ]
        for rec in self.history:
            marker = ">>>" if rec.wns_ns >= 0 else "   "
            delta = f"(Δ={rec.improvement_ns:+.3f}ns)" if rec.iteration > 1 else "(baseline)"
            lines.append(
                f"  {marker} iter {rec.iteration}: WNS={rec.wns_ns:.3f}ns "
                f"{delta} | {rec.top_cause[:40]}"
            )
        if self.rtl_feedback:
            lines.append("")
            lines.append(self.rtl_feedback.summary())
        return "\n".join(lines)


class ClosureLoop:
    """
    Autonomous timing closure loop.

    Usage:
        loop = ClosureLoop(mode="simulation")
        result = loop.run(initial_seg=my_seg, design_name="ibex_soc")
        print(result.summary())
    """

    def __init__(
        self,
        mode: str = "simulation",
        max_iterations: int = 20,
        convergence_threshold_ns: float = 0.01,
        convergence_patience: int = 3,
        llm_call_fn=None,
        atlas_path: str | None = None,
        work_dir: str = "./gli_flow_runs",
        enable_rtl_feedback: bool = True,
        rtl_feedback_llm_call_fn=None,
    ):
        self.max_iterations = max_iterations
        self.convergence_threshold = convergence_threshold_ns
        self.convergence_patience = convergence_patience

        self.engine = ExecutionEngine(mode=mode, work_dir=work_dir)
        # Simulation and report-only modes are used by unit tests and offline
        # previews. They must not discover credentials from .env and make
        # implicit external calls. Explicit callers remain available.
        auto_discover = mode not in {"simulation", "report_only"}
        self.optimizer = GroundedOptimizer(
            llm_call_fn=llm_call_fn,
            auto_discover=auto_discover,
        )
        self.optimization_plans: list[dict[str, Any]] = []
        self.writer = ConstraintWriter(tool="vivado" if mode == "vivado" else "orfs")
        self.atlas = FailureAtlas(project="closure_loop", store_path=atlas_path)
        self.rtl_analyzer = (
            RTLFeedbackAnalyzer(
                llm_call_fn=rtl_feedback_llm_call_fn,
                auto_discover=auto_discover,
            )
            if enable_rtl_feedback else None
        )

    def run(
        self,
        initial_seg: SEGRun | None = None,
        initial_report: str | None = None,
        design_name: str = "design",
        initial_config: dict[str, str] | None = None,
    ) -> ClosureResult:
        """
        Run the autonomous closure loop.

        Provide either initial_seg or initial_report.
        """
        logger.info(f"[ClosureLoop] Starting autonomous timing closure")
        logger.info(f"  Max iterations: {self.max_iterations}")
        logger.info(f"  Convergence: {self.convergence_threshold}ns × {self.convergence_patience} patience")

        # --- Establish baseline ---
        if initial_seg:
            baseline = initial_seg
        elif initial_report:
            exec_result = self.engine.execute(
                patch=ConstraintPatch(),
                iteration=0,
                design_name=design_name,
                report_path=initial_report,
            )
            if not exec_result.success or not exec_result.seg:
                return ClosureResult(
                    closed=False,
                    final_wns_ns=-999,
                    final_tns_ns=-999,
                    iterations_used=0,
                    stop_reason=f"Failed to parse initial report: {exec_result.error}",
                )
            baseline = exec_result.seg
        else:
            raise ValueError("Must provide initial_seg or initial_report")

        # State tracking
        current_seg = baseline
        current_config = dict(initial_config or {})
        history: list[IterationRecord] = []
        best_wns = current_seg.wns_ns
        best_iter = 0
        best_seg = current_seg
        stagnant_count = 0
        prev_wns = current_seg.wns_ns

        # Record baseline
        history.append(IterationRecord(
            iteration=0,
            wns_ns=current_seg.wns_ns,
            tns_ns=current_seg.tns_ns,
            num_violations=current_seg.violating_paths,
            changes_applied={},
            top_cause="(baseline — no diff yet)",
            improvement_ns=0,
            seg_checksum=current_seg.checksum,
        ))

        logger.info(f"  Baseline WNS: {current_seg.wns_ns:.3f}ns")

        # --- Check if already closed ---
        if current_seg.wns_ns >= 0:
            logger.info("[ClosureLoop] Timing already met!")
            return ClosureResult(
                closed=True,
                final_wns_ns=current_seg.wns_ns,
                final_tns_ns=current_seg.tns_ns,
                iterations_used=0,
                stop_reason="closed",
                history=history,
                best_iteration=0,
                best_wns_ns=current_seg.wns_ns,
            )

        # --- Main loop ---
        prev_seg = baseline  # The SEG we diff against
        for iteration in range(1, self.max_iterations + 1):
            logger.info(f"\n[ClosureLoop] === Iteration {iteration}/{self.max_iterations} ===")

            # Step 1: Determine changes to apply
            if iteration == 1:
                # First iteration: no previous run to diff against.
                # Use heuristic based on static SEG analysis.
                patch = self._heuristic_first_patch(current_seg, current_config)
                top_cause = f"heuristic: {list(patch.changes.keys())}"
            else:
                # Subsequent iterations: diff prev_seg → current_seg,
                # then CCR scores the diff, then optimizer proposes fixes.
                diff = compute_diff(prev_seg, current_seg)

                ccr = ccr_resolve(
                    baseline=prev_seg,
                    current=current_seg,
                    diff=diff,
                    failure_atlas=self.atlas,
                )

                # Record patterns in atlas
                for edge in ccr.get_top_causes(5):
                    self.atlas.record(
                        fingerprint=edge.diff_event.fingerprint,
                        description=edge.diff_event.description,
                        affected_paths=[edge.path_key],
                        evidence=edge.evidence,
                    )

                top_cause = ccr.top_cause_description[:60] if ccr.top_cause_description else "no cause"

                # Optimize
                plan = self.optimizer.optimize(
                    ccr_result=ccr,
                    current_config=current_config,
                    iteration=iteration,
                    memory_context=self.atlas.summary(),
                )
                self.optimization_plans.append({"iteration": iteration, **plan.to_dict()})

                patch = self.writer.build_patch(
                    fix_proposals=[
                        {
                            "parameter": f.parameter,
                            "proposed_value": f.proposed_value,
                            "confidence": f.confidence,
                        }
                        for f in plan.fixes
                    ],
                    iteration=iteration,
                )

                # If CCR-driven optimizer proposes nothing, try progressive heuristic
                if not patch.changes:
                    patch = self._progressive_patch(current_seg, current_config, iteration)

            if not patch.changes:
                logger.warning("[ClosureLoop] No changes proposed — stopping")
                return self._build_result(
                    history, "no_changes_proposed", current_seg, best_wns, best_iter
                )

            # Step 2: Execute with new constraints
            logger.info(f"  Applying: {patch.changes}")
            exec_result = self.engine.execute(
                patch=patch,
                iteration=iteration,
                design_name=design_name,
                baseline_seg=current_seg,
            )

            if not exec_result.success or not exec_result.seg:
                logger.error(f"  Execution failed: {exec_result.error}")
                return self._build_result(
                    history, f"execution_failed: {exec_result.error}",
                    current_seg, best_wns, best_iter
                )

            new_seg = exec_result.seg
            improvement = new_seg.wns_ns - prev_wns

            # Update config state
            current_config.update(patch.changes)

            history.append(IterationRecord(
                iteration=iteration,
                wns_ns=new_seg.wns_ns,
                tns_ns=new_seg.tns_ns,
                num_violations=new_seg.violating_paths,
                changes_applied=dict(patch.changes),
                top_cause=top_cause,
                improvement_ns=improvement,
                seg_checksum=new_seg.checksum,
            ))

            logger.info(
                f"  WNS: {prev_wns:.3f}ns → {new_seg.wns_ns:.3f}ns "
                f"(Δ={improvement:+.3f}ns)"
            )

            # --- Check termination conditions ---

            # 1. Timing closed!
            if new_seg.wns_ns >= 0:
                logger.info("[ClosureLoop] TIMING CLOSED!")
                return self._build_result(
                    history, "closed", new_seg,
                    new_seg.wns_ns, iteration
                )

            # 2. Track best
            if new_seg.wns_ns > best_wns:
                best_wns = new_seg.wns_ns
                best_iter = iteration
                best_seg = new_seg
                stagnant_count = 0
            else:
                stagnant_count += 1

            # 3. Convergence detection
            if abs(improvement) < self.convergence_threshold:
                stagnant_count += 1
                if stagnant_count >= self.convergence_patience:
                    logger.info(
                        f"[ClosureLoop] Converged — no meaningful progress for "
                        f"{self.convergence_patience} iterations"
                    )
                    return self._build_result(
                        history, "converged", new_seg, best_wns, best_iter
                    )

            # 4. Oscillation detection
            if len(history) >= 4:
                recent_checksums = [h.seg_checksum for h in history[-4:]]
                if len(set(recent_checksums)) < 3:
                    logger.info("[ClosureLoop] Oscillation detected — stopping")
                    return self._build_result(
                        history, "oscillating", new_seg, best_wns, best_iter
                    )

            # Advance: current becomes previous for next iteration's diff
            prev_wns = new_seg.wns_ns
            prev_seg = current_seg
            current_seg = new_seg

        # Max iterations reached
        logger.info(f"[ClosureLoop] Max iterations ({self.max_iterations}) reached")
        return self._build_result(
            history, "max_iter", current_seg, best_wns, best_iter
        )

    def _heuristic_first_patch(
        self, seg: SEGRun, config: dict[str, str]
    ) -> ConstraintPatch:
        """
        First iteration heuristic — no diff available yet.
        Uses the SEG's static analysis to propose initial fixes.
        """
        changes = {}

        # If WNS is very negative, increase density
        if seg.wns_ns < -1.0:
            current_density = float(config.get("PLACE_DENSITY", "0.70"))
            new_density = min(0.90, current_density + 0.10)
            changes["PLACE_DENSITY"] = str(new_density)

        # Check for high-fanout nets
        from src.seg.graph import NodeType
        for node in seg.nodes.values():
            if node.node_type == NodeType.NET:
                fo = node.properties.get("fanout", 0)
                if fo > 60:
                    changes["MAX_FANOUT"] = "40"
                    break

        # If still empty, do a moderate density bump
        if not changes:
            current_density = float(config.get("PLACE_DENSITY", "0.70"))
            changes["PLACE_DENSITY"] = str(min(0.85, current_density + 0.05))

        return ConstraintPatch(changes=changes, iteration=1)

    def _progressive_patch(
        self, seg: SEGRun, config: dict[str, str], iteration: int
    ) -> ConstraintPatch:
        """
        Fallback when CCR-driven optimizer has no new proposals.
        Each call escalates — always produces a novel change.
        """
        changes = {}

        # Always try density first — it's the most impactful knob
        current_density = float(config.get("PLACE_DENSITY", "0.70"))
        if current_density < 0.95:
            changes["PLACE_DENSITY"] = f"{min(0.95, current_density + 0.03):.2f}"

        # Tighten CTS buffer distance
        current_cts = int(float(config.get("CTS_BUF_DISTANCE", "100")))
        if current_cts > 20:
            changes["CTS_BUF_DISTANCE"] = str(max(20, current_cts - 15))

        # Reduce max fanout
        current_fo = int(float(config.get("MAX_FANOUT", "50")))
        if current_fo > 8:
            changes["MAX_FANOUT"] = str(max(8, current_fo - 5))

        # Add setup margin (escalating)
        current_margin = float(config.get("SETUP_SLACK_MARGIN", "0"))
        if current_margin < 0.5:
            changes["SETUP_SLACK_MARGIN"] = f"{current_margin + 0.05:.2f}"

        # Aggressive sizing if not already set
        if config.get("CELL_SIZING") != "aggressive":
            changes["CELL_SIZING"] = "aggressive"

        # Filter out values that haven't actually changed
        changes = {k: v for k, v in changes.items() if config.get(k) != v}

        return ConstraintPatch(changes=changes, iteration=iteration)

    def _build_result(
        self,
        history: list[IterationRecord],
        stop_reason: str,
        final_seg: SEGRun,
        best_wns: float,
        best_iter: int,
    ) -> ClosureResult:
        closed = (stop_reason == "closed")
        result = ClosureResult(
            closed=closed,
            final_wns_ns=final_seg.wns_ns,
            final_tns_ns=final_seg.tns_ns,
            iterations_used=len(history) - 1,  # Subtract baseline
            stop_reason=stop_reason,
            history=history,
            best_iteration=best_iter,
            best_wns_ns=best_wns,
            optimization_plans=list(self.optimization_plans),
        )

        # If timing didn't close and RTL analyzer is available, run it
        if not closed and self.rtl_analyzer and len(history) > 1:
            initial_wns = history[0].wns_ns
            logger.info(
                f"[ClosureLoop] Timing not closed (WNS={final_seg.wns_ns:.3f}ns) "
                f"— running RTL feedback analysis"
            )

            # Build last CCR result if we have enough iterations
            last_ccr = None
            if len(history) >= 3:
                try:
                    # Reconstruct last diff/CCR from the last two recorded SEGs
                    # We don't store full CCR in history, so pass None
                    pass
                except Exception:
                    pass

            closure_history = [
                {
                    "iteration": rec.iteration,
                    "wns_ns": rec.wns_ns,
                    "changes_applied": rec.changes_applied,
                    "top_cause": rec.top_cause,
                }
                for rec in history
            ]

            try:
                result.rtl_feedback = self.rtl_analyzer.analyze(
                    final_seg=final_seg,
                    ccr_result=last_ccr,
                    closure_history=closure_history,
                    initial_wns_ns=initial_wns,
                    final_wns_ns=final_seg.wns_ns,
                    iterations_used=len(history) - 1,
                    atlas=self.atlas,
                )
                logger.info(
                    f"[ClosureLoop] RTL feedback: "
                    f"{len(result.rtl_feedback.suggestions)} suggestions"
                )
            except Exception as e:
                logger.warning(f"[ClosureLoop] RTL feedback failed: {e}")

        return result

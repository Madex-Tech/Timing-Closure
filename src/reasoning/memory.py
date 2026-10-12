"""
Iteration Memory — tracks what was tried, what happened, and why.

The key insight: without memory, the model repeats failed approaches.
An experienced engineer remembers:
  - "I tried increasing density to 0.78 and it helped WNS by 200ps but made DRC worse"
  - "Buffer tree insertion on net_42 reduced fanout from 120→32 but shifted the critical path"
  - "This path is fundamentally depth-limited — stop trying placement fixes"

This module provides that memory to the LLM at each iteration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class ActionOutcome(Enum):
    """What happened after we tried something."""
    IMPROVED = "improved"           # Target metric got better
    DEGRADED = "degraded"           # Target metric got worse
    NEUTRAL = "neutral"             # No significant change
    SIDE_EFFECT = "side_effect"     # Helped target but hurt something else
    NOT_YET_EVALUATED = "pending"


@dataclass
class TriedAction:
    """Record of a single action that was attempted."""
    iteration: int
    run_id: str
    parameter: str                          # What we changed
    old_value: str                          # What it was before
    new_value: str                          # What we set it to
    rationale: str                          # Why we made this change
    target_metric: str                      # What we were trying to improve
    predicted_effect: str                   # What we expected to happen

    # Filled in after the run
    outcome: ActionOutcome = ActionOutcome.NOT_YET_EVALUATED
    actual_effect: str = ""                 # What actually happened
    metric_before: float = 0.0
    metric_after: float = 0.0
    delta: float = 0.0                      # metric_after - metric_before
    side_effects: dict[str, float] = field(default_factory=dict)  # Other metrics that changed
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass
class PathHistory:
    """
    History of a specific timing path across iterations.

    Tracks how a particular path's slack evolves as we make changes.
    Detects: improving, oscillating, stuck, or shifted paths.
    """
    path_key: str                   # startpoint→endpoint identifier
    slack_trajectory: list[tuple[int, float]] = field(default_factory=list)  # (iteration, slack)
    root_causes_seen: list[str] = field(default_factory=list)
    actions_tried: list[str] = field(default_factory=list)

    @property
    def trend(self) -> str:
        """Classify the trend of this path's slack over iterations."""
        if len(self.slack_trajectory) < 2:
            return "insufficient_data"
        slacks = [s for _, s in self.slack_trajectory]
        if all(slacks[i] >= slacks[i-1] for i in range(1, len(slacks))):
            return "improving"
        if all(slacks[i] <= slacks[i-1] for i in range(1, len(slacks))):
            return "degrading"
        # Check for oscillation: changes direction more than once
        directions = [slacks[i] - slacks[i-1] for i in range(1, len(slacks))]
        sign_changes = sum(1 for i in range(1, len(directions))
                          if directions[i] * directions[i-1] < 0)
        if sign_changes > 1:
            return "oscillating"
        return "mixed"

    @property
    def is_stuck(self) -> bool:
        """True if slack hasn't changed meaningfully over last 3 iterations."""
        if len(self.slack_trajectory) < 3:
            return False
        recent = [s for _, s in self.slack_trajectory[-3:]]
        spread = max(recent) - min(recent)
        return spread < 50  # Less than 50ps change = stuck


@dataclass
class DesignInsight:
    """
    A learned insight about this specific design.

    These are things the model discovers that should persist across iterations,
    like "net_42 is the bottleneck" or "this design is congestion-limited not timing-limited."
    """
    insight: str
    category: str                   # "timing", "placement", "routing", "power", "general"
    confidence: float               # 0-1
    discovered_at_iteration: int
    still_valid: bool = True


class IterationMemory:
    """
    The memory system for the reasoning engine.

    Provides the model with what was tried, what worked, what didn't,
    and what patterns have emerged across iterations.
    """

    def __init__(self):
        self.actions: list[TriedAction] = []
        self.path_histories: dict[str, PathHistory] = {}
        self.insights: list[DesignInsight] = []
        self.iteration_summaries: list[dict[str, Any]] = []
        self._failed_approaches: list[str] = []  # Approaches that definitely don't work

    def record_action(self, action: TriedAction) -> None:
        """Record an attempted action."""
        self.actions.append(action)

    def record_path_slack(self, iteration: int, path_key: str, slack_ps: float) -> None:
        """Record a path's slack at this iteration."""
        if path_key not in self.path_histories:
            self.path_histories[path_key] = PathHistory(path_key=path_key)
        self.path_histories[path_key].slack_trajectory.append((iteration, slack_ps))

    def record_insight(self, insight: str, category: str, confidence: float, iteration: int) -> None:
        """Record a learned insight about the design."""
        self.insights.append(DesignInsight(
            insight=insight, category=category,
            confidence=confidence, discovered_at_iteration=iteration,
        ))

    def update_action_outcome(
        self,
        run_id: str,
        metrics_before: dict[str, float],
        metrics_after: dict[str, float],
        target_metric: str,
    ) -> None:
        """Update the outcome of actions associated with a run."""
        for action in self.actions:
            if action.run_id != run_id:
                continue
            if action.outcome != ActionOutcome.NOT_YET_EVALUATED:
                continue

            before = metrics_before.get(target_metric, 0)
            after = metrics_after.get(target_metric, 0)
            delta = after - before

            action.metric_before = before
            action.metric_after = after
            action.delta = delta

            # For timing metrics, higher (less negative) is better
            if target_metric in ("wns_ps", "whs_ps"):
                if delta > 50:      # Improved by > 50ps
                    action.outcome = ActionOutcome.IMPROVED
                elif delta < -50:   # Got worse by > 50ps
                    action.outcome = ActionOutcome.DEGRADED
                else:
                    action.outcome = ActionOutcome.NEUTRAL
            else:
                # For other metrics (power, area), lower is better
                if delta < -0.01 * abs(before + 0.001):
                    action.outcome = ActionOutcome.IMPROVED
                elif delta > 0.01 * abs(before + 0.001):
                    action.outcome = ActionOutcome.DEGRADED
                else:
                    action.outcome = ActionOutcome.NEUTRAL

            # Track side effects
            for metric, val_after in metrics_after.items():
                if metric == target_metric:
                    continue
                val_before = metrics_before.get(metric, 0)
                change = val_after - val_before
                if abs(change) > 0.01 * abs(val_before + 0.001):
                    action.side_effects[metric] = change

            if action.side_effects and action.outcome == ActionOutcome.IMPROVED:
                # Check if side effects are bad enough to override
                bad_sides = sum(1 for v in action.side_effects.values() if v > 0)
                if bad_sides > 0:
                    action.outcome = ActionOutcome.SIDE_EFFECT

            action.actual_effect = (
                f"{target_metric}: {before:.1f} → {after:.1f} "
                f"(Δ={delta:+.1f}, {action.outcome.value})"
            )

    def record_iteration_summary(self, iteration: int, summary: dict[str, Any]) -> None:
        """Record a summary of what happened in this iteration."""
        self.iteration_summaries.append({
            "iteration": iteration,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **summary,
        })

    def mark_failed_approach(self, description: str) -> None:
        """Mark an approach as definitely not working — don't try again."""
        self._failed_approaches.append(description)

    def get_stuck_paths(self) -> list[PathHistory]:
        """Return paths that are stuck (not improving)."""
        return [ph for ph in self.path_histories.values() if ph.is_stuck]

    def get_degrading_paths(self) -> list[PathHistory]:
        """Return paths that are getting worse."""
        return [ph for ph in self.path_histories.values() if ph.trend == "degrading"]

    def to_prompt_text(self, current_iteration: int) -> str:
        """
        Format the memory for LLM consumption.

        This is the key method — it gives the model the full context of
        what has been tried so it can make INFORMED decisions.
        """
        sections = []

        # --- Iteration history ---
        if self.iteration_summaries:
            sections.append("=== ITERATION HISTORY ===")
            for s in self.iteration_summaries[-5:]:  # Last 5 iterations
                sections.append(
                    f"  Iteration {s['iteration']}: "
                    f"WNS={s.get('best_wns_ps', '?'):.0f}ps, "
                    f"runs={s.get('num_runs', '?')}, "
                    f"pareto_size={s.get('pareto_size', '?')}"
                )

        # --- What we tried and what happened ---
        recent_actions = [a for a in self.actions
                          if a.outcome != ActionOutcome.NOT_YET_EVALUATED]
        if recent_actions:
            sections.append("\n=== ACTIONS TRIED (most recent first) ===")
            for a in reversed(recent_actions[-10:]):  # Last 10 evaluated actions
                sections.append(
                    f"  [{a.outcome.value.upper()}] Iteration {a.iteration}: "
                    f"{a.parameter} {a.old_value}→{a.new_value}"
                )
                sections.append(f"    Rationale: {a.rationale}")
                sections.append(f"    Result: {a.actual_effect}")
                if a.side_effects:
                    sides = ", ".join(f"{k}: {v:+.1f}" for k, v in a.side_effects.items())
                    sections.append(f"    Side effects: {sides}")

        # --- Failed approaches (DO NOT REPEAT) ---
        if self._failed_approaches:
            sections.append("\n=== FAILED APPROACHES (DO NOT REPEAT) ===")
            for f in self._failed_approaches:
                sections.append(f"  ✗ {f}")

        # --- Stuck paths ---
        stuck = self.get_stuck_paths()
        if stuck:
            sections.append(f"\n=== STUCK PATHS ({len(stuck)}) ===")
            for ph in stuck[:5]:
                recent_slack = ph.slack_trajectory[-1][1] if ph.slack_trajectory else 0
                sections.append(
                    f"  {ph.path_key}: slack={recent_slack:.0f}ps, "
                    f"trend={ph.trend}, tried: {', '.join(ph.actions_tried[-3:])}"
                )

        # --- Degrading paths ---
        degrading = self.get_degrading_paths()
        if degrading:
            sections.append(f"\n=== DEGRADING PATHS ({len(degrading)}) ===")
            for ph in degrading[:5]:
                trajectory = [f"{s:.0f}ps" for _, s in ph.slack_trajectory[-4:]]
                sections.append(
                    f"  {ph.path_key}: {' → '.join(trajectory)}"
                )

        # --- Learned insights ---
        valid_insights = [i for i in self.insights if i.still_valid]
        if valid_insights:
            sections.append("\n=== LEARNED INSIGHTS ===")
            for i in sorted(valid_insights, key=lambda x: x.confidence, reverse=True)[:8]:
                sections.append(f"  [{i.category}] {i.insight} (confidence={i.confidence:.0%})")

        if not sections:
            return "=== MEMORY: No previous iterations — this is the first run ==="

        return "\n".join(sections)

    def to_dict(self) -> dict:
        """Serialize memory for persistence."""
        return {
            "actions": [
                {
                    "iteration": a.iteration, "run_id": a.run_id,
                    "parameter": a.parameter, "old_value": a.old_value,
                    "new_value": a.new_value, "rationale": a.rationale,
                    "outcome": a.outcome.value, "actual_effect": a.actual_effect,
                    "delta": a.delta,
                }
                for a in self.actions
            ],
            "failed_approaches": self._failed_approaches,
            "insights": [
                {"insight": i.insight, "category": i.category,
                 "confidence": i.confidence, "iteration": i.discovered_at_iteration}
                for i in self.insights
            ],
            "iteration_summaries": self.iteration_summaries,
        }

    @classmethod
    def from_dict(cls, data: dict) -> IterationMemory:
        """Restore memory from persisted data."""
        mem = cls()
        mem._failed_approaches = data.get("failed_approaches", [])
        mem.iteration_summaries = data.get("iteration_summaries", [])
        for i_data in data.get("insights", []):
            mem.insights.append(DesignInsight(
                insight=i_data["insight"], category=i_data["category"],
                confidence=i_data["confidence"],
                discovered_at_iteration=i_data["iteration"],
            ))
        return mem

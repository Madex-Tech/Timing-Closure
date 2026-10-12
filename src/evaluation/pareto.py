"""
Evaluation matrix and Pareto front analyzer.

Collects results from all runs, computes Pareto dominance,
and ranks designs for the optimizer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

from src.core.models import DesignResult

logger = logging.getLogger(__name__)


# Metrics where LOWER is better
MINIMIZE_METRICS = {
    "wns_ps": False,        # Higher (less negative) is better → maximize
    "tns_ps": False,        # Higher (less negative) is better → maximize
    "total_power_mw": True,
    "leakage_power_mw": True,
    "die_area_um2": True,
    "drc_violations": True,
    "congestion_score": True,
    "wire_length_um": True,
}

# Which metrics to include in Pareto analysis by default
DEFAULT_PARETO_METRICS = ["wns_ps", "total_power_mw", "die_area_um2", "drc_violations"]


@dataclass
class EvalEntry:
    """One row in the evaluation matrix."""
    run_id: str
    config_name: str
    metrics: dict[str, float]
    is_pareto_optimal: bool = False
    weighted_score: float = 0.0


@dataclass
class EvalMatrix:
    """
    The unified evaluation matrix across all runs.

    This is what the optimizer agent reads to make recombination decisions.
    """
    entries: list[EvalEntry] = field(default_factory=list)
    pareto_front_ids: list[str] = field(default_factory=list)

    def add_result(self, result: DesignResult) -> None:
        """Add a completed run to the matrix."""
        entry = EvalEntry(
            run_id=result.run_id,
            config_name=result.config.name,
            metrics=result.to_metrics_dict(),
        )
        self.entries.append(entry)
        logger.info(f"Added {result.run_id} to eval matrix ({len(self.entries)} total)")

    def compute_pareto_front(
        self, metrics: list[str] | None = None
    ) -> list[str]:
        """
        Compute the Pareto front across specified metrics.

        Returns list of run_ids that are non-dominated.
        """
        if not self.entries:
            return []

        metrics = metrics or DEFAULT_PARETO_METRICS
        n = len(self.entries)

        # Build objective matrix (n_runs × n_metrics)
        # Normalize direction: all objectives become "lower is better"
        obj_matrix = np.zeros((n, len(metrics)))
        for i, entry in enumerate(self.entries):
            for j, metric in enumerate(metrics):
                val = entry.metrics.get(metric, 0.0)
                # For metrics where higher is better (like WNS), negate
                if not MINIMIZE_METRICS.get(metric, True):
                    val = -val
                obj_matrix[i, j] = val

        # Find non-dominated solutions
        pareto_mask = np.ones(n, dtype=bool)
        for i in range(n):
            if not pareto_mask[i]:
                continue
            for j in range(n):
                if i == j or not pareto_mask[j]:
                    continue
                # Check if j dominates i (j is better or equal on ALL metrics,
                # and strictly better on at least one)
                if (np.all(obj_matrix[j] <= obj_matrix[i]) and
                        np.any(obj_matrix[j] < obj_matrix[i])):
                    pareto_mask[i] = False
                    break

        # Mark Pareto-optimal entries
        self.pareto_front_ids = []
        for i, entry in enumerate(self.entries):
            entry.is_pareto_optimal = pareto_mask[i]
            if pareto_mask[i]:
                self.pareto_front_ids.append(entry.run_id)

        logger.info(f"Pareto front: {len(self.pareto_front_ids)}/{n} runs are non-dominated")
        return self.pareto_front_ids

    def compute_weighted_scores(self, weights: dict[str, float]) -> None:
        """
        Compute weighted scores for each entry.

        Weights should map metric names to importance (0-1, sum to 1).
        Normalizes each metric to [0, 1] range first.
        """
        if not self.entries:
            return

        # Collect all metric values for normalization
        all_metrics = {}
        for entry in self.entries:
            for k, v in entry.metrics.items():
                all_metrics.setdefault(k, []).append(v)

        # Normalize and score
        for entry in self.entries:
            score = 0.0
            for metric, weight in weights.items():
                vals = all_metrics.get(metric, [0])
                min_v, max_v = min(vals), max(vals)
                raw = entry.metrics.get(metric, 0)

                if max_v == min_v:
                    normalized = 0.5
                elif MINIMIZE_METRICS.get(metric, True):
                    # Lower is better → invert
                    normalized = 1.0 - (raw - min_v) / (max_v - min_v)
                else:
                    # Higher is better
                    normalized = (raw - min_v) / (max_v - min_v)

                score += weight * normalized
            entry.weighted_score = score

        # Sort by score descending
        self.entries.sort(key=lambda e: e.weighted_score, reverse=True)

    def get_metric_winners(self) -> dict[str, str]:
        """Return which run won on each metric."""
        if not self.entries:
            return {}

        winners = {}
        for metric in DEFAULT_PARETO_METRICS:
            best_entry = None
            best_val = None
            minimize = MINIMIZE_METRICS.get(metric, True)
            for entry in self.entries:
                val = entry.metrics.get(metric, 0)
                if best_val is None:
                    best_val = val
                    best_entry = entry
                elif (minimize and val < best_val) or (not minimize and val > best_val):
                    best_val = val
                    best_entry = entry
            if best_entry:
                winners[metric] = best_entry.config_name

        return winners

    def to_summary(self) -> str:
        """Generate a text summary of the evaluation matrix."""
        lines = ["=== Evaluation Matrix ===", ""]

        header = f"{'Run':25s} | {'WNS(ps)':>8s} | {'Power(mW)':>9s} | {'Area(um²)':>10s} | {'DRC':>4s} | {'Score':>5s} | Pareto"
        lines.append(header)
        lines.append("-" * len(header))

        for entry in self.entries:
            m = entry.metrics
            pareto = "Yes" if entry.is_pareto_optimal else ""
            lines.append(
                f"{entry.config_name:25s} | {m.get('wns_ps', 0):8.0f} | "
                f"{m.get('total_power_mw', 0):9.2f} | {m.get('die_area_um2', 0):10.0f} | "
                f"{m.get('drc_violations', 0):4.0f} | {entry.weighted_score:5.3f} | {pareto}"
            )

        lines.append("")
        winners = self.get_metric_winners()
        lines.append("Metric winners: " + ", ".join(f"{k}={v}" for k, v in winners.items()))

        return "\n".join(lines)

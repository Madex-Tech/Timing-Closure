"""
Reinforcement Learning Feedback Tracker
Tracks which optimization strategies work for which path patterns.
Learns from actual PnR results to improve strategy selection over time.
"""

import json
import logging
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .classifier import PathFeatures, extract_path_features

logger = logging.getLogger(__name__)


@dataclass
class IterationRecord:
    """Record of one optimization iteration."""
    iteration: int = 0
    timestamp: float = 0.0
    design_name: str = ""
    clock_period_ns: float = 0.0

    # What was tried
    strategy: str = ""              # pipeline_insert, carry_optimize, etc.
    change_type: str = ""           # ai_rtl, pnr_knob, combined
    changes_description: str = ""

    # Path features before
    pre_wns_ns: float = 0.0
    pre_tns_ns: float = 0.0
    pre_path_features: dict = field(default_factory=dict)

    # Results after
    post_wns_ns: float = 0.0
    post_tns_ns: float = 0.0
    wns_improvement: float = 0.0
    tns_improvement: float = 0.0

    # Files changed
    files_modified: list = field(default_factory=list)

    # Success metrics
    success: bool = False           # Did WNS improve?
    timing_closed: bool = False     # Did WNS reach >= 0?


class RLTracker:
    """
    Tracks optimization history and learns what works.

    Key insights it builds over time:
    - Which strategies improve WNS for which path types
    - Average improvement per strategy
    - Success rate per strategy
    - Strategy sequences that work (e.g., pipeline then pnr_tune)
    """

    def __init__(self, cache_dir: Path = None):
        self.cache_dir = Path(cache_dir) if cache_dir else Path("gli_flow_runs/.knowledge_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.history: list[IterationRecord] = []
        self._load()

    def _history_path(self) -> Path:
        return self.cache_dir / "rl_history.json"

    def _load(self):
        """Load history from disk."""
        path = self._history_path()
        if path.exists():
            try:
                data = json.loads(path.read_text())
                self.history = [IterationRecord(**d) for d in data]
            except Exception:
                self.history = []

    def _save(self):
        """Save history to disk."""
        path = self._history_path()
        data = []
        for r in self.history:
            d = r.__dict__.copy()
            data.append(d)
        path.write_text(json.dumps(data, indent=2))

    def record(
        self,
        design_name: str,
        clock_period_ns: float,
        iteration: int,
        strategy: str,
        change_type: str,
        changes_description: str,
        pre_wns: float,
        pre_tns: float,
        post_wns: float,
        post_tns: float,
        path_features: dict = None,
        files_modified: list = None,
    ):
        """Record the result of one iteration."""
        record = IterationRecord(
            iteration=iteration,
            timestamp=time.time(),
            design_name=design_name,
            clock_period_ns=clock_period_ns,
            strategy=strategy,
            change_type=change_type,
            changes_description=changes_description,
            pre_wns_ns=pre_wns,
            pre_tns_ns=pre_tns,
            pre_path_features=path_features or {},
            post_wns_ns=post_wns,
            post_tns_ns=post_tns,
            wns_improvement=post_wns - pre_wns,
            tns_improvement=post_tns - pre_tns,
            files_modified=files_modified or [],
            success=post_wns > pre_wns,
            timing_closed=post_wns >= 0,
        )
        self.history.append(record)
        self._save()
        return record

    def get_strategy_stats(self) -> dict:
        """Get aggregated stats per strategy."""
        stats = {}
        for r in self.history:
            s = r.strategy
            if s not in stats:
                stats[s] = {
                    "attempts": 0,
                    "successes": 0,
                    "closures": 0,
                    "total_wns_improvement": 0.0,
                    "improvements": [],
                }
            stats[s]["attempts"] += 1
            if r.success:
                stats[s]["successes"] += 1
            if r.timing_closed:
                stats[s]["closures"] += 1
            stats[s]["total_wns_improvement"] += r.wns_improvement
            stats[s]["improvements"].append(r.wns_improvement)

        # Compute averages
        for s, st in stats.items():
            if st["attempts"] > 0:
                st["success_rate"] = st["successes"] / st["attempts"]
                st["avg_wns_improvement"] = st["total_wns_improvement"] / st["attempts"]
                st["median_improvement"] = float(np.median(st["improvements"])) if st["improvements"] else 0
            else:
                st["success_rate"] = 0
                st["avg_wns_improvement"] = 0
                st["median_improvement"] = 0

        return stats

    def get_best_strategy_for(self, path_features: PathFeatures) -> Optional[str]:
        """
        Based on historical data, which strategy works best for this path type?
        Uses a simple scoring: success_rate * avg_improvement.
        """
        if len(self.history) < 5:
            return None  # Not enough data

        stats = self.get_strategy_stats()
        if not stats:
            return None

        # Score each strategy
        best_score = -999
        best_strategy = None
        for strategy, st in stats.items():
            if st["attempts"] < 2:
                continue  # Not enough data for this strategy
            score = st["success_rate"] * max(0, st["avg_wns_improvement"])
            if score > best_score:
                best_score = score
                best_strategy = strategy

        return best_strategy

    def get_sequence_insights(self, design_name: str = None) -> list[str]:
        """
        Analyze which strategy SEQUENCES work well.
        E.g., "pipeline_insert then pnr_tuning closed timing in 78% of cases"
        """
        insights = []

        # Group by design
        by_design = {}
        for r in self.history:
            if design_name and r.design_name != design_name:
                continue
            by_design.setdefault(r.design_name, []).append(r)

        for design, records in by_design.items():
            records.sort(key=lambda r: r.iteration)

            # Find sequences that led to closure
            for i in range(len(records) - 1):
                if records[i+1].timing_closed and not records[i].timing_closed:
                    seq = f"{records[i].strategy} → {records[i+1].strategy}"
                    insights.append(
                        f"On {design}: {seq} closed timing "
                        f"(WNS: {records[i].pre_wns_ns:+.2f} → {records[i+1].post_wns_ns:+.2f}ns)"
                    )

            # Find regressions
            for i in range(len(records) - 1):
                if records[i+1].wns_improvement < -0.2:
                    insights.append(
                        f"On {design}: {records[i+1].strategy} at iter {records[i+1].iteration} "
                        f"REGRESSED WNS by {records[i+1].wns_improvement:+.2f}ns — avoid this"
                    )

        return insights

    def format_for_llm(self, design_name: str = None) -> str:
        """Format RL insights as context for the LLM prompt."""
        if not self.history:
            return ""

        lines = [
            "REINFORCEMENT LEARNING — Insights from previous optimization runs:",
            "",
        ]

        # Strategy stats
        stats = self.get_strategy_stats()
        if stats:
            lines.append("  Strategy performance:")
            for strategy, st in sorted(stats.items(), key=lambda x: -x[1].get("avg_wns_improvement", 0)):
                lines.append(
                    f"    {strategy}: {st['success_rate']:.0%} success rate, "
                    f"avg improvement {st['avg_wns_improvement']:+.3f}ns "
                    f"({st['attempts']} attempts, {st['closures']} closures)"
                )
            lines.append("")

        # Sequence insights
        insights = self.get_sequence_insights(design_name)
        if insights:
            lines.append("  Sequence insights:")
            for insight in insights[:5]:
                lines.append(f"    • {insight}")
            lines.append("")

        # Best strategy recommendation
        # (We don't have path features here, so just report overall best)
        if stats:
            best = max(stats.items(), key=lambda x: x[1].get("avg_wns_improvement", -999))
            if best[1]["avg_wns_improvement"] > 0:
                lines.append(f"  → Recommended: {best[0]} (best avg improvement: {best[1]['avg_wns_improvement']:+.3f}ns)")

        return '\n'.join(lines)

"""
Root Cause Classifier — classifies timing failures by physical mechanism.

An experienced PD engineer doesn't just see "WNS = -2.6ns". They see:
  - 77% route delay → placement problem
  - fo=120 → high-fanout scatter
  - X59→X69 jump → cell placement gap
  - 30 logic levels → logic depth issue

This module encodes that diagnostic reasoning as structured rules,
which feed into the LLM prompt so the model reasons about the RIGHT cause.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class RootCauseType(Enum):
    """Physical mechanisms that cause timing failures."""
    PLACEMENT_DISTANCE = "placement_distance"       # Cells too far apart
    HIGH_FANOUT_SCATTER = "high_fanout_scatter"      # High-fanout net forces cell scatter
    LOGIC_DEPTH = "logic_depth"                      # Too many logic levels for clock period
    CARRY_CHAIN_BREAK = "carry_chain_break"          # Carry chain cells not co-located
    ROUTING_CONGESTION = "routing_congestion"        # Congestion forcing routing detours
    CLOCK_SKEW = "clock_skew"                        # CTS imbalance between endpoints
    CELL_SIZING = "cell_sizing"                      # Cells too weak for the load
    MACRO_PROXIMITY = "macro_proximity"              # Path blocked by macro placement
    CROSS_DOMAIN = "cross_domain"                    # Clock domain crossing
    FUNDAMENTALLY_IMPOSSIBLE = "impossible"           # Cannot meet timing at this frequency
    UNKNOWN = "unknown"


class Severity(Enum):
    """How hard is this to fix."""
    EASY = "easy"           # Parameter tweak likely sufficient
    MODERATE = "moderate"   # Needs targeted constraint changes
    HARD = "hard"           # May need floorplan restructuring
    IMPOSSIBLE = "impossible"  # Need to change clock frequency or RTL


@dataclass
class RootCauseAnalysis:
    """Structured diagnosis of a timing failure."""
    primary_cause: RootCauseType
    severity: Severity
    confidence: float                           # 0.0 - 1.0
    evidence: list[str] = field(default_factory=list)
    contributing_factors: list[RootCauseType] = field(default_factory=list)
    recommended_actions: list[str] = field(default_factory=list)
    escalation_needed: bool = False
    escalation_target: str = ""                 # "floorplan", "cts", "rtl", etc.

    def to_prompt_text(self) -> str:
        """Format for LLM consumption."""
        lines = [
            f"ROOT CAUSE: {self.primary_cause.value} (severity={self.severity.value}, "
            f"confidence={self.confidence:.0%})",
            f"EVIDENCE:",
        ]
        for e in self.evidence:
            lines.append(f"  - {e}")
        if self.contributing_factors:
            lines.append(f"CONTRIBUTING FACTORS: "
                         f"{', '.join(f.value for f in self.contributing_factors)}")
        lines.append(f"RECOMMENDED ACTIONS:")
        for a in self.recommended_actions:
            lines.append(f"  → {a}")
        if self.escalation_needed:
            lines.append(f"⚠ ESCALATION NEEDED: {self.escalation_target}")
        return "\n".join(lines)


def classify_from_path_metrics(
    slack_ns: float,
    data_path_delay_ns: float,
    route_pct: float,
    logic_pct: float,
    logic_levels: int,
    clock_period_ns: float,
    max_fanout: int,
    placement_span_x: int,
    placement_span_y: int,
    high_fanout_count: int,
    clock_skew_ns: float = 0.0,
    cell_type_counts: dict[str, int] | None = None,
) -> RootCauseAnalysis:
    """
    Classify root cause from parsed timing path metrics.

    This encodes the diagnostic reasoning of an experienced PD engineer.
    """
    cell_type_counts = cell_type_counts or {}
    causes: list[tuple[RootCauseType, float, str]] = []  # (cause, weight, evidence)

    # --- Rule 1: Route-dominated path → placement problem ---
    if route_pct > 70:
        weight = min(1.0, (route_pct - 70) / 20)  # Scales 70-90% → 0-1
        causes.append((
            RootCauseType.PLACEMENT_DISTANCE,
            weight,
            f"Route delay is {route_pct:.1f}% of path — cells are placed too far apart"
        ))

    # --- Rule 2: High fanout → scatter ---
    if max_fanout > 50:
        weight = min(1.0, (max_fanout - 50) / 100)
        causes.append((
            RootCauseType.HIGH_FANOUT_SCATTER,
            weight,
            f"Max fanout = {max_fanout} — high-fanout net forces placement scatter"
        ))
    if high_fanout_count > 3:
        causes.append((
            RootCauseType.HIGH_FANOUT_SCATTER,
            0.6,
            f"{high_fanout_count} nets with fanout > 20 on this path"
        ))

    # --- Rule 3: Logic depth vs clock period ---
    # Rough rule: each logic level ≈ 0.3-0.5ns in modern nodes
    min_achievable_ns = logic_levels * 0.3
    if min_achievable_ns > clock_period_ns * 0.85:
        weight = min(1.0, (min_achievable_ns - clock_period_ns * 0.85) / (clock_period_ns * 0.15))
        causes.append((
            RootCauseType.LOGIC_DEPTH,
            weight,
            f"{logic_levels} logic levels — minimum achievable delay ~{min_achievable_ns:.1f}ns "
            f"vs {clock_period_ns:.1f}ns period"
        ))

    # --- Rule 4: Carry chain cells ---
    carry_count = cell_type_counts.get("CARRY4", 0) + cell_type_counts.get("CARRY8", 0)
    if carry_count > 3 and placement_span_y > 20:
        causes.append((
            RootCauseType.CARRY_CHAIN_BREAK,
            0.7,
            f"{carry_count} carry cells spanning Y={placement_span_y} — "
            f"carry chain may not be vertically co-located"
        ))

    # --- Rule 5: Clock skew ---
    if abs(clock_skew_ns) > 0.5:
        causes.append((
            RootCauseType.CLOCK_SKEW,
            min(1.0, abs(clock_skew_ns) / 1.0),
            f"Clock skew = {clock_skew_ns:.3f}ns — CTS imbalance eating into margin"
        ))

    # --- Rule 6: Large placement span ---
    if placement_span_x > 40 or placement_span_y > 40:
        span = max(placement_span_x, placement_span_y)
        causes.append((
            RootCauseType.PLACEMENT_DISTANCE,
            min(1.0, span / 80),
            f"Placement span X={placement_span_x}, Y={placement_span_y} — "
            f"path crosses large physical distance"
        ))

    # --- Rule 7: Fundamentally impossible ---
    if data_path_delay_ns > clock_period_ns * 1.5:
        causes.append((
            RootCauseType.FUNDAMENTALLY_IMPOSSIBLE,
            0.9,
            f"Data path delay {data_path_delay_ns:.2f}ns is {data_path_delay_ns/clock_period_ns:.1f}x "
            f"the clock period — no placement/routing fix will help"
        ))

    # --- Pick primary cause ---
    if not causes:
        return RootCauseAnalysis(
            primary_cause=RootCauseType.UNKNOWN,
            severity=Severity.MODERATE,
            confidence=0.3,
            evidence=["No strong diagnostic signal — may need manual inspection"],
        )

    causes.sort(key=lambda c: c[1], reverse=True)
    primary = causes[0]
    secondary = [c[0] for c in causes[1:] if c[1] > 0.3]

    # Determine severity
    if primary[0] == RootCauseType.FUNDAMENTALLY_IMPOSSIBLE:
        severity = Severity.IMPOSSIBLE
    elif slack_ns < -2.0:
        severity = Severity.HARD
    elif slack_ns < -0.5:
        severity = Severity.MODERATE
    else:
        severity = Severity.EASY

    # Build recommended actions
    actions = _get_recommended_actions(primary[0], secondary, route_pct, max_fanout, logic_levels)

    # Escalation
    escalation = False
    escalation_target = ""
    if primary[0] == RootCauseType.FUNDAMENTALLY_IMPOSSIBLE:
        escalation = True
        escalation_target = "rtl_or_constraints"
    elif primary[0] == RootCauseType.MACRO_PROXIMITY:
        escalation = True
        escalation_target = "floorplan"
    elif severity == Severity.HARD and primary[0] == RootCauseType.PLACEMENT_DISTANCE:
        escalation = True
        escalation_target = "floorplan"

    return RootCauseAnalysis(
        primary_cause=primary[0],
        severity=severity,
        confidence=primary[1],
        evidence=[c[2] for c in causes],
        contributing_factors=secondary,
        recommended_actions=actions,
        escalation_needed=escalation,
        escalation_target=escalation_target,
    )


def _get_recommended_actions(
    primary: RootCauseType,
    secondary: list[RootCauseType],
    route_pct: float,
    max_fanout: int,
    logic_levels: int,
) -> list[str]:
    """Generate specific recommended actions based on root cause."""
    actions = []

    if primary == RootCauseType.PLACEMENT_DISTANCE:
        actions.append("Increase PLACE_DENSITY to pull cells closer together")
        actions.append("Add placement region constraint for critical path endpoints")
        if route_pct > 80:
            actions.append("Consider increasing CORE_UTILIZATION to reduce die area and wirelength")

    elif primary == RootCauseType.HIGH_FANOUT_SCATTER:
        actions.append(f"Add max_fanout constraint (currently {max_fanout}) — "
                       f"use buffer tree to reduce fanout")
        actions.append("Add placement group for cells driven by high-fanout net")

    elif primary == RootCauseType.LOGIC_DEPTH:
        actions.append(f"{logic_levels} logic levels — consider retiming or pipeline insertion (RTL change)")
        actions.append("If RTL is fixed: relax clock period or accept this path as false path")

    elif primary == RootCauseType.CARRY_CHAIN_BREAK:
        actions.append("Ensure carry chain cells are placed in same column (add placement constraint)")
        actions.append("Reduce PLACE_DENSITY slightly to give carry chains room to stay contiguous")

    elif primary == RootCauseType.CLOCK_SKEW:
        actions.append("Reduce CTS_BUF_DISTANCE for tighter clock tree")
        actions.append("Increase CTS_CLUSTER_SIZE to balance clock tree better")

    elif primary == RootCauseType.FUNDAMENTALLY_IMPOSSIBLE:
        actions.append("ESCALATE: This path cannot meet timing — need RTL change or relaxed constraint")
        actions.append("Check if path is a false path or multi-cycle path")

    # Cross-cause actions
    if RootCauseType.CLOCK_SKEW in secondary:
        actions.append("Also address clock skew — tighten CTS parameters")

    return actions

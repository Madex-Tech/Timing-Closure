"""
CCR Resolver — deterministic 4-component causal scoring.

Given a SEGDiff (structural delta) and the current SEGRun, produces
ranked CausalEdges linking each DiffEvent to affected timing degradations.

Scoring formula (Section 4):
  score = w1 * proximity + w2 * magnitude + w3 * breadth + w4 * precedent

All weights are fixed, tunable via config but NOT learned.
Zero ML. Deterministic. Same inputs → same ranking.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from src.seg.graph import EdgeType, NodeType, SEGRun
from src.seg.diff import DiffEvent, DiffEventType, SEGDiff

logger = logging.getLogger(__name__)


# --- Scoring weights (tunable, not learned) ---
DEFAULT_WEIGHTS = {
    "proximity": 0.35,
    "magnitude": 0.30,
    "breadth": 0.20,
    "precedent": 0.15,
}


@dataclass
class CausalEdge:
    """
    A scored link: DiffEvent → timing degradation.

    This is the atomic output of CCR. It says:
    "This change (diff_event) caused this timing degradation (path_key)
     with this confidence score, and here's the evidence."
    """
    diff_event: DiffEvent
    path_key: str                   # Key of the degraded timing path
    rank: int = 0                   # 1 = most likely cause

    # 4-component scores (each 0.0 to 1.0)
    proximity_score: float = 0.0    # How close is the change to the path?
    magnitude_score: float = 0.0    # How big was the change vs the degradation?
    breadth_score: float = 0.0      # How many paths does this change affect?
    precedent_score: float = 0.0    # Has this pattern caused issues before?

    # Composite
    total_score: float = 0.0

    # Evidence trail (human-readable)
    evidence: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        """For Failure Atlas pattern matching."""
        return f"{self.diff_event.fingerprint}=>{self.path_key}"


@dataclass
class CCRResult:
    """Complete CCR output for a run pair."""
    baseline_run_id: str
    current_run_id: str
    causal_edges: list[CausalEdge] = field(default_factory=list)
    diff: SEGDiff | None = None

    # Summary
    total_degraded_paths: int = 0
    total_diff_events: int = 0
    top_cause_description: str = ""

    def get_edges_for_path(self, path_key: str) -> list[CausalEdge]:
        """Get all causal edges explaining a specific path's degradation."""
        return sorted(
            [e for e in self.causal_edges if e.path_key == path_key],
            key=lambda e: e.rank,
        )

    def get_top_causes(self, n: int = 5) -> list[CausalEdge]:
        """Get the top N causal edges across all paths."""
        return sorted(self.causal_edges, key=lambda e: e.total_score, reverse=True)[:n]

    def to_diagnosis_text(self) -> str:
        """
        Human-readable diagnosis for the optimization layer.
        This is what the LLM receives — scored, ranked, evidence-backed.
        """
        lines = [
            f"=== CCR Diagnosis: {self.baseline_run_id} → {self.current_run_id} ===",
            f"Degraded paths: {self.total_degraded_paths}",
            f"Diff events analyzed: {self.total_diff_events}",
            "",
        ]

        if not self.causal_edges:
            lines.append("No causal links found. Timing change may be due to")
            lines.append("global effects (congestion, optimization noise).")
            return "\n".join(lines)

        lines.append("--- Ranked Root Causes ---")
        seen_events = set()
        for edge in self.get_top_causes(10):
            event_fp = edge.diff_event.fingerprint
            if event_fp in seen_events:
                continue
            seen_events.add(event_fp)

            lines.append(f"\n#{edge.rank} [score={edge.total_score:.3f}]")
            lines.append(f"  Change: {edge.diff_event.description}")
            lines.append(f"  Scores: prox={edge.proximity_score:.2f} "
                         f"mag={edge.magnitude_score:.2f} "
                         f"breadth={edge.breadth_score:.2f} "
                         f"prec={edge.precedent_score:.2f}")
            for ev in edge.evidence:
                lines.append(f"  Evidence: {ev}")

        return "\n".join(lines)


def resolve(
    baseline: SEGRun,
    current: SEGRun,
    diff: SEGDiff,
    failure_atlas: Any | None = None,
    weights: dict[str, float] | None = None,
) -> CCRResult:
    """
    Run CCR: deterministic causal attribution.

    Steps:
      1. Identify degraded paths from diff
      2. For each degraded path, enumerate candidate diff events
      3. Score each (event, path) pair with 4-component formula
      4. Rank and emit CausalEdges
    """
    w = weights or DEFAULT_WEIGHTS
    result = CCRResult(
        baseline_run_id=baseline.run_id,
        current_run_id=current.run_id,
        diff=diff,
        total_diff_events=len(diff.events),
    )

    # Step 1: Get all degraded paths
    degraded_events = diff.get_events_by_type(DiffEventType.TIMING_DEGRADED)
    result.total_degraded_paths = len(degraded_events)

    if not degraded_events:
        logger.info("CCR: No timing degradations found")
        return result

    # Collect non-timing diff events (potential causes)
    cause_candidates = [
        e for e in diff.events
        if e.event_type not in (DiffEventType.TIMING_DEGRADED,
                                DiffEventType.TIMING_IMPROVED)
    ]

    if not cause_candidates:
        logger.info("CCR: Degradations found but no candidate causes")
        return result

    # Step 2-3: For each degraded path, score all candidates
    all_edges: list[CausalEdge] = []

    for deg_event in degraded_events:
        path_key = deg_event.node_key
        path_node = current.nodes.get(path_key)
        if not path_node:
            continue

        degradation_magnitude = deg_event.magnitude  # ns of slack loss

        for candidate in cause_candidates:
            edge = _score_candidate(
                candidate=candidate,
                path_key=path_key,
                path_node_props=path_node.properties,
                degradation_magnitude=degradation_magnitude,
                current=current,
                all_degraded=[d.node_key for d in degraded_events],
                cause_candidates=cause_candidates,
                failure_atlas=failure_atlas,
                weights=w,
            )
            if edge.total_score > 0.05:  # Minimum relevance threshold
                all_edges.append(edge)
                candidate.affected_path_keys.append(path_key)

    # Step 4: Rank
    all_edges.sort(key=lambda e: e.total_score, reverse=True)
    for rank, edge in enumerate(all_edges, 1):
        edge.rank = rank

    result.causal_edges = all_edges

    if all_edges:
        result.top_cause_description = all_edges[0].diff_event.description

    logger.info(
        f"CCR: {len(all_edges)} causal edges, "
        f"top score={all_edges[0].total_score:.3f}" if all_edges else "CCR: no edges"
    )

    return result


def _score_candidate(
    candidate: DiffEvent,
    path_key: str,
    path_node_props: dict,
    degradation_magnitude: float,
    current: SEGRun,
    all_degraded: list[str],
    cause_candidates: list[DiffEvent],
    failure_atlas: Any | None,
    weights: dict[str, float],
) -> CausalEdge:
    """
    Score a single (candidate_event, degraded_path) pair.

    4-component deterministic scoring:
      1. Topological proximity
      2. Local timing impact magnitude
      3. Explanatory breadth
      4. Historical precedent (from Failure Atlas)
    """
    evidence = []

    # --- Component 1: Topological Proximity ---
    proximity = _compute_proximity(
        candidate.node_key, path_key, current, evidence
    )

    # --- Component 2: Magnitude ---
    magnitude = _compute_magnitude(
        candidate, degradation_magnitude, evidence
    )

    # --- Component 3: Explanatory Breadth ---
    breadth = _compute_breadth(
        candidate, all_degraded, current, evidence
    )

    # --- Component 4: Historical Precedent ---
    precedent = _compute_precedent(
        candidate, failure_atlas, evidence
    )

    # --- Composite score ---
    total = (
        weights["proximity"] * proximity
        + weights["magnitude"] * magnitude
        + weights["breadth"] * breadth
        + weights["precedent"] * precedent
    )

    return CausalEdge(
        diff_event=candidate,
        path_key=path_key,
        proximity_score=proximity,
        magnitude_score=magnitude,
        breadth_score=breadth,
        precedent_score=precedent,
        total_score=total,
        evidence=evidence,
    )


def _compute_proximity(
    candidate_key: str,
    path_key: str,
    graph: SEGRun,
    evidence: list[str],
) -> float:
    """
    Component 1: How topologically close is the changed object to the path?

    Scoring:
      - Object is ON the path (traversed): 1.0
      - Object is a constraint that constrains a path object: 0.8
      - Object drives/loads a path object (1 hop): 0.6
      - Object is 2 hops away: 0.3
      - Otherwise: 0.1 (global effect)
    """
    # Get design objects on this path
    path_objects = set()
    trav_edges = graph.get_edges_from(path_key, EdgeType.TRAVERSES)
    for e in trav_edges:
        path_objects.add(e.target_id)

    # Direct hit: candidate is on the path
    if candidate_key in path_objects:
        evidence.append(f"Changed object {candidate_key} is directly on the timing path")
        return 1.0

    # Check if candidate constrains a path object
    constraint_edges = graph.get_edges_from(candidate_key, EdgeType.CONSTRAINS)
    constrained_targets = {e.target_id for e in constraint_edges}
    if constrained_targets & path_objects:
        overlap = constrained_targets & path_objects
        evidence.append(f"Constraint applies to path objects: {', '.join(list(overlap)[:3])}")
        return 0.8

    # Check 1-hop connectivity (drives/loads)
    drive_edges = graph.get_edges_from(candidate_key, EdgeType.DRIVES)
    load_edges = graph.get_edges_from(candidate_key, EdgeType.LOADS)
    neighbors = {e.target_id for e in drive_edges} | {e.target_id for e in load_edges}

    # Also check incoming
    drive_to = graph.get_edges_to(candidate_key, EdgeType.DRIVES)
    load_to = graph.get_edges_to(candidate_key, EdgeType.LOADS)
    neighbors |= {e.source_id for e in drive_to} | {e.source_id for e in load_to}

    if neighbors & path_objects:
        evidence.append(f"Changed object is 1 hop from path objects")
        return 0.6

    # Check 2-hop connectivity
    two_hop = set()
    for n in neighbors:
        n_drive = graph.get_edges_from(n, EdgeType.DRIVES)
        n_load = graph.get_edges_from(n, EdgeType.LOADS)
        two_hop |= {e.target_id for e in n_drive} | {e.target_id for e in n_load}

    if two_hop & path_objects:
        evidence.append(f"Changed object is 2 hops from path objects")
        return 0.3

    # Hierarchical proximity fallback
    cand_parts = candidate_key.split("/")
    path_parts = path_key.split("/")
    common = 0
    for a, b in zip(cand_parts, path_parts):
        if a == b:
            common += 1
        else:
            break
    if common > 0:
        score = min(0.2, 0.05 * common)
        evidence.append(f"Shares {common} hierarchy levels with path")
        return score

    evidence.append("No direct topological link — global effect")
    return 0.1


def _compute_magnitude(
    candidate: DiffEvent,
    degradation_ns: float,
    evidence: list[str],
) -> float:
    """
    Component 2: Does the size of the change explain the degradation?

    Scoring based on ratio of change magnitude to timing degradation.
    """
    if degradation_ns <= 0:
        return 0.0

    change_mag = candidate.magnitude

    # Placement change: convert distance to estimated delay impact
    if candidate.event_type == DiffEventType.PLACEMENT_CHANGED:
        # Rough model: 1 unit placement ≈ 0.001ns wire delay
        estimated_delay_impact = change_mag * 0.001
        ratio = min(estimated_delay_impact / degradation_ns, 2.0)
        score = min(1.0, ratio)
        if score > 0.3:
            evidence.append(
                f"Placement move of {change_mag:.0f} units could account for "
                f"~{estimated_delay_impact:.3f}ns of {degradation_ns:.3f}ns degradation"
            )
        return score

    # Fanout change
    if candidate.event_type == DiffEventType.FANOUT_CHANGED:
        fo_before = candidate.properties_before.get("fanout", 1)
        fo_after = candidate.properties_after.get("fanout", 1)
        if fo_before > 0:
            ratio = fo_after / fo_before
            score = min(1.0, (ratio - 1.0) * 0.5) if ratio > 1 else 0.2
            evidence.append(f"Fanout changed {fo_before}→{fo_after} (×{ratio:.1f})")
            return max(0.0, score)
        return 0.3

    # Cell type change: significant by nature
    if candidate.event_type == DiffEventType.CELL_TYPE_CHANGED:
        evidence.append(
            f"Cell type changed: {candidate.properties_before.get('cell_type')} → "
            f"{candidate.properties_after.get('cell_type')}"
        )
        return 0.7

    # Constraint changes are inherently high-magnitude
    if candidate.event_type in (DiffEventType.CONSTRAINT_ADDED,
                                DiffEventType.CONSTRAINT_REMOVED,
                                DiffEventType.CONSTRAINT_MODIFIED):
        evidence.append(f"Constraint change: {candidate.description}")
        return 0.8

    # Generic: use raw magnitude if available
    if change_mag > 0 and degradation_ns > 0:
        ratio = min(change_mag / degradation_ns, 2.0)
        return min(1.0, ratio * 0.5)

    return 0.2


def _compute_breadth(
    candidate: DiffEvent,
    all_degraded_paths: list[str],
    graph: SEGRun,
    evidence: list[str],
) -> float:
    """
    Component 3: How many degraded paths does this change plausibly affect?

    Higher breadth = more likely to be a systemic cause.
    But if it affects ALL paths, it might just be noise.
    """
    if not all_degraded_paths:
        return 0.0

    affected_count = 0
    for path_key in all_degraded_paths:
        path_objects = set()
        trav_edges = graph.get_edges_from(path_key, EdgeType.TRAVERSES)
        for e in trav_edges:
            path_objects.add(e.target_id)

        # Direct or 1-hop connection
        if candidate.node_key in path_objects:
            affected_count += 1
            continue

        neighbors = set()
        for et in (EdgeType.DRIVES, EdgeType.LOADS):
            for e in graph.get_edges_from(candidate.node_key, et):
                neighbors.add(e.target_id)
            for e in graph.get_edges_to(candidate.node_key, et):
                neighbors.add(e.source_id)

        if neighbors & path_objects:
            affected_count += 1

    total = len(all_degraded_paths)
    if total == 0:
        return 0.0

    fraction = affected_count / total

    # Sweet spot: affects multiple but not all paths
    if 0.2 <= fraction <= 0.8:
        score = 0.6 + 0.4 * fraction
        evidence.append(f"Affects {affected_count}/{total} degraded paths ({fraction:.0%})")
    elif fraction > 0.8:
        score = 0.5  # Too broad — likely noise
        evidence.append(f"Affects {affected_count}/{total} paths — possibly too broad")
    else:
        score = fraction * 3  # Linear ramp for low coverage
        if affected_count > 0:
            evidence.append(f"Affects {affected_count}/{total} degraded paths")

    return min(1.0, score)


def _compute_precedent(
    candidate: DiffEvent,
    failure_atlas: Any | None,
    evidence: list[str],
) -> float:
    """
    Component 4: Has this pattern caused timing failures before?

    Looks up the candidate's fingerprint in the Failure Atlas.
    If no atlas available, returns neutral score (0.5).
    """
    if failure_atlas is None:
        return 0.5  # Neutral — no historical data

    fingerprint = candidate.fingerprint

    # Query failure atlas (interface defined in Task #3)
    match = None
    if hasattr(failure_atlas, "lookup"):
        match = failure_atlas.lookup(fingerprint)

    if match is None:
        evidence.append("No historical precedent found")
        return 0.3

    # Match found
    confidence = getattr(match, "confidence", 0.5)
    occurrences = getattr(match, "occurrences", 1)

    score = min(1.0, confidence * (1.0 + 0.1 * min(occurrences, 10)))
    evidence.append(
        f"Historical precedent: seen {occurrences} times, "
        f"confidence={confidence:.2f}"
    )
    return score

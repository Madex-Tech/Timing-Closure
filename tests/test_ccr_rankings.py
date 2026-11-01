from src.ccr.resolver import CCRResult, CausalEdge, resolve
from src.seg.diff import DiffEvent, DiffEventType, SEGDiff
from src.seg.graph import CanonicalID, NodeType, SEGNode, SEGRun


def _event(node_key: str, description: str) -> DiffEvent:
    return DiffEvent(
        event_type=DiffEventType.PLACEMENT_CHANGED,
        node_key=node_key,
        node_type=NodeType.CELL,
        description=description,
        magnitude=10.0,
    )


def test_cause_rankings_aggregate_unique_changes_and_preserve_path_support():
    shared = _event("top/u_a", "u_a moved")
    other = _event("top/u_b", "u_b moved")
    result = CCRResult(
        baseline_run_id="baseline",
        current_run_id="current",
        causal_edges=[
            CausalEdge(
                diff_event=shared,
                path_key="path_1",
                total_score=0.70,
                proximity_score=0.8,
                magnitude_score=0.6,
                breadth_score=0.5,
                precedent_score=0.5,
                evidence=["direct path overlap"],
            ),
            CausalEdge(
                diff_event=shared,
                path_key="path_2",
                total_score=0.55,
                proximity_score=0.4,
                magnitude_score=0.6,
                breadth_score=0.7,
                precedent_score=0.5,
                evidence=["shared hierarchy"],
            ),
            CausalEdge(
                diff_event=other,
                path_key="path_2",
                total_score=0.60,
                proximity_score=0.6,
                magnitude_score=0.6,
                breadth_score=0.5,
                precedent_score=0.5,
                evidence=["near path"],
            ),
        ],
        total_degraded_paths=2,
        total_diff_events=5,
        candidate_cause_count=2,
    )

    rankings = result.get_cause_rankings()

    assert result.analysis_status == "ranked"
    assert len(rankings) == 2
    assert rankings[0]["node_key"] == "top/u_a"
    assert rankings[0]["rank"] == 1
    assert rankings[0]["score"] == 0.70
    assert rankings[0]["supporting_path_count"] == 2
    assert rankings[0]["affected_paths"] == ["path_1", "path_2"]
    assert rankings[0]["component_scores"]["proximity"] == 0.8
    assert rankings[0]["evidence"] == ["direct path overlap", "shared hierarchy"]
    assert rankings[1]["rank"] == 2


def test_ccr_status_distinguishes_no_degradation_from_no_ranked_causes():
    no_degradation = CCRResult("a", "b", total_degraded_paths=0)
    no_candidates = CCRResult("a", "b", total_degraded_paths=1)
    no_ranked = CCRResult("a", "b", total_degraded_paths=1, candidate_cause_count=2)

    assert no_degradation.analysis_status == "no_degradation"
    assert no_candidates.analysis_status == "no_candidate_causes"
    assert no_ranked.analysis_status == "no_ranked_causes"


def test_resolver_filters_timing_symptoms_and_report_membership_from_causes():
    baseline = SEGRun("baseline", "test", "opensta", "test", "2026-01-01T00:00:00Z")
    current = SEGRun("current", "test", "opensta", "test", "2026-01-01T00:00:00Z")
    path = SEGNode(
        id=CanonicalID("timing_paths", "path_0"),
        node_type=NodeType.TIMING_PATH,
        properties={"startpoint": "source/Q", "endpoint": "sink/D", "slack_ns": -0.2},
    )
    current.add_node(path)
    current.add_node(SEGNode(
        id=CanonicalID("constraints", "place_density"),
        node_type=NodeType.CONSTRAINT,
        properties={"constraint_type": "physical_parameter", "value": "0.70"},
    ))

    diff = SEGDiff("baseline", "current", events=[
        DiffEvent(
            DiffEventType.TIMING_DEGRADED,
            path.key,
            NodeType.TIMING_PATH,
            "Observed slack loss",
            magnitude=0.2,
        ),
        DiffEvent(
            DiffEventType.NODE_MODIFIED,
            path.key,
            NodeType.TIMING_PATH,
            "Path slack changed",
        ),
        DiffEvent(
            DiffEventType.NODE_ADDED,
            "design/new_buffer",
            NodeType.CELL,
            "Cell appeared in reported paths",
        ),
        DiffEvent(
            DiffEventType.NODE_MODIFIED,
            "design/u1",
            NodeType.CELL,
            "Unclassified property change",
        ),
        DiffEvent(
            DiffEventType.CONSTRAINT_MODIFIED,
            "constraints/place_density",
            NodeType.CONSTRAINT,
            "Constraint modified: placement density 0.70 to 0.75",
            properties_before={"value": "0.70"},
            properties_after={"value": "0.75"},
        ),
    ])

    result = resolve(baseline, current, diff)

    assert result.analysis_status == "ranked"
    assert result.candidate_cause_count == 1
    assert result.candidate_exclusion_counts == {
        "timing_path_observation": 2,
        "sampled_graph_membership": 1,
        "unsupported_change_type": 1,
    }
    assert [item["node_key"] for item in result.get_cause_rankings()] == [
        "constraints/place_density",
    ]

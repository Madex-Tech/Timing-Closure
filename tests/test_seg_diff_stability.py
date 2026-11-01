from src.seg.diff import DiffEventType, compute_diff
from src.seg.graph import CanonicalID, EdgeType, NodeType, SEGEdge, SEGNode, SEGRun


def _run(run_id, paths):
    run = SEGRun(
        run_id=run_id,
        design_name="test",
        tool="opensta",
        tool_version="test",
        timestamp="2026-01-01T00:00:00Z",
    )
    for index, (slack, cells) in enumerate(paths):
        path_id = CanonicalID("timing_paths", f"path_{index}")
        run.add_node(SEGNode(
            id=path_id,
            node_type=NodeType.TIMING_PATH,
            properties={
                "startpoint": "source/Q",
                "endpoint": "sink/D",
                "path_group": "core_clock",
                "path_type": "max",
                "slack_ns": slack,
            },
        ))
        for order, cell in enumerate(cells):
            cell_id = CanonicalID("design", cell)
            if run.get_node(cell_id.key) is None:
                run.add_node(SEGNode(
                    id=cell_id,
                    node_type=NodeType.CELL,
                    properties={"cell_type": "BUF_X1"},
                ))
            run.add_edge(SEGEdge(
                source_id=path_id.key,
                target_id=cell_id.key,
                edge_type=EdgeType.TRAVERSES,
                properties={"order": order, "edge_polarity": "r"},
            ))
    return run


def test_diff_matches_duplicate_endpoint_paths_by_structure_not_report_order():
    baseline = _run("baseline", [
        (0.40, ["path_a", "path_a_end"]),
        (0.20, ["path_b", "path_b_end"]),
    ])
    current = _run("current", [
        (0.15, ["path_b", "path_b_end"]),
        (0.45, ["path_a", "path_a_end"]),
    ])

    diff = compute_diff(baseline, current)

    degraded = diff.get_events_by_type(DiffEventType.TIMING_DEGRADED)
    improved = diff.get_events_by_type(DiffEventType.TIMING_IMPROVED)
    assert len(degraded) == 1
    assert degraded[0].properties_before["slack_ns"] == 0.20
    assert degraded[0].properties_after["slack_ns"] == 0.15
    assert len(improved) == 1
    assert improved[0].properties_before["slack_ns"] == 0.40
    assert improved[0].properties_after["slack_ns"] == 0.45
    assert not [
        event for event in diff.events
        if event.event_type == DiffEventType.NODE_MODIFIED
        and event.node_type == NodeType.TIMING_PATH
    ]

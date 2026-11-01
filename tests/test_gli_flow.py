"""
End-to-end dry-run test for the GLI-FLOW pipeline.

Tests the full stack with synthetic Vivado-like data:
  SEG build → SEG diff → CCR score → Failure Atlas → Optimization
"""

import sys
import os

# Add project root to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.seg.graph import (
    CanonicalID, ConstraintType, EdgeType, NodeType,
    SEGEdge, SEGNode, SEGRun,
)
from src.seg.diff import DiffEventType, compute_diff
from src.ccr.resolver import resolve as ccr_resolve
from src.ccr.failure_atlas import FailureAtlas
from src.optimization.optimizer import GroundedOptimizer
from src.gli_flow import GLIFlowPipeline, GLIFlowResult


def build_synthetic_seg(
    run_id: str,
    wns_ns: float,
    cell_placements: dict[str, tuple[int, int]] | None = None,
    fanouts: dict[str, int] | None = None,
) -> SEGRun:
    """Build a synthetic SEG for testing."""
    seg = SEGRun(
        run_id=run_id,
        design_name="test_ibex",
        tool="vivado",
        tool_version="2025.2",
        timestamp="2026-07-16T00:00:00Z",
    )
    seg.clock_period_ns = 10.0
    seg.wns_ns = wns_ns

    # Default placements
    if cell_placements is None:
        cell_placements = {
            "alu/add_reg": (10, 20),
            "alu/result_reg": (12, 22),
            "ctrl/state_reg": (50, 60),
            "ctrl/next_state": (52, 62),
            "decoder/instr_reg": (30, 40),
        }

    # Default fanouts
    if fanouts is None:
        fanouts = {
            "nets/clk_net": 100,
            "nets/reset_net": 50,
            "nets/data_bus": 8,
        }

    # Add cell nodes
    for name, (x, y) in cell_placements.items():
        hier, inst = name.rsplit("/", 1)
        cid = CanonicalID(hierarchy=hier, instance=inst)
        seg.add_node(SEGNode(
            id=cid,
            node_type=NodeType.CELL,
            properties={"cell_type": "FDRE", "x": x, "y": y},
        ))

    # Add net nodes
    for name, fo in fanouts.items():
        hier, inst = name.rsplit("/", 1)
        nid = CanonicalID(hierarchy=hier, instance=inst)
        seg.add_node(SEGNode(
            id=nid,
            node_type=NodeType.NET,
            properties={"fanout": fo},
        ))

    # Add clock constraint
    clk_id = CanonicalID(hierarchy="constraints", instance="sys_clk")
    seg.add_node(SEGNode(
        id=clk_id,
        node_type=NodeType.CONSTRAINT,
        properties={
            "constraint_type": ConstraintType.CLOCK_DEF.value,
            "period_ns": 10.0,
        },
    ))

    # Add timing paths
    path1_id = CanonicalID(hierarchy="timing_paths", instance="path_0")
    seg.add_node(SEGNode(
        id=path1_id,
        node_type=NodeType.TIMING_PATH,
        properties={
            "startpoint": "alu/add_reg",
            "endpoint": "alu/result_reg",
            "slack_ns": wns_ns,
            "arrival_ns": 10.0 - wns_ns,
            "required_ns": 10.0,
            "logic_levels": 5,
            "data_delay_ns": 10.0 - wns_ns,
            "logic_delay_ns": 4.0,
            "route_delay_ns": 6.0 - wns_ns,
        },
    ))

    path2_id = CanonicalID(hierarchy="timing_paths", instance="path_1")
    seg.add_node(SEGNode(
        id=path2_id,
        node_type=NodeType.TIMING_PATH,
        properties={
            "startpoint": "ctrl/state_reg",
            "endpoint": "ctrl/next_state",
            "slack_ns": wns_ns + 0.5,
            "arrival_ns": 9.5 - wns_ns,
            "required_ns": 10.0,
            "logic_levels": 3,
            "data_delay_ns": 9.5 - wns_ns,
            "logic_delay_ns": 3.0,
            "route_delay_ns": 6.5 - wns_ns,
        },
    ))

    # Add traversal edges (path → cells)
    seg.add_edge(SEGEdge(
        source_id=path1_id.key, target_id="alu/add_reg",
        edge_type=EdgeType.TRAVERSES, properties={"order": 0, "incr_delay_ns": 0.5},
    ))
    seg.add_edge(SEGEdge(
        source_id=path1_id.key, target_id="alu/result_reg",
        edge_type=EdgeType.TRAVERSES, properties={"order": 1, "incr_delay_ns": 0.8},
    ))
    seg.add_edge(SEGEdge(
        source_id=path2_id.key, target_id="ctrl/state_reg",
        edge_type=EdgeType.TRAVERSES, properties={"order": 0, "incr_delay_ns": 0.4},
    ))
    seg.add_edge(SEGEdge(
        source_id=path2_id.key, target_id="ctrl/next_state",
        edge_type=EdgeType.TRAVERSES, properties={"order": 1, "incr_delay_ns": 0.6},
    ))

    # Drive/load edges
    seg.add_edge(SEGEdge(
        source_id="alu/add_reg", target_id="nets/data_bus",
        edge_type=EdgeType.DRIVES, properties={},
    ))
    seg.add_edge(SEGEdge(
        source_id="nets/data_bus", target_id="alu/result_reg",
        edge_type=EdgeType.LOADS, properties={},
    ))

    seg.total_paths = 2
    seg.violating_paths = 2 if wns_ns < 0 else (1 if wns_ns + 0.5 < 0 else 0)
    seg.tns_ns = min(0, wns_ns) + min(0, wns_ns + 0.5)

    seg.validate()
    seg.compute_checksum()

    return seg


def test_seg_build_and_validate():
    """Test: SEG builds correctly and passes validation."""
    print("=" * 60)
    print("TEST 1: SEG Build & Validate")
    print("=" * 60)

    seg = build_synthetic_seg("baseline_001", wns_ns=-1.5)

    print(f"  Nodes: {len(seg.nodes)}")
    print(f"  Edges: {len(seg.edges)}")
    print(f"  WNS: {seg.wns_ns:.3f}ns")
    print(f"  Checksum: {seg.checksum[:16]}...")

    errors = seg.validate()
    assert len(errors) == 0, f"Validation errors: {errors}"
    print(f"  Validation: PASS (0 errors)")

    # Determinism check
    checksum1 = seg.compute_checksum()
    checksum2 = seg.compute_checksum()
    assert checksum1 == checksum2, "Checksum not deterministic!"
    print(f"  Determinism: PASS (checksums match)")
    print()


def test_seg_diff():
    """Test: SEG diff detects changes between runs."""
    print("=" * 60)
    print("TEST 2: SEG Diff")
    print("=" * 60)

    baseline = build_synthetic_seg("baseline_001", wns_ns=-1.5)

    # Current run: cells moved, fanout changed, timing degraded
    current = build_synthetic_seg(
        "current_001",
        wns_ns=-2.0,
        cell_placements={
            "alu/add_reg": (10, 20),
            "alu/result_reg": (30, 50),   # Moved far away!
            "ctrl/state_reg": (50, 60),
            "ctrl/next_state": (52, 62),
            "decoder/instr_reg": (30, 40),
        },
        fanouts={
            "nets/clk_net": 100,
            "nets/reset_net": 80,    # Fanout increased
            "nets/data_bus": 8,
        },
    )

    diff = compute_diff(baseline, current)

    print(f"  Nodes added: {diff.nodes_added}")
    print(f"  Nodes removed: {diff.nodes_removed}")
    print(f"  Nodes modified: {diff.nodes_modified}")
    print(f"  Paths degraded: {diff.paths_degraded}")
    print(f"  Paths improved: {diff.paths_improved}")
    print(f"  Total events: {len(diff.events)}")

    assert diff.nodes_modified > 0, "Should detect modified nodes"
    assert diff.paths_degraded > 0, "Should detect timing degradation"

    print("\n  Events:")
    for e in diff.events:
        print(f"    [{e.event_type.value}] {e.description[:70]}")

    print(f"\n  Diff: PASS")
    print()


def test_ccr_scoring():
    """Test: CCR produces ranked causal edges."""
    print("=" * 60)
    print("TEST 3: CCR Causal Scoring")
    print("=" * 60)

    baseline = build_synthetic_seg("baseline_001", wns_ns=-1.5)
    current = build_synthetic_seg(
        "current_001",
        wns_ns=-2.0,
        cell_placements={
            "alu/add_reg": (10, 20),
            "alu/result_reg": (30, 50),
            "ctrl/state_reg": (50, 60),
            "ctrl/next_state": (52, 62),
            "decoder/instr_reg": (30, 40),
        },
        fanouts={
            "nets/clk_net": 100,
            "nets/reset_net": 80,
            "nets/data_bus": 8,
        },
    )

    diff = compute_diff(baseline, current)
    ccr = ccr_resolve(baseline, current, diff)

    print(f"  Degraded paths: {ccr.total_degraded_paths}")
    print(f"  Diff events: {ccr.total_diff_events}")
    print(f"  Causal edges: {len(ccr.causal_edges)}")
    print(f"  Top cause: {ccr.top_cause_description[:60]}")

    assert len(ccr.causal_edges) > 0, "Should find causal edges"

    print("\n  Ranked causes:")
    for edge in ccr.get_top_causes(5):
        print(f"    #{edge.rank} [score={edge.total_score:.3f}] "
              f"prox={edge.proximity_score:.2f} mag={edge.magnitude_score:.2f} "
              f"breadth={edge.breadth_score:.2f} prec={edge.precedent_score:.2f}")
        print(f"      {edge.diff_event.description[:70]}")
        for ev in edge.evidence[:2]:
            print(f"      → {ev[:70]}")

    print(f"\n  CCR: PASS")
    print()


def test_failure_atlas():
    """Test: Failure Atlas records and retrieves patterns."""
    print("=" * 60)
    print("TEST 4: Failure Atlas")
    print("=" * 60)

    atlas = FailureAtlas(project="test_ibex")

    # Record some patterns
    atlas.record("placement_changed::cell::placement_change",
                 "Cell moved far from path", ["path_0"])
    atlas.record("fanout_changed::net::fanout:large",
                 "Fanout increased to 80", ["path_0", "path_1"])
    atlas.record("placement_changed::cell::placement_change",
                 "Another placement move", ["path_1"])

    print(f"  Entries: {len(atlas)}")
    print(f"  Summary: {atlas.summary()}")

    # Lookup
    match = atlas.lookup("placement_changed::cell::placement_change")
    assert match is not None, "Should find placement pattern"
    assert match.occurrences == 2, f"Should have 2 occurrences, got {match.occurrences}"
    print(f"  Lookup 'placement_change': {match.occurrences} occurrences")

    # Confirm
    atlas.confirm("placement_changed::cell::placement_change",
                  recommended_action="Increase PLACE_DENSITY")
    confirmed = atlas.get_confirmed()
    assert len(confirmed) == 1, "Should have 1 confirmed entry"
    print(f"  Confirmed entries: {len(confirmed)}")
    print(f"  Recommended action: {confirmed[0].recommended_action}")

    print(f"\n  Failure Atlas: PASS")
    print()


def test_grounded_optimizer():
    """Test: Optimizer produces fixes grounded in CCR output."""
    print("=" * 60)
    print("TEST 5: Grounded Optimizer (deterministic fallback)")
    print("=" * 60)

    baseline = build_synthetic_seg("baseline_001", wns_ns=-1.5)
    current = build_synthetic_seg(
        "current_001",
        wns_ns=-2.0,
        cell_placements={
            "alu/add_reg": (10, 20),
            "alu/result_reg": (30, 50),
            "ctrl/state_reg": (50, 60),
            "ctrl/next_state": (52, 62),
            "decoder/instr_reg": (30, 40),
        },
        fanouts={
            "nets/clk_net": 100,
            "nets/reset_net": 80,
            "nets/data_bus": 8,
        },
    )

    diff = compute_diff(baseline, current)
    ccr = ccr_resolve(baseline, current, diff)

    # No LLM — uses deterministic fallback
    optimizer = GroundedOptimizer(auto_discover=False)
    plan = optimizer.optimize(ccr_result=ccr, iteration=0)

    print(f"  Assessment: {plan.assessment[:80]}...")
    print(f"  Fixes: {len(plan.fixes)}")
    for fix in plan.fixes:
        print(f"    [{fix.parameter}] {fix.current_value} → {fix.proposed_value}")
        print(f"      Cause #{fix.target_cause_rank}: {fix.rationale[:60]}...")
        print(f"      Confidence: {fix.confidence}")
    print(f"  Escalations: {plan.escalations}")
    print(f"  Config changes: {plan.to_config_changes()}")

    assert len(plan.fixes) > 0, "Should propose at least one fix"
    for fix in plan.fixes:
        assert fix.target_cause_rank > 0, "Every fix must reference a CCR cause"

    print(f"\n  Optimizer: PASS")
    print()


def test_full_pipeline():
    """Test: Full GLI-FLOW pipeline end-to-end."""
    print("=" * 60)
    print("TEST 6: Full GLI-FLOW Pipeline (2 iterations)")
    print("=" * 60)

    pipeline = GLIFlowPipeline(project="test_ibex", auto_discover=False)

    # --- Iteration 1: Baseline (no diff/CCR yet) ---
    seg1 = build_synthetic_seg("iter1", wns_ns=-1.5)
    r1 = pipeline.run_iteration(seg=seg1, design_name="test_ibex")

    print(f"  Iter 1: WNS={r1.wns_ns:.3f}ns, violations={r1.num_violations}")
    print(f"  Iter 1: diff={r1.diff}, ccr={r1.ccr}, opt={r1.optimization}")
    assert r1.diff is None, "First iteration should have no diff"
    assert r1.ccr is None, "First iteration should have no CCR"

    # --- Iteration 2: Changed design, full pipeline fires ---
    seg2 = build_synthetic_seg(
        "iter2",
        wns_ns=-2.0,
        cell_placements={
            "alu/add_reg": (10, 20),
            "alu/result_reg": (30, 50),
            "ctrl/state_reg": (50, 60),
            "ctrl/next_state": (52, 62),
            "decoder/instr_reg": (30, 40),
        },
        fanouts={
            "nets/clk_net": 100,
            "nets/reset_net": 80,
            "nets/data_bus": 8,
        },
    )
    r2 = pipeline.run_iteration(
        seg=seg2,
        design_name="test_ibex",
        current_config={"PLACE_DENSITY": "0.70", "CTS_BUF_DISTANCE": "100"},
    )

    print(f"\n  Iter 2: WNS={r2.wns_ns:.3f}ns, violations={r2.num_violations}")
    print(f"  Iter 2: diff events={len(r2.diff.events)}")
    print(f"  Iter 2: causal edges={len(r2.ccr.causal_edges)}")
    print(f"  Iter 2: top cause: {r2.top_cause[:60]}")
    print(f"  Iter 2: proposed fixes: {len(r2.proposed_fixes)}")

    assert r2.diff is not None, "Second iteration must have diff"
    assert r2.ccr is not None, "Second iteration must have CCR"
    assert len(r2.ccr.causal_edges) > 0, "CCR must find causes"
    assert r2.optimization is not None, "Must have optimization plan"

    print(f"\n  Diagnosis text (what LLM receives):")
    print("  " + r2.ccr.to_diagnosis_text().replace("\n", "\n  "))

    print(f"\n  {r2.summary()}")
    print(f"\n  Atlas: {pipeline.atlas.summary()}")

    print(f"\n  Full Pipeline: PASS")
    print()


def test_determinism():
    """Test: Same inputs always produce same outputs."""
    print("=" * 60)
    print("TEST 7: Determinism Guarantee")
    print("=" * 60)

    results = []
    for trial in range(3):
        baseline = build_synthetic_seg("baseline", wns_ns=-1.5)
        current = build_synthetic_seg(
            "current", wns_ns=-2.0,
            cell_placements={
                "alu/add_reg": (10, 20),
                "alu/result_reg": (30, 50),
                "ctrl/state_reg": (50, 60),
                "ctrl/next_state": (52, 62),
                "decoder/instr_reg": (30, 40),
            },
        )
        diff = compute_diff(baseline, current)
        ccr = ccr_resolve(baseline, current, diff)

        scores = tuple(
            round(e.total_score, 6) for e in ccr.get_top_causes(5)
        )
        results.append(scores)

    assert all(r == results[0] for r in results), (
        f"Non-deterministic! Scores differ across runs: {results}"
    )
    print(f"  3 trials, all identical: {results[0]}")
    print(f"\n  Determinism: PASS")
    print()


if __name__ == "__main__":
    print("\n🔬 GLI-FLOW End-to-End Test Suite\n")

    tests = [
        test_seg_build_and_validate,
        test_seg_diff,
        test_ccr_scoring,
        test_failure_atlas,
        test_grounded_optimizer,
        test_full_pipeline,
        test_determinism,
    ]

    passed = 0
    failed = 0
    for test in tests:
        try:
            test()
            passed += 1
        except Exception as e:
            print(f"  FAILED: {e}")
            import traceback
            traceback.print_exc()
            failed += 1

    print("=" * 60)
    print(f"RESULTS: {passed} passed, {failed} failed out of {len(tests)}")
    print("=" * 60)

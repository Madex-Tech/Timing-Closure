#!/usr/bin/env python3
"""
GLI-FLOW test on real Vivado timing report: t2.rpt

Design: soc_top on Artix-7 (7a100t)
WNS: -2.641ns, 50 violated paths, 20ns clock (50MHz)
Worst path: 30 logic levels, 77% route delay

This test:
  1. Parses the real Vivado report
  2. Builds an SEG from the parsed paths
  3. Runs the autonomous closure loop
  4. Shows GLI-FLOW diagnosis + RTL feedback if timing can't close
"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.parsers.vivado_timing import load_and_parse_report
from src.seg.builder import build_from_report_file
from src.runners.closure_loop import ClosureLoop


def main():
    report_path = os.path.join(os.path.dirname(__file__), "..", "t2.rpt")

    print("=" * 70)
    print("  GLI-FLOW — Real Vivado Report Analysis: t2.rpt")
    print("=" * 70)

    # --- Step 1: Parse ---
    print("\n[1/4] Parsing Vivado timing report...")
    parsed = load_and_parse_report(report_path)
    paths = parsed.get("paths", [])
    print(f"  Type: {parsed['type']}")
    print(f"  Paths parsed: {len(paths)}")

    if not paths:
        print("  ERROR: No timing paths found in report")
        sys.exit(1)

    # Show top-5 worst paths
    sorted_paths = sorted(paths, key=lambda p: p.slack_ns)
    print(f"\n  Top-5 Worst Paths:")
    for i, p in enumerate(sorted_paths[:5]):
        print(
            f"    #{i+1}: slack={p.slack_ns:+.3f}ns  "
            f"depth={p.logic_levels}  "
            f"logic={p.logic_delay_ns:.2f}ns ({p.logic_pct:.1f}%)  "
            f"route={p.route_delay_ns:.2f}ns ({p.route_pct:.1f}%)  "
            f"span=({p.placement_span_x},{p.placement_span_y})"
        )
        if p.high_fanout_nets:
            for net in p.high_fanout_nets[:2]:
                print(f"      High-fanout net: {net.name} (fo={net.fanout}, {net.delay_ns:.3f}ns)")

    # --- Step 2: Build SEG ---
    print("\n[2/4] Building SEG from parsed report...")
    seg = build_from_report_file(
        filepath=report_path,
        design_name="soc_top",
        run_id="t2_rpt_analysis",
    )
    seg.clock_period_ns = 20.0  # From the report

    print(f"  Nodes: {len(seg.nodes)}")
    print(f"  Edges: {len(seg.edges)}")
    print(f"  WNS: {seg.wns_ns:.3f}ns")
    print(f"  TNS: {seg.tns_ns:.3f}ns")
    print(f"  Violating paths: {seg.violating_paths}")
    print(f"  Checksum: {seg.checksum[:16]}...")

    # Show node type breakdown
    from src.seg.graph import NodeType
    type_counts = {}
    for node in seg.nodes.values():
        t = node.node_type.value
        type_counts[t] = type_counts.get(t, 0) + 1
    print(f"  Node types: {type_counts}")

    # --- Step 3: Run Closure Loop ---
    print("\n[3/4] Running autonomous timing closure...")
    print(f"  Design: soc_top  |  Clock: 20.0ns  |  Target: WNS >= 0")

    loop = ClosureLoop(
        mode="simulation",
        max_iterations=15,
        convergence_threshold_ns=0.005,
        convergence_patience=3,
        enable_rtl_feedback=True,
    )

    result = loop.run(
        initial_seg=seg,
        design_name="soc_top",
        initial_config={
            "PLACE_DENSITY": "0.70",
            "CTS_BUF_DISTANCE": "100",
            "MAX_FANOUT": "120",
        },
    )

    # --- Step 4: Results ---
    print("\n[4/4] Results")
    print("-" * 70)

    for rec in result.history:
        marker = ">>>" if rec.wns_ns >= 0 else "   "
        delta = f"Δ={rec.improvement_ns:+.3f}ns" if rec.iteration > 0 else "baseline"
        changes = ", ".join(f"{k}={v}" for k, v in rec.changes_applied.items()) if rec.changes_applied else ""
        print(
            f"  {marker} iter {rec.iteration:>2}: "
            f"WNS={rec.wns_ns:>7.3f}ns  ({delta})"
            f"  [{changes}]"
        )

    print(f"\n  Status: {'TIMING CLOSED' if result.closed else f'NOT CLOSED ({result.stop_reason})'}")
    print(f"  Final WNS: {result.final_wns_ns:.3f}ns")
    print(f"  Best WNS: {result.best_wns_ns:.3f}ns (iteration {result.best_iteration})")
    print(f"  Iterations: {result.iterations_used}")
    improvement = result.best_wns_ns - seg.wns_ns
    print(f"  Total improvement: {improvement:+.3f}ns")

    # Show RTL feedback if generated
    if result.rtl_feedback:
        print(f"\n{result.rtl_feedback.summary()}")

    print("\n" + "=" * 70)
    return result


if __name__ == "__main__":
    main()

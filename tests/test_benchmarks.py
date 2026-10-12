#!/usr/bin/env python3
"""
GLI-FLOW Benchmark Suite

Scrapes real VLSI benchmark designs from OpenROAD-flow-scripts,
generates realistic timing data, and runs the autonomous closure
loop on each design.

Benchmarks:
  - gcd         (450 cells,   sky130hd, 1.1ns clock)
  - aes         (20K cells,   sky130hd, 3.6ns clock)
  - ibex        (35K cells,   sky130hd, 10ns clock)
  - jpeg        (50K cells,   sky130hd, 5ns clock)
  - spi_master  (3K cells,    sky130hd, 8ns clock)
  - uart16550   (5K cells,    sky130hd, 6ns clock)
  - sha256      (15K cells,   sky130hd, 4ns clock)
"""

import sys
import os
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.benchmarks.scraper import BenchmarkScraper
from src.benchmarks.report_generator import generate_benchmark_seg
from src.runners.closure_loop import ClosureLoop


def run_benchmarks():
    print("\n" + "=" * 75)
    print("  GLI-FLOW BENCHMARK SUITE — Real VLSI Designs from OpenROAD/OpenCores")
    print("=" * 75)

    # --- Step 1: Scrape designs ---
    print("\n[1/3] Scraping benchmark designs from GitHub...")
    scraper = BenchmarkScraper(cache_dir="./benchmark_cache")

    # Try cache first, then scrape
    designs = scraper.load_cached()
    if designs:
        print(f"  Loaded {len(designs)} designs from cache")
    else:
        designs = scraper.scrape_all()
        print(f"  Scraped {len(designs)} designs from web")

    for d in designs:
        print(f"    {d.name:12s}  {d.approx_cell_count:>6,} cells  "
              f"clk={d.clock_period_ns:.1f}ns  util={d.core_utilization:.0%}  "
              f"WNS~{d.typical_wns_ns:.1f}ns  [{d.source}]")

    # --- Step 2: Generate SEGs ---
    print(f"\n[2/3] Generating realistic timing data from SKY130HD library...")
    segs = {}
    for d in designs:
        seg = generate_benchmark_seg(d, seed=42)
        segs[d.name] = (d, seg)
        viol = seg.violating_paths
        print(f"    {d.name:12s}  {len(seg.nodes):>4} nodes  {len(seg.edges):>4} edges  "
              f"WNS={seg.wns_ns:>7.3f}ns  violations={viol}")

    # --- Step 3: Run closure loop on each ---
    print(f"\n[3/3] Running autonomous timing closure on each benchmark...")
    print("-" * 75)

    results = []
    for name, (design, seg) in segs.items():
        print(f"\n  >>> {name.upper()} ({design.design_name}) — "
              f"{design.approx_cell_count:,} cells, "
              f"clk={design.clock_period_ns:.1f}ns")

        start = time.time()

        loop = ClosureLoop(
            mode="simulation",
            max_iterations=15,
            convergence_threshold_ns=0.005,
            convergence_patience=3,
        )

        result = loop.run(
            initial_seg=seg,
            design_name=design.design_name,
            initial_config={
                "PLACE_DENSITY": f"{0.50 + design.core_utilization * 0.3:.2f}",
                "CTS_BUF_DISTANCE": "100",
                "CTS_CLUSTER_SIZE": str(design.cts_cluster_size),
            },
        )

        elapsed = time.time() - start

        status = "CLOSED" if result.closed else result.stop_reason.upper()
        improvement = result.best_wns_ns - seg.wns_ns

        results.append({
            "name": name,
            "cells": design.approx_cell_count,
            "clock_ns": design.clock_period_ns,
            "initial_wns": seg.wns_ns,
            "final_wns": result.final_wns_ns,
            "best_wns": result.best_wns_ns,
            "iterations": result.iterations_used,
            "closed": result.closed,
            "status": status,
            "improvement": improvement,
            "time_s": elapsed,
        })

        # Print iteration trajectory
        for rec in result.history:
            marker = ">>>" if rec.wns_ns >= 0 else "   "
            delta = f"Δ={rec.improvement_ns:+.3f}ns" if rec.iteration > 0 else "baseline"
            print(f"    {marker} iter {rec.iteration:>2}: "
                  f"WNS={rec.wns_ns:>7.3f}ns  ({delta})")

        print(f"    Result: {status} | {result.iterations_used} iters | "
              f"{elapsed:.1f}s | improvement={improvement:+.3f}ns")

    # --- Summary table ---
    print("\n" + "=" * 75)
    print("  BENCHMARK RESULTS SUMMARY")
    print("=" * 75)
    print(f"  {'Design':<12s} {'Cells':>7s} {'Clock':>6s} "
          f"{'Init WNS':>9s} {'Final WNS':>10s} {'Improv':>8s} "
          f"{'Iters':>5s} {'Status':>12s}")
    print("  " + "-" * 71)

    closed_count = 0
    for r in results:
        print(f"  {r['name']:<12s} {r['cells']:>7,} {r['clock_ns']:>5.1f}ns "
              f"{r['initial_wns']:>8.3f}ns {r['final_wns']:>9.3f}ns "
              f"{r['improvement']:>+7.3f}ns {r['iterations']:>5d} "
              f"{'✓ CLOSED' if r['closed'] else r['status']:>12s}")
        if r["closed"]:
            closed_count += 1

    print("  " + "-" * 71)
    print(f"  Closed: {closed_count}/{len(results)} designs | "
          f"Avg improvement: {sum(r['improvement'] for r in results)/len(results):+.3f}ns")
    print("=" * 75)

    return results


if __name__ == "__main__":
    run_benchmarks()

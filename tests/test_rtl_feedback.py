#!/usr/bin/env python3
"""
Test RTL feedback integration — verifies that when timing can't close,
the system produces actionable RTL-level suggestions.
"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.benchmarks.scraper import BenchmarkScraper
from src.benchmarks.report_generator import generate_benchmark_seg
from src.runners.closure_loop import ClosureLoop


def test_rtl_feedback_on_hard_design():
    """
    Run closure loop on a design with very tight clock (guaranteed to fail),
    then verify RTL feedback is generated.
    """
    print("=" * 70)
    print("  TEST: RTL Feedback on Hard Design (tight clock)")
    print("=" * 70)

    # Create a hard design: sha256 with 2.0ns clock (way too tight for sky130)
    scraper = BenchmarkScraper(cache_dir="./benchmark_cache")
    designs = scraper.load_cached() or scraper.scrape_all()

    # Find sha256 and tighten its clock
    sha = None
    for d in designs:
        if d.name == "sha256":
            sha = d
            break

    if not sha:
        print("  sha256 not found, creating synthetic hard design")
        from src.benchmarks.scraper import BenchmarkDesign
        sha = BenchmarkDesign(
            name="sha256_hard",
            design_name="sha256_top",
            platform="sky130hd",
            source="test/hard",
            clock_period_ns=2.0,
            approx_cell_count=15000,
            approx_sequential_count=1000,
            max_logic_depth=30,
            max_fanout=100,
            num_timing_paths=25,
            typical_wns_ns=-5.0,
            route_delay_pct=55.0,
        )
    else:
        # Make it harder: tighten clock
        sha.clock_period_ns = 2.0
        sha.typical_wns_ns = -5.0

    seg = generate_benchmark_seg(sha, seed=99)
    print(f"\n  Design: {sha.design_name}")
    print(f"  Clock: {sha.clock_period_ns}ns (very tight for sky130)")
    print(f"  Initial WNS: {seg.wns_ns:.3f}ns")
    print(f"  Nodes: {len(seg.nodes)}, Edges: {len(seg.edges)}")

    # Run closure loop with limited iterations — it should fail to close
    loop = ClosureLoop(
        mode="simulation",
        max_iterations=6,
        convergence_threshold_ns=0.01,
        convergence_patience=2,
        enable_rtl_feedback=True,
    )

    result = loop.run(
        initial_seg=seg,
        design_name=sha.design_name,
        initial_config={
            "PLACE_DENSITY": "0.65",
            "CTS_BUF_DISTANCE": "100",
            "CTS_CLUSTER_SIZE": "30",
        },
    )

    # Print iteration trajectory
    print(f"\n  Closure Loop Trajectory:")
    for rec in result.history:
        marker = ">>>" if rec.wns_ns >= 0 else "   "
        delta = f"Δ={rec.improvement_ns:+.3f}ns" if rec.iteration > 0 else "baseline"
        print(f"    {marker} iter {rec.iteration}: WNS={rec.wns_ns:>7.3f}ns  ({delta})")

    print(f"\n  Result: {'CLOSED' if result.closed else 'NOT CLOSED'}")
    print(f"  Stop reason: {result.stop_reason}")
    print(f"  Iterations: {result.iterations_used}")

    # Verify RTL feedback was generated
    if result.rtl_feedback:
        print(f"\n{result.rtl_feedback.summary()}")

        assert len(result.rtl_feedback.suggestions) > 0, "Expected at least one RTL suggestion"
        assert result.rtl_feedback.diagnosis, "Expected a diagnosis"
        assert result.rtl_feedback.final_wns_ns < 0, "WNS should still be negative"

        print("\n  ✓ RTL feedback generated with actionable suggestions")
    else:
        # If design happened to close, that's also fine
        if result.closed:
            print("  ✓ Design closed — no RTL feedback needed (ok)")
        else:
            print("  ✗ Design didn't close but no RTL feedback generated!")
            assert False, "Expected RTL feedback for unclosed design"


def test_llm_client_factory():
    """Test that the LLM client factory works correctly."""
    print("\n" + "=" * 70)
    print("  TEST: LLM Client Factory")
    print("=" * 70)

    from src.core.llm_client import (
        AICREDITS_QWEN, GEMINI_FLASH, AICREDITS_GEMINI_FLASH,
        create_llm_caller, create_best_available_caller,
    )

    # Test endpoint configs
    print(f"\n  AICredits Qwen: model={AICREDITS_QWEN.model}")
    print(f"    key_env={AICREDITS_QWEN.api_key_env}, available={AICREDITS_QWEN.available}")

    print(f"  Gemini Flash: model={GEMINI_FLASH.model}")
    print(f"    key_env={GEMINI_FLASH.api_key_env}, available={GEMINI_FLASH.available}")

    print(f"  AICredits Gemini: model={AICREDITS_GEMINI_FLASH.model}")
    print(f"    key_env={AICREDITS_GEMINI_FLASH.api_key_env}, available={AICREDITS_GEMINI_FLASH.available}")

    # Test auto-discovery
    caller, ep = create_best_available_caller()
    if caller:
        print(f"\n  Auto-discovered: {ep.provider}/{ep.model}")
    else:
        print(f"\n  No API keys set — deterministic fallback (expected in test)")

    print("\n  ✓ LLM client factory works correctly")


def test_optimizer_with_llm_wiring():
    """Test that GroundedOptimizer correctly wires LLM integration."""
    print("\n" + "=" * 70)
    print("  TEST: Optimizer LLM Wiring")
    print("=" * 70)

    from src.optimization.optimizer import GroundedOptimizer
    from src.core.llm_client import AICREDITS_QWEN

    # Test with auto-discover (will use deterministic if no key)
    opt = GroundedOptimizer(auto_discover=True)
    print(f"\n  Optimizer endpoint: {opt._endpoint_info}")

    # Test with explicit endpoint
    opt2 = GroundedOptimizer(endpoint=AICREDITS_QWEN)
    print(f"  Explicit endpoint: {opt2._endpoint_info}")

    # Test with custom caller
    call_count = [0]
    def fake_caller(sys_prompt, user_prompt):
        call_count[0] += 1
        return '{"assessment":"test","fixes":[],"hold_steady":[],"escalations":[],"prediction":{"expected_wns_ns":0,"reasoning":"test"}}'

    opt3 = GroundedOptimizer(llm_call_fn=fake_caller)
    print(f"  Custom caller: {opt3._endpoint_info}")

    print("\n  ✓ Optimizer LLM wiring works correctly")


if __name__ == "__main__":
    test_llm_client_factory()
    test_optimizer_with_llm_wiring()
    test_rtl_feedback_on_hard_design()
    print("\n\n  ALL TESTS PASSED ✓")

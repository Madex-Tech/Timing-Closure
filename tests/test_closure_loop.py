"""
Test: Autonomous timing closure loop.

Starts with a design that has WNS = -2.0ns and lets the system
iterate until timing closes (WNS >= 0).
"""

import sys
import os
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.test_gli_flow import build_synthetic_seg
from src.runners.closure_loop import ClosureLoop


def test_simulation_mode_does_not_discover_live_llm(monkeypatch, tmp_path):
    import src.optimization.optimizer as optimizer_module
    import src.optimization.rtl_feedback as rtl_feedback_module

    def unexpected_discovery():
        pytest.fail("Offline mode must not discover external LLM credentials")

    monkeypatch.setattr(
        optimizer_module,
        "create_best_available_caller",
        unexpected_discovery,
    )
    monkeypatch.setattr(
        rtl_feedback_module,
        "create_best_available_caller",
        unexpected_discovery,
    )
    loop = ClosureLoop(mode="simulation", work_dir=str(tmp_path / "simulation"))

    assert loop.optimizer._llm_call is None
    assert loop.rtl_analyzer._llm_call is None


def test_simulation_mode_preserves_explicit_llm_caller(tmp_path):
    optimizer_caller = lambda system_prompt, user_prompt: "{}"
    rtl_feedback_caller = lambda system_prompt, user_prompt: "{}"
    loop = ClosureLoop(
        mode="simulation",
        llm_call_fn=optimizer_caller,
        rtl_feedback_llm_call_fn=rtl_feedback_caller,
        work_dir=str(tmp_path / "simulation"),
    )

    assert loop.optimizer._llm_call is optimizer_caller
    assert loop.rtl_analyzer._llm_call is rtl_feedback_caller


def test_autonomous_closure():
    """The main test: can the system close timing autonomously?"""
    print("\n" + "=" * 65)
    print("  AUTONOMOUS TIMING CLOSURE TEST")
    print("  Start: WNS = -2.0ns | Target: WNS >= 0.0ns")
    print("=" * 65 + "\n")

    # Build initial design with timing violations
    initial_seg = build_synthetic_seg("baseline", wns_ns=-2.0)

    # Create the closure loop in simulation mode
    loop = ClosureLoop(
        mode="simulation",
        max_iterations=15,
        convergence_threshold_ns=0.005,
        convergence_patience=3,
    )

    # Run it!
    result = loop.run(
        initial_seg=initial_seg,
        design_name="test_ibex",
        initial_config={"PLACE_DENSITY": "0.70"},
    )

    # Print results
    print(result.summary())
    print()

    if result.closed:
        print(f"  TIMING CLOSED in {result.iterations_used} iterations!")
    else:
        print(f"  Did not close. Reason: {result.stop_reason}")
        print(f"  Best WNS achieved: {result.best_wns_ns:.3f}ns at iteration {result.best_iteration}")


def test_already_met():
    """Test: system handles already-met timing gracefully."""
    print("\n" + "=" * 65)
    print("  TEST: Already-met timing")
    print("=" * 65 + "\n")

    seg = build_synthetic_seg("met", wns_ns=0.5)
    loop = ClosureLoop(mode="simulation", max_iterations=5)
    result = loop.run(initial_seg=seg, design_name="easy_design")

    assert result.closed, "Should report timing as closed"
    assert result.iterations_used == 0, "Should not iterate"
    assert result.stop_reason == "closed"
    print(f"  PASS: Correctly detected timing already met (WNS={result.final_wns_ns:.3f}ns)")


def test_hard_design():
    """Test: very negative WNS — may not fully close but should improve."""
    print("\n" + "=" * 65)
    print("  TEST: Hard design (WNS = -5.0ns)")
    print("=" * 65 + "\n")

    seg = build_synthetic_seg("hard", wns_ns=-5.0)
    loop = ClosureLoop(
        mode="simulation",
        max_iterations=20,
        convergence_threshold_ns=0.005,
        convergence_patience=4,
    )
    result = loop.run(
        initial_seg=seg,
        design_name="hard_design",
        initial_config={"PLACE_DENSITY": "0.60"},
    )

    print(result.summary())
    print()

    initial_wns = -5.0
    assert result.best_wns_ns > initial_wns, (
        f"Should improve from {initial_wns}ns, got {result.best_wns_ns}ns"
    )
    print(f"  Improved from {initial_wns:.3f}ns → {result.best_wns_ns:.3f}ns")
    if result.closed:
        print(f"  CLOSED in {result.iterations_used} iterations!")
    else:
        print(f"  Did not close ({result.stop_reason}) but improved by "
              f"{result.best_wns_ns - initial_wns:.3f}ns")


if __name__ == "__main__":
    print("\n=== GLI-FLOW Autonomous Closure Loop Tests ===\n")

    tests = [test_already_met, test_autonomous_closure, test_hard_design]
    passed = 0
    failed = 0

    for test in tests:
        try:
            test()
            passed += 1
            print()
        except Exception as e:
            print(f"  FAILED: {e}")
            import traceback
            traceback.print_exc()
            failed += 1
            print()

    print("=" * 65)
    print(f"RESULTS: {passed} passed, {failed} failed out of {len(tests)}")
    print("=" * 65)

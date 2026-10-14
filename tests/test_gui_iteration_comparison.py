from __future__ import annotations

from gli_timing_closure_gui import _iteration_comparison_rows


def _run(max_iterations: int) -> dict:
    return {
        "max_iterations_requested": max_iterations,
        "physical_iterations_attempted": max_iterations,
        "physical_iterations_completed": max_iterations,
        "clock_period_ns": 20.0,
        "physical_constraint_source": "input_sdc",
    }


def _record(
    iteration: int,
    wns: float,
    tns: float,
    violations: int,
    runtime: float,
    timing_met: bool,
) -> dict:
    return {
        "iteration": iteration,
        "wns_ns": wns,
        "tns_ns": tns,
        "setup_violation_count": violations,
        "hold_violation_count": 0,
        "num_violations": violations,
        "runtime_s": runtime,
        "timing_met": timing_met,
        "changes": {"PLACE_DENSITY": "0.80"} if iteration else {},
        "top_cause": "Placement change" if iteration else "",
    }


def test_comparison_reports_iteration_and_run_budget_deltas():
    reference_run = _run(2)
    compared_run = _run(5)
    rows = _iteration_comparison_rows(
        reference_run,
        _record(0, -0.5, -1.2, 2, 30.0, False),
        compared_run,
        _record(2, 0.1, 0.0, 0, 45.0, True),
    )
    by_label = {row[0]: row[1:] for row in rows}

    assert by_label["Requested optimization limit"] == (
        "2", "5", "+3", "Compared value is higher"
    )
    assert by_label["Selected iteration"] == (
        "0", "2", "+2", "Compared value is higher"
    )
    assert by_label["WNS"] == ("-0.500 ns", "+0.100 ns", "+0.600 ns", "Improved")
    assert by_label["Setup violations"] == ("2", "0", "-2", "Improved")
    assert by_label["Runtime"] == ("30.0 s", "45.0 s", "+15.0 s", "Regressed")
    assert by_label["Timing target"][0:2] == ("NOT MET", "MET")
    assert by_label["Physical constraint source"][0:2] == ("input_sdc", "input_sdc")


def test_same_run_iteration_comparison_uses_measured_iteration_records():
    run = _run(3)
    rows = _iteration_comparison_rows(
        run,
        _record(0, -0.4, -2.0, 3, 20.0, False),
        run,
        _record(1, -0.1, -0.5, 1, 25.0, False),
    )
    by_label = {row[0]: row[1:] for row in rows}

    assert by_label["Requested optimization limit"][0:3] == ("3", "3", "+0")
    assert by_label["WNS"] == ("-0.400 ns", "-0.100 ns", "+0.300 ns", "Improved")
    assert by_label["Total violations"] == ("3", "1", "-2", "Improved")

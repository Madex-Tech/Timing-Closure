from pathlib import Path

from src.runners.orfs_runner import ORFSRunResult
from src.runners.physical_feedback import PhysicalFeedbackTracker


FIXTURE = Path(__file__).parent / "fixtures" / "opensta_physical_report.rpt"


def test_physical_feedback_builds_detailed_setup_seg_and_compares_successive_runs():
    report = FIXTURE.read_text(encoding="utf-8")
    tracker = PhysicalFeedbackTracker("physical_feedback_test")

    baseline = tracker.record(
        ORFSRunResult(
            success=True,
            wns_ns=8.81,
            tns_ns=0.0,
            num_violations=0,
            setup_violation_count=0,
            hold_violation_count=0,
            timing_evidence_complete=True,
            timing_report_text=report,
            timing_report_path="fixture.rpt",
        ),
        iteration=0,
        clock_period_ns=10.0,
        config={"PLACE_DENSITY": "0.70"},
    )
    current = tracker.record(
        ORFSRunResult(
            success=True,
            wns_ns=8.70,
            tns_ns=0.0,
            num_violations=0,
            setup_violation_count=0,
            hold_violation_count=0,
            timing_evidence_complete=True,
            timing_report_text=report.replace("8.81   slack (MET)", "8.70   slack (MET)"),
            timing_report_path="fixture_next.rpt",
        ),
        iteration=1,
        clock_period_ns=10.0,
        config={"PLACE_DENSITY": "0.75"},
    )

    assert baseline.summary["status"] == "seg_built"
    assert baseline.summary["reported_setup_path_count"] == 1
    assert baseline.summary["detail"] == ""
    assert current.summary["status"] == "seg_built"
    assert current.summary["reported_setup_path_count"] == 1
    assert current.diff is not None
    assert current.ccr is not None

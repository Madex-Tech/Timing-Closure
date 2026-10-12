from pathlib import Path

from src.parsers.opensta_timing import parse_opensta_report


FIXTURE = Path(__file__).parent / "fixtures" / "opensta_physical_report.rpt"


def test_parses_real_openroad_summary_and_setup_path_without_divider_errors():
    parsed = parse_opensta_report(FIXTURE.read_text(encoding="utf-8"))

    assert parsed["summary"].wns_ns == 8.81
    assert parsed["summary"].tns_ns == 0.0
    assert parsed["summary"].timing_met is True

    setup_paths = [path for path in parsed["paths"] if path.path_type == "max"]
    assert len(setup_paths) == 1
    path = setup_paths[0]
    assert path.source == "count[2]$_DFFE_PN0P_"
    assert path.destination == "count[2]"
    assert path.slack_ns == 8.81
    assert path.status == "MET"
    assert path.requirement_ns == 10.0
    assert path.data_path_delay_ns == 1.19
    assert path.logic_levels == 2
    assert len(path.nets) == 1


def test_parses_violated_openroad_slack_and_keeps_hold_path_distinct():
    report = """\
Startpoint: source_reg
Endpoint: destination_reg
Path Group: core_clock
Path Type: max
slack (VIOLATED) -0.35

Startpoint: hold_reg
Endpoint: hold_reg
Path Group: core_clock
Path Type: min
0.12 slack (MET)
"""

    paths = parse_opensta_report(report)["paths"]
    assert [(path.path_type, path.slack_ns, path.status) for path in paths] == [
        ("max", -0.35, "VIOLATED"),
        ("min", 0.12, "MET"),
    ]


def test_report_without_metrics_or_slack_returns_no_fabricated_evidence():
    parsed = parse_opensta_report("No timing paths were reported.\n----------\n")

    assert parsed["paths"] == []
    assert "summary" not in parsed

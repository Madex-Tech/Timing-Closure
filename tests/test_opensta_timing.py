from pathlib import Path

from src.parsers.opensta_timing import parse_opensta_report
from src.seg.builder import build_from_opensta_paths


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


def test_parser_keeps_distinct_paths_with_the_same_endpoints_and_slack():
    def path_block(cell_name):
        return f"""\
Startpoint: source
Endpoint: sink
Path Group: core_clock
Path Type: max
Fanout     Cap    Slew   Delay    Time   Description
----------------------------------------------------------------------------
     1    0.00    0.10    0.00    0.20 ^ source (in)
                                         source (net)
     1    0.00    0.10    0.20    0.40 ^ {cell_name}/A (BUF_X1)
     1    0.00    0.04    0.48    0.88 ^ {cell_name}/Y (BUF_X1)
                                         {cell_name}_net (net)
     1    0.00    0.05    0.00    0.88 ^ sink/D (DFF_X1)
                                  3.01 data arrival time
                                  9.77 data required time
----------------------------------------------------------------------------
slack (MET) 6.75
"""

    parsed = parse_opensta_report(path_block("u_path_a") + "\n" + path_block("u_path_b"))

    assert len(parsed["paths"]) == 2
    assert [path.cells[0].instance for path in parsed["paths"]] == ["u_path_a", "u_path_b"]


def test_opensta_cell_rows_collapse_and_seg_checks_effective_arrival():
    report = """\
Startpoint: source
Endpoint: sink
Path Group: core_clock
Path Type: max

Fanout     Cap    Slew   Delay    Time   Description
----------------------------------------------------------------------------
     1    0.00    0.10    0.00    0.20 ^ source (in)
                                         source (net)
     1    0.00    0.10    0.00    0.20 ^ u_buf/A (BUF_X1)
     1    0.00    0.04    0.48    0.68 ^ u_buf/Y (BUF_X1)
                                         net1 (net)
     1    0.00    0.05    0.00    0.68 ^ sink/D (DFF_X1)
                                  3.01 data arrival time
                                  9.77 data required time
----------------------------------------------------------------------------
slack (MET) 6.75
"""

    parsed = parse_opensta_report(report)
    path = parsed["paths"][0]
    assert path.logic_levels == 2
    assert [cell.instance for cell in path.cells] == ["u_buf", "sink"]
    assert path.cells[0].incr_ns == 0.48
    assert path.cell_type_counts == {"BUF_X1": 1, "DFF_X1": 1}

    seg = build_from_opensta_paths([path], design_name="test")
    assert seg.validate() == []
    path_node = seg.get_timing_paths()[0]
    assert path_node.properties["arrival_ns"] == 3.01
    assert abs(path_node.properties["effective_arrival_ns"] - 3.02) < 1e-9

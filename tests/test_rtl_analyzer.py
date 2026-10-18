from src.analyzers.rtl_analyzer import RTLAnalyzer, rewrite_instantiations


def test_rewrite_instantiations_accepts_aligned_connection_whitespace():
    source = """
      ibex_alu alu_i (
        .imd_val_q_i         ( alu_imd_val_q           ),
        .imd_val_d_o         ( alu_imd_val_d           )
      );
    """
    ports = {
        "ibex_alu": [
            ("imd_val_q_i", "[31:0]", 2),
            ("imd_val_d_o", "[31:0]", 2),
        ]
    }

    rewritten = rewrite_instantiations(source, ports)

    assert ".imd_val_q_i_0(alu_imd_val_q[0])" in rewritten
    assert ".imd_val_q_i_1(alu_imd_val_q[1])" in rewritten
    assert ".imd_val_d_o_0(alu_imd_val_d[0])" in rewritten
    assert ".imd_val_d_o_1(alu_imd_val_d[1])" in rewritten


def test_timing_report_parses_opensta_slack_and_arrival_order():
    report = """
Startpoint: input_a (input port)
Endpoint: reg_q (rising edge-triggered flip-flop clocked by clk)
Path Type: max
                          4.94   data arrival time
                         -4.06   slack (VIOLATED)
"""

    paths = RTLAnalyzer()._parse_timing_report(report)

    assert len(paths) == 1
    assert paths[0].startpoint == "input_a"
    assert paths[0].endpoint == "reg_q"
    assert paths[0].delay_ns == 4.94
    assert paths[0].slack_ns == -4.06


def test_timing_report_still_parses_openroad_slack_order():
    report = """
Startpoint: reg_a
Endpoint: reg_b
Path Type: max
data arrival time 2.5
slack (MET) 3.25
"""

    paths = RTLAnalyzer()._parse_timing_report(report)

    assert len(paths) == 1
    assert paths[0].delay_ns == 2.5
    assert paths[0].slack_ns == 3.25


def test_timing_report_ignores_paths_without_slack_evidence():
    report = """
Startpoint: reg_a
Endpoint: reg_b
Path Type: max
"""

    assert RTLAnalyzer()._parse_timing_report(report) == []

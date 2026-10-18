from pathlib import Path

import pytest

from src.runners.orfs_runner import (
    ORFSRunResult,
    ORFSRunner,
    extract_critical_paths,
    merge_input_sdc_config,
    merge_multicorner_config,
    make_orfs_design_nickname,
    parse_openroad_timing,
    parse_orfs_design_identity,
    validate_sdc_text,
)


def _run_result(timing):
    return ORFSRunResult(
        success=True,
        **{
            key: timing.get(key)
            for key in (
                "wns_ns",
                "tns_ns",
                "num_violations",
                "setup_violation_count",
                "hold_violation_count",
                "timing_evidence_complete",
            )
        },
    )


def test_positive_openroad_report_uses_worst_path_slack():
    report = """
finish report_tns
tns max 0.00
finish report_wns
wns max 0.00
finish report_worst_slack
worst slack max 6.80
Startpoint: count_reg[0]/Q
Endpoint: count_reg[1]/D
slack (MET) 6.80
setup violation count 0
hold violation count 0
"""

    timing = parse_openroad_timing(report)

    assert timing["timing_data_found"] is True
    assert timing["wns_ns"] == 6.8
    assert timing["tns_ns"] == 0.0
    assert timing["num_violations"] == 0
    assert timing["setup_violation_count"] == 0
    assert timing["hold_violation_count"] == 0
    assert timing["timing_evidence_complete"] is True
    assert _run_result(timing).timing_met is True


def test_december_2024_orfs_metric_and_path_order_is_parsed():
    report = """
finish report_tns
tns 0.00
finish report_wns
wns 0.00
finish report_worst_slack
worst slack 5.38
Startpoint: source_reg/Q
Endpoint: sink_reg/D
Path Type: max
                         4.42   data arrival time
                         5.38   slack (MET)
setup violation count 0
hold violation count 0
"""

    timing = parse_openroad_timing(report)

    assert timing["timing_data_found"] is True
    assert timing["timing_evidence_complete"] is True
    assert timing["wns_ns"] == pytest.approx(5.38)
    assert timing["tns_ns"] == 0.0
    assert timing["paths"][0]["slack_ns"] == pytest.approx(5.38)
    assert timing["paths"][0]["data_arrival_ns"] == pytest.approx(4.42)
    assert _run_result(timing).timing_met is True


def test_negative_timing_uses_summary_tns_and_total_violation_counts():
    report = """
tns max -0.90
wns max -0.35
worst slack max -0.35
Startpoint: count_reg[0]/Q
Endpoint: count_reg[1]/D
slack (VIOLATED) -0.35
Startpoint: count_reg[1]/Q
Endpoint: count_reg[2]/D
slack (VIOLATED) -0.20
setup violation count 3
hold violation count 1
"""

    timing = parse_openroad_timing(report)

    assert timing["timing_data_found"] is True
    assert timing["wns_ns"] == -0.35
    assert timing["tns_ns"] == -0.90
    assert timing["setup_violation_count"] == 3
    assert timing["hold_violation_count"] == 1
    assert timing["num_violations"] == 4
    assert _run_result(timing).timing_met is False


def test_zero_summary_without_any_timed_path_is_not_timing_evidence():
    timing = parse_openroad_timing("tns max 0.00\nwns max 0.00\nworst slack max 0.00\n")

    assert timing["timing_data_found"] is False


def test_reported_zero_slack_violation_does_not_pass_timing():
    report = """
tns max 0.00
wns max 0.00
Startpoint: count_reg[0]/Q
Endpoint: count_reg[1]/D
slack (VIOLATED) -0.00
setup violation count 1
hold violation count 0
"""

    timing = parse_openroad_timing(report)

    assert timing["timing_data_found"] is True
    assert timing["num_violations"] == 1
    assert _run_result(timing).timing_met is False


def test_unparseable_report_is_not_timing_evidence():
    timing = parse_openroad_timing("OpenROAD exited without a timing report.")

    assert timing["timing_data_found"] is False


def test_missing_design_wide_tns_or_violation_counts_never_proves_closure():
    report = """
worst slack max 1.25
Startpoint: source_reg/Q
Endpoint: sink_reg/D
slack (MET) 1.25
"""

    timing = parse_openroad_timing(report)

    assert timing["timing_data_found"] is True
    assert timing["timing_evidence_complete"] is False
    assert timing.get("setup_violation_count") is None
    assert timing.get("hold_violation_count") is None
    assert _run_result(timing).timing_met is False


def test_repeated_corner_metrics_use_the_worst_corner_not_the_first():
    report = """
Corner: fast
tns max 0.00
wns max 0.00
worst slack max 1.50
setup violation count 0
hold violation count 0
Corner: slow
tns max -0.25
wns max 0.00
worst slack max -0.10
setup violation count 2
hold violation count 0
Startpoint: source_reg/Q
Endpoint: sink_reg/D
slack (VIOLATED) -0.10
"""

    timing = parse_openroad_timing(report)

    assert timing["wns_ns"] == -0.1
    assert timing["tns_ns"] == -0.25
    assert timing["setup_violation_count"] == 2
    assert timing["timing_evidence_complete"] is True
    assert _run_result(timing).timing_met is False


def test_sdc_preflight_rejects_comment_only_clock_and_accepts_active_clock():
    assert validate_sdc_text("# create_clock -period 10 [get_ports clk]\n")
    assert validate_sdc_text("create_clock -period 10 [get_ports clk]\n") is None


def test_orfs_design_nickname_is_stable_safe_and_source_specific(tmp_path):
    first = tmp_path / "first.sv"
    second = tmp_path / "second.sv"

    nickname = make_orfs_design_nickname("sky130hd", "uart_top", [first, second])

    assert nickname == make_orfs_design_nickname(
        "sky130hd", "uart_top", [second, first]
    )
    assert nickname.startswith("gli_uart_top_")
    assert make_orfs_design_nickname("sky130hd", "uart_top", [first]) != nickname
    assert all(char.isalnum() or char == "_" for char in nickname)


def test_orfs_config_identity_prefers_nickname_and_keeps_legacy_fallback():
    config = (
        "export DESIGN_NAME = uart_top\n"
        "export DESIGN_NICKNAME = gli_uart_top_ab12\n"
        "export PLATFORM = sky130hd\n"
    )

    assert parse_orfs_design_identity(config, "default") == (
        "gli_uart_top_ab12", "sky130hd"
    )
    assert parse_orfs_design_identity(
        "export DESIGN_NAME = gcd\n", "sky130hd"
    ) == ("gcd", "sky130hd")


def test_openroad_report_lists_reported_timing_corners_once():
    timing = parse_openroad_timing(
        "Corner: slow\nCorner: FAST\nCorner: slow\n"
        "Startpoint: a/Q\nEndpoint: b/D\nslack (MET) 0.25\n"
    )

    assert timing["reported_corners"] == ["slow", "fast"]


def test_critical_path_extractor_keeps_worst_setup_paths_only():
    report = """
Startpoint: hold_start/Q
Endpoint: hold_end/D
Path Type: min
slack (MET) 0.10
Startpoint: setup_start/Q
Endpoint: setup_end/D
Path Type: max
slack (VIOLATED) -0.20
Startpoint: setup2_start/Q
Endpoint: setup2_end/D
Path Type: max
slack (MET) 0.30
Startpoint: setup3_start/Q
Endpoint: setup3_end/D
Path Type: max
slack (MET) 0.40
"""

    selected = extract_critical_paths(report, max_paths=2)

    assert "setup_start/Q" in selected
    assert "setup2_start/Q" in selected
    assert "hold_start/Q" not in selected
    assert "setup3_start/Q" not in selected


def test_timing_report_lookup_uses_orfs_design_nickname(tmp_path):
    nickname = "gli_uart_top_ab12"
    flow = tmp_path / "flow"
    config = flow / "designs" / "sky130hd" / nickname / "config.mk"
    config.parent.mkdir(parents=True)
    config.write_text(
        "export DESIGN_NAME = uart_top\n"
        f"export DESIGN_NICKNAME = {nickname}\n"
        "export PLATFORM = sky130hd\n"
    )
    report = flow / "reports" / "sky130hd" / nickname / "base" / "6_finish.rpt"
    report.parent.mkdir(parents=True)
    report.write_text("slack (MET) 1.00\n")
    runner = ORFSRunner(orfs_dir=tmp_path, platform="sky130hd", workspace=tmp_path / "work")

    timing = runner._find_timing_report(
        flow,
        f"designs/sky130hd/{nickname}/config.mk",
    )

    assert Path(timing["path"]) == report


def test_multicorner_config_is_deterministic_and_can_be_removed(tmp_path):
    slow_lib = tmp_path / "slow.lib"
    fast_lib = tmp_path / "fast.lib"
    slow_lib.write_text("library(slow) {}\n")
    fast_lib.write_text("library(fast) {}\n")

    config = merge_multicorner_config(
        "export DESIGN_NAME = uart_top\n",
        {"slow": [slow_lib], "fast": [fast_lib]},
    )

    assert "export CORNERS = fast slow" in config
    assert f"export FAST_LIB_FILES = {fast_lib.resolve().as_posix()}" in config
    assert f"export SLOW_LIB_FILES = {slow_lib.resolve().as_posix()}" in config
    assert config.count("GLI-Timing Closure multi-corner libraries") == 1
    assert merge_multicorner_config(config, None) == "export DESIGN_NAME = uart_top\n"


def test_multicorner_config_rejects_single_corner_and_duplicate_case_names(tmp_path):
    liberty = tmp_path / "single.lib"
    liberty.write_text("library(single) {}\n")

    with pytest.raises(ValueError, match="At least two named"):
        merge_multicorner_config("", {"slow": [liberty]})
    with pytest.raises(ValueError, match="different casing"):
        merge_multicorner_config(
            "",
            {"slow": [liberty], "SLOW": [liberty], "fast": [liberty]},
        )


def test_user_sdc_is_selected_by_orfs_config_and_override_can_be_removed(tmp_path):
    sdc = tmp_path / "project.sdc"
    sdc.write_text("create_clock -period 8 [get_ports clk]\n")
    base = "export DESIGN_NAME = uart_top\nexport SDC_FILE = old.sdc\n"

    configured = merge_input_sdc_config(base, sdc)

    assert f"export SDC_FILE = {sdc.resolve().as_posix()}" in configured
    assert configured.count("GLI-Timing Closure project SDC") == 1
    assert merge_input_sdc_config(configured, None) == base


def test_rtl_analyzer_respects_explicit_platform_selection():
    from src.analyzers.rtl_analyzer import RTLAnalyzer

    analyzer = RTLAnalyzer(platform="explicit_platform_test")

    assert analyzer.platform == "explicit_platform_test"


def test_orfs_runner_respects_explicit_platform_and_pdk_root(tmp_path):
    runner = ORFSRunner(
        platform="explicit_platform_test",
        pdk_root="/user/selected/pdk",
        workspace=tmp_path / "runner-work",
    )

    assert runner.platform == "explicit_platform_test"
    assert runner.pdk_root == "/user/selected/pdk"


def test_physical_area_is_parsed_from_final_openroad_log(tmp_path):
    flow = tmp_path / "flow"
    nickname = "gli_uart_deadbeef"
    config = flow / "designs" / "sky130hd" / nickname / "config.mk"
    config.parent.mkdir(parents=True)
    config.write_text(
        "export DESIGN_NAME = uart\n"
        f"export DESIGN_NICKNAME = {nickname}\n"
        "export PLATFORM = sky130hd\n"
    )
    report_log = flow / "logs" / "sky130hd" / nickname / "base" / "6_report.log"
    report_log.parent.mkdir(parents=True)
    report_log.write_text("Design area 1234.50 u^2 41.25% utilization.\n")
    runner = ORFSRunner(orfs_dir=tmp_path, platform="sky130hd", workspace=tmp_path / "work")

    area = runner._find_physical_area(
        flow,
        f"designs/sky130hd/{nickname}/config.mk",
    )

    assert area["design_area_um2"] == pytest.approx(1234.5)
    assert area["utilization_percent"] == pytest.approx(41.25)
    assert Path(area["path"]) == report_log

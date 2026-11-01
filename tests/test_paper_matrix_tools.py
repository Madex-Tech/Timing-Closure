import csv
import hashlib
import json

import pytest

from tools.export_paper_results import export
from tools.run_paper_matrix import DESIGNS, _completed_summary, _make_sdc


def test_physical_matrix_includes_three_designs_and_real_clock_ports():
    assert DESIGNS == {
        "uart": {"top": "uart", "clock_port": "clk"},
        "ibex": {"top": "ibex_core", "clock_port": "clk_i"},
        "picorv32": {"top": "picorv32", "clock_port": "clk"},
    }


def test_sdc_builder_changes_only_the_selected_design_clock(tmp_path):
    source = tmp_path / "source.sdc"
    destination = tmp_path / "run.sdc"
    source.write_text(
        "# GLI-Flow comparison constraint set: 100 MHz nominal target.\n"
        "current_design uart\n"
        "create_clock -name core_clock -period 10.000 [get_ports clk]\n"
        "set_clock_uncertainty -setup 0.200 [get_clocks core_clock]\n",
        encoding="utf-8",
    )

    _make_sdc(source, destination, "clk", 20.0)

    result = destination.read_text(encoding="utf-8")
    assert "-period 20.000 [get_ports clk]" in result
    assert "# GLI-Flow comparison constraint set: 50 MHz nominal target." in result
    assert "set_clock_uncertainty -setup 0.200" in result
    with pytest.raises(ValueError, match="found 0"):
        _make_sdc(source, tmp_path / "wrong.sdc", "clk_i", 10.0)


def test_paper_export_preserves_measured_metrics_and_ranking_evidence(tmp_path):
    run_root = tmp_path / "outputs" / "paper_runs" / "uart_50mhz"
    run_root.mkdir(parents=True)
    manifest = {
        "design": "uart",
        "frequency_mhz": 50,
        "clock_period_ns": 20.0,
    }
    summary = {
        "physical_pnr_completed": True,
        "timing_closed_physical": True,
        "signoff_status": "not_verified",
        "best_real_wns_ns": 8.5,
        "gds_output": {"path": "gds/out.gds", "sha256": "abc"},
        "real_trajectory": [{
            "iteration": 0,
            "wns_ns": 8.6,
            "tns_ns": 0.0,
            "timing_met": True,
            "runtime_s": 100.0,
            "config": {"PLACE_DENSITY": "0.70"},
            "seg_ccr": {
                "reported_setup_path_count": 1,
                "seg_path_graph": {
                    "source": "u_start/Q",
                    "endpoint": "u_end/D",
                    "slack_ns": 8.6,
                    "data_delay_ns": 1.1,
                    "scope": "reported setup path sample",
                    "cells": [{
                        "id": "top/u1",
                        "cell_type": "NAND2_X1",
                        "incremental_delay_ns": 0.1,
                        "order": 0,
                    }],
                    "cell_count": 1,
                },
                "ccr": {
                    "analysis_status": "ranked",
                    "degraded_paths": 1,
                    "candidate_cause_count": 1,
                    "ranked_cause_count": 1,
                    "scored_path_edge_count": 1,
                    "scoring_method": "deterministic weighted heuristic",
                    "scoring_weights": {"proximity": 0.35},
                    "cause_rankings": [{
                        "rank": 1,
                        "event_type": "placement_changed",
                        "node_key": "top/u1",
                        "fingerprint": "placement_changed::cell::placement_change",
                        "cause": "u1 moved",
                        "score": 0.8,
                        "score_aggregation": "maximum per-path composite score",
                        "supporting_path_count": 1,
                        "affected_paths": ["path_1"],
                        "component_scores": {"proximity": 1.0},
                        "evidence": ["direct path overlap"],
                    }],
                    "causal_edges": [{
                        "rank": 1,
                        "event_type": "placement_changed",
                        "node_key": "top/u1",
                        "path_key": "path_1",
                        "fingerprint": "placement_changed::cell::placement_change",
                        "cause": "u1 moved",
                        "score": 0.8,
                        "component_scores": {"proximity": 1.0},
                        "evidence": ["direct path overlap"],
                    }],
                },
            },
        }],
    }
    (run_root / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (run_root / "gli_flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")

    counts = export(tmp_path)

    tables = tmp_path / "outputs" / "paper_runs" / "tables"
    with (tables / "timing_trajectory.csv").open(encoding="utf-8", newline="") as stream:
        trajectory = list(csv.DictReader(stream))
    with (tables / "ccr_cause_rankings.csv").open(encoding="utf-8", newline="") as stream:
        rankings = list(csv.DictReader(stream))
    assert counts["runs"] == 1
    assert trajectory[0]["wns_ns"] == "8.6"
    assert rankings[0]["node_key"] == "top/u1"
    assert rankings[0]["score"] == "0.8"
    assert (tmp_path / "outputs" / "paper_runs" / "figures" / "timing_trajectory.svg").is_file()
    assert (tmp_path / "outputs" / "paper_runs" / "figures" / "seg_uart_50mhz.svg").is_file()
    assert (tmp_path / "outputs" / "paper_runs" / "paper_report.md").is_file()


def test_completed_run_requires_five_physical_iterations_and_requested_gemini(tmp_path):
    run_root = tmp_path / "uart_50mhz"
    summary_root = run_root / "workspace" / "gli_flow_runs" / "uart"
    summary_root.mkdir(parents=True)
    staged_sdc = run_root / "inputs" / "constraints.sdc"
    staged_sdc.parent.mkdir(parents=True)
    staged_sdc.write_text("create_clock -period 20 [get_ports clk]\n", encoding="utf-8")
    staged_rtl = run_root / "inputs" / "rtl" / "uart.v"
    staged_rtl.parent.mkdir(parents=True)
    staged_rtl.write_text("module uart; endmodule\n", encoding="utf-8")
    staged_header = staged_rtl.parent / "uart_defs.svh"
    staged_header.write_text("`define UART_WIDTH 8\n", encoding="utf-8")
    baseline_dir = summary_root / "iter_0"
    baseline_src = baseline_dir / "src"
    baseline_src.mkdir(parents=True)
    baseline_rtl = baseline_src / "uart.v"
    baseline_rtl.write_bytes(staged_rtl.read_bytes())
    baseline_config = baseline_dir / "config.mk"
    baseline_config.write_text("baseline config\n", encoding="utf-8")
    baseline_sdc = baseline_dir / "constraint.sdc"
    baseline_sdc.write_bytes(staged_sdc.read_bytes())
    gds_path = run_root / "workspace" / "final.gds"
    gds_path.parent.mkdir(parents=True, exist_ok=True)
    gds_path.write_bytes(b"verified-gds-placeholder")
    summary = {
        "physical_pnr_completed": True,
        "max_iterations_requested": 5,
        "fixed_iterations_requested": True,
        "physical_constraint_source": "input_sdc",
        "ai_enabled": True,
        "optimization_plan": {"inference_source": "llm"},
        "physical_baseline": {
            "llm_plan_applied": False,
            "rtl_matches_unmodified_preprocessed_inputs": True,
            "preprocessed_rtl_sha256": {
                "uart.v": hashlib.sha256(baseline_rtl.read_bytes()).hexdigest(),
            },
            "baseline_config": {
                "PLACE_DENSITY": "0.70",
                "CORE_UTILIZATION": "40",
            },
            "config_sha256": hashlib.sha256(baseline_config.read_bytes()).hexdigest(),
            "sdc_sha256": hashlib.sha256(baseline_sdc.read_bytes()).hexdigest(),
        },
        "llm_provider_requested": "gemini",
        "llm_provider": "gemini/gemini-3.6-flash",
        "requested_gemini_model": "gemini-3.6-flash",
        "real_trajectory": [
            {"iteration": iteration, "timing_evidence_complete": True}
            for iteration in range(6)
        ],
        "rtl_inputs": [{"path": str(staged_rtl), "sha256": hashlib.sha256(staged_rtl.read_bytes()).hexdigest()}],
        "input_sdc": {
            "staged_sha256": hashlib.sha256(staged_sdc.read_bytes()).hexdigest(),
        },
        "requested_clock_period_ns": 20.0,
        "gds_output": {
            "path": str(gds_path),
            "size_bytes": gds_path.stat().st_size,
            "sha256": hashlib.sha256(gds_path.read_bytes()).hexdigest(),
        },
    }
    (summary_root / "gli_flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (run_root / "run_manifest.json").write_text(json.dumps({
        "source_inputs": [
            {
                "path": "uart.v",
                "size_bytes": staged_rtl.stat().st_size,
                "sha256": hashlib.sha256(staged_rtl.read_bytes()).hexdigest(),
            },
            {
                "path": "uart_defs.svh",
                "size_bytes": staged_header.stat().st_size,
                "sha256": hashlib.sha256(staged_header.read_bytes()).hexdigest(),
            },
        ],
    }), encoding="utf-8")

    assert _completed_summary(run_root, "uart", 20.0) == summary

    summary["llm_provider"] = "aicredits/google/gemini"
    (summary_root / "gli_flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    with pytest.raises(RuntimeError, match="live Gemini proposal was applied"):
        _completed_summary(run_root, "uart", 20.0)

    summary["ai_enabled"] = False
    summary["optimization_plan"]["inference_source"] = "deterministic"
    summary["llm_provider"] = ""
    summary["llm_provider_requested"] = ""
    summary["requested_gemini_model"] = ""
    manifest = json.loads((run_root / "run_manifest.json").read_text(encoding="utf-8"))
    manifest["optimization_mode"] = "deterministic"
    manifest["llm_required"] = False
    (run_root / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (summary_root / "gli_flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    assert _completed_summary(run_root, "uart", 20.0) == summary

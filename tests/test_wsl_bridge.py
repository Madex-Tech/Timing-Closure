from __future__ import annotations

import json
from pathlib import Path

from src.gui import wsl_bridge


def _install_venv(root: Path) -> Path:
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    return python


def test_python_executable_prefers_package_local_environment(monkeypatch, tmp_path):
    project = tmp_path / "package"
    local_python = _install_venv(project)
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", project)

    assert wsl_bridge._python_executable() == str(local_python)


def test_python_executable_reuses_parent_checkout_environment(monkeypatch, tmp_path):
    checkout = tmp_path / "checkout"
    package = checkout / "dist" / "GLI-Flow"
    package.mkdir(parents=True)
    parent_python = _install_venv(checkout)
    (checkout / "pyproject.toml").touch()
    (checkout / "gli_flow.py").touch()
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", package)

    assert wsl_bridge._python_executable() == str(parent_python)


def test_python_executable_ignores_unrelated_parent_environment(monkeypatch, tmp_path):
    parent = tmp_path / "unrelated"
    package = parent / "dist" / "GLI-Flow"
    package.mkdir(parents=True)
    _install_venv(parent)
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", package)
    monkeypatch.setattr(wsl_bridge.shutil, "which", lambda _name: "/usr/bin/python3")

    assert wsl_bridge._python_executable() == "/usr/bin/python3"


def _physical_summary(version: int, limit: int, final_wns: float) -> dict:
    trajectory = [
        {
            "iteration": 0,
            "wns_ns": -0.8,
            "tns_ns": -2.0,
            "num_violations": 3,
            "setup_violation_count": 3,
            "hold_violation_count": 0,
            "timing_met": False,
            "runtime_s": 30.0,
            "changes": {"mode": "baseline"},
            "seg_ccr": {"reported_setup_path_count": 2},
        },
        {
            "iteration": 1,
            "wns_ns": final_wns,
            "tns_ns": -0.5,
            "num_violations": 1,
            "setup_violation_count": 1,
            "hold_violation_count": 0,
            "timing_met": final_wns >= 0,
            "runtime_s": 45.0,
            "changes": {"PLACE_DENSITY": "0.75"},
            "seg_ccr": {
                "reported_setup_path_count": 1,
                "ccr": {"causal_edges": [{"cause": "Placement change", "score": 0.8}]},
            },
        },
    ]
    return {
        "version": version,
        "mode": "rtl",
        "design": "demo_counter",
        "physical_pnr_completed": True,
        "max_iterations_requested": limit,
        "requested_clock_period_ns": 10.0,
        "physical_constraint_source": "input_sdc",
        "input_sdc": {"staged_sha256": "same-sdc"},
        "rtl_inputs": [{"path": "demo_counter.sv", "sha256": "same-rtl"}],
        "real_trajectory": trajectory,
        "physical_feedback_history": [
            {"iteration": 0, "status": "seg_built"},
            {"iteration": 1, "status": "seg_built"},
        ],
    }


def test_comparison_history_lists_versioned_runs_and_deduplicates_latest_copy(monkeypatch, tmp_path):
    project = tmp_path / "project"
    results = project / "results"
    latest = project / "gli_flow_runs" / "demo_counter"
    results.mkdir(parents=True)
    latest.mkdir(parents=True)
    first = _physical_summary(version=1, limit=2, final_wns=-0.2)
    second = _physical_summary(version=2, limit=5, final_wns=0.1)
    (results / "demo_counter_v1_summary.json").write_text(json.dumps(first), encoding="utf-8")
    (results / "demo_counter_v2_summary.json").write_text(json.dumps(second), encoding="utf-8")
    (latest / "gli_flow_summary.json").write_text(json.dumps(second), encoding="utf-8")
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", project)

    runs = wsl_bridge._comparison_run_history()

    assert len(runs) == 2
    assert {run["max_iterations_requested"] for run in runs} == {2, 5}
    assert all(run["physical_iterations_completed"] == 1 for run in runs)
    newer = next(run for run in runs if run["version"] == 2)
    assert newer["trajectory"][1]["top_cause"] == "Placement change"
    assert newer["summary_path"].endswith("demo_counter_v2_summary.json")


def test_history_command_emits_comparison_history_event(monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / "results").mkdir(parents=True)
    (project / "results" / "run_summary.json").write_text(
        json.dumps(_physical_summary(version=1, limit=3, final_wns=0.0)),
        encoding="utf-8",
    )
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", project)
    emitted = []
    monkeypatch.setattr(wsl_bridge, "emit", lambda event, **payload: emitted.append((event, payload)))

    assert wsl_bridge._history() == 0
    assert emitted[0][0] == "comparison_history"
    assert emitted[0][1]["runs"][0]["max_iterations_requested"] == 3

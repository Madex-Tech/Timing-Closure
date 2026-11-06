#!/usr/bin/env python3
"""Validate and export paper data from one tagged physical-run matrix."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any


# The journal study is intentionally limited to the two requested designs.
# Other tagged runs may remain in the experiment directory, but are excluded
# from this export and its completeness checks.
# Journal scope: UART and Ibex only. Archived runs for other designs are not
# included in the paper export or its completeness checks.
DESIGNS = ("uart", "ibex")
EXPECTED = {(design, frequency) for design in DESIGNS for frequency in (50, 100)}


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"Missing or invalid numeric field {name}: {value!r}")
    return float(value)


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def collect_incomplete_points(
    run_root: Path, manifest: dict[str, Any], experiment_root: Path
) -> list[dict[str, Any]]:
    """Collect hash checked per point evidence when a case lacks full validation."""
    top = str(manifest.get("top_module") or manifest.get("design") or "")
    points_root = run_root / "workspace" / "gli_flow_runs" / top
    points: list[dict[str, Any]] = []
    for iteration in range(6):
        point_root = points_root / f"iter_{iteration}"
        summary_path = point_root / "summary.json"
        timing_path = point_root / "physical_timing.rpt"
        if not summary_path.is_file() or not timing_path.is_file():
            continue
        summary = read_json(summary_path)
        report_text = timing_path.read_text(encoding="utf-8", errors="replace")
        report_fields: dict[str, str] = {}
        for key, pattern in {
            "wns_ns": r"(?m)^worst slack max\s+([-+0-9.eE]+)\s*$",
            "tns_ns": r"(?m)^tns max\s+([-+0-9.eE]+)\s*$",
            "setup_violation_count": r"(?m)^setup violation count\s+(\d+)\s*$",
            "hold_violation_count": r"(?m)^hold violation count\s+(\d+)\s*$",
        }.items():
            match = re.search(pattern, report_text)
            if match:
                report_fields[key] = match.group(1)
        report_meta = summary.get("timing_report") or {}
        actual_report_hash = digest(timing_path)
        expected_report_hash = str(report_meta.get("sha256") or "")
        if expected_report_hash != actual_report_hash:
            raise ValueError(f"{run_root.name}/iter_{iteration}: timing report digest mismatch")
        for field in ("wns_ns", "tns_ns", "setup_violation_count", "hold_violation_count"):
            if field not in report_fields:
                raise ValueError(f"{run_root.name}/iter_{iteration}: missing {field} in physical timing report")
        wns = finite_number(summary.get("wns_ns"), f"{run_root.name} iteration {iteration} WNS")
        tns = finite_number(summary.get("tns_ns"), f"{run_root.name} iteration {iteration} TNS")
        if abs(wns - float(report_fields["wns_ns"])) > 0.011:
            raise ValueError(f"{run_root.name}/iter_{iteration}: WNS disagrees with timing report")
        if abs(tns - float(report_fields["tns_ns"])) > 0.011:
            raise ValueError(f"{run_root.name}/iter_{iteration}: TNS disagrees with timing report")
        points.append({
            "run": run_root.name,
            "design": manifest.get("design"),
            "frequency_mhz": manifest.get("frequency_mhz"),
            "clock_period_ns": manifest.get("clock_period_ns"),
            "iteration": iteration,
            "wns_ns": wns,
            "tns_ns": tns,
            "setup_violation_count": int(report_fields["setup_violation_count"]),
            "hold_violation_count": int(report_fields["hold_violation_count"]),
            "run_manifest_status": manifest.get("status"),
            "case_validation": "incomplete_case_not_in_complete_case_statistics",
            "gds_validated": False,
            "summary_sha256": digest(summary_path),
            "timing_report_sha256": actual_report_hash,
            "summary_relative_path": summary_path.relative_to(experiment_root).as_posix(),
            "timing_report_relative_path": timing_path.relative_to(experiment_root).as_posix(),
        })
    return points


def validate_run(run_root: Path, manifest: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    name = run_root.name
    design = str(manifest.get("design"))
    frequency = int(manifest.get("frequency_mhz", 0))
    period = 1000.0 / frequency if frequency else 0.0
    if manifest.get("status") != "completed":
        raise ValueError(f"{name}: manifest status is {manifest.get('status')!r}")
    if manifest.get("physical_pnr_completed") is not True or summary.get("physical_pnr_completed") is not True:
        raise ValueError(f"{name}: physical PnR is not recorded complete")
    if manifest.get("docker_used") is not False:
        raise ValueError(f"{name}: backend is not explicitly recorded as Docker-free")
    if design not in set(DESIGNS) or frequency not in {50, 100}:
        raise ValueError(f"{name}: unexpected matrix identity {design}/{frequency}")
    expected_top = str(manifest.get("top_module") or design)
    if summary.get("design") != expected_top:
        raise ValueError(
            f"{name}: summary top {summary.get('design')!r} does not match "
            f"manifest top module {expected_top!r}"
        )
    if abs(float(manifest.get("clock_period_ns", -1)) - period) > 1e-9:
        raise ValueError(f"{name}: manifest period does not match frequency")
    if summary.get("max_iterations_requested") != 5 or summary.get("fixed_iterations_requested") is not True:
        raise ValueError(f"{name}: expected five fixed physical iterations")

    trajectory = summary.get("real_trajectory")
    if not isinstance(trajectory, list) or [item.get("iteration") for item in trajectory] != list(range(6)):
        raise ValueError(f"{name}: trajectory does not contain baseline plus iterations 1 through 5")
    for item in trajectory:
        feedback = item.get("seg_ccr") or {}
        if item.get("timing_evidence_complete") is not True:
            raise ValueError(f"{name}: incomplete timing evidence at iteration {item.get('iteration')}")
        if feedback.get("validation_errors"):
            raise ValueError(f"{name}: SEG validation errors at iteration {item.get('iteration')}")
        if not feedback.get("seg_checksum"):
            raise ValueError(f"{name}: missing SEG checksum at iteration {item.get('iteration')}")
        finite_number(item.get("wns_ns"), f"{name} WNS")
        finite_number(item.get("tns_ns"), f"{name} TNS")
        for metric in ("setup_violation_count", "hold_violation_count"):
            value = item.get(metric)
            if not isinstance(value, int) or value < 0:
                raise ValueError(
                    f"{name}: missing or invalid {metric} at iteration {item.get('iteration')}"
                )
        expected_timing_met = (
            float(item["wns_ns"]) >= 0.0
            and abs(float(item["tns_ns"])) <= 1e-12
            and item["setup_violation_count"] == 0
            and item["hold_violation_count"] == 0
        )
        if item.get("timing_met") is not expected_timing_met:
            raise ValueError(
                f"{name}: timing_met disagrees with WNS, TNS, setup, and hold checks "
                f"at iteration {item.get('iteration')}"
            )

    gds = summary.get("gds_output") or {}
    gds_path = Path(str(gds.get("path") or ""))
    if not gds_path.is_file():
        raise ValueError(f"{name}: final GDSII file is missing")
    actual_hash = digest(gds_path)
    if actual_hash != gds.get("sha256") or gds_path.stat().st_size != gds.get("size_bytes"):
        raise ValueError(f"{name}: final GDSII hash or size does not match summary")
    manifest_gds = manifest.get("gds_output") or {}
    if manifest_gds.get("sha256") != actual_hash or manifest_gds.get("size_bytes") != gds_path.stat().st_size:
        raise ValueError(f"{name}: final GDSII hash or size does not match run manifest")
    selected_iteration = gds.get("best_iteration")
    selected = next((item for item in trajectory if item.get("iteration") == selected_iteration), None)
    if selected is None:
        raise ValueError(f"{name}: selected GDS iteration is absent from the timing trajectory")
    if summary.get("timing_closed_physical") is not selected.get("timing_met"):
        raise ValueError(f"{name}: physical closure flag disagrees with selected GDS timing checks")

    return {
        "run": name,
        "design": design,
        "frequency_mhz": frequency,
        "clock_period_ns": period,
        "physical_pnr_completed": True,
        "timing_closed_physical": summary.get("timing_closed_physical"),
        "selected_gds_meets_timing_checks": selected.get("timing_met"),
        "all_physical_points_meet_timing_checks": all(
            bool(item.get("timing_met")) for item in trajectory
        ),
        "points_with_setup_violations": sum(
            item["setup_violation_count"] > 0 for item in trajectory
        ),
        "points_with_hold_violations": sum(
            item["hold_violation_count"] > 0 for item in trajectory
        ),
        "signoff_status": summary.get("signoff_status"),
        "iterations_recorded": len(trajectory),
        "selected_gds_iteration": selected_iteration,
        "wns_at_selected_gds_ns": selected.get("wns_ns"),
        "max_observed_wns_ns": max(float(item["wns_ns"]) for item in trajectory),
        "gds_size_bytes": gds_path.stat().st_size,
        "gds_sha256": actual_hash,
        "run_sdc_sha256": manifest.get("run_sdc_sha256"),
        "source_sdc_sha256": manifest.get("source_sdc_sha256"),
        "backend": manifest.get("backend"),
        "docker_used": manifest.get("docker_used"),
        "software_revision": manifest.get("software_revision"),
        "software_source_hashes_json": json.dumps(manifest.get("software_source_hashes") or [], sort_keys=True),
        "source_inputs_json": json.dumps(manifest.get("source_inputs") or [], sort_keys=True),
    }


def export(experiment_root: Path, output_root: Path, run_tag: str, allow_partial: bool) -> dict[str, Any]:
    paper_runs = experiment_root / "outputs" / "paper_runs"
    run_rows: list[dict[str, Any]] = []
    trajectory_rows: list[dict[str, Any]] = []
    path_rows: list[dict[str, Any]] = []
    ccr_rows: list[dict[str, Any]] = []
    edge_rows: list[dict[str, Any]] = []
    incomplete_point_rows: list[dict[str, Any]] = []
    pending: list[str] = []
    seen: set[tuple[str, int]] = set()

    for run_root in sorted(path for path in paper_runs.iterdir() if path.is_dir()):
        manifest_path = run_root / "run_manifest.json"
        if not manifest_path.is_file():
            continue
        manifest = read_json(manifest_path)
        if manifest.get("run_tag") != run_tag:
            continue
        if str(manifest.get("design")) not in DESIGNS:
            continue
        key = (str(manifest.get("design")), int(manifest.get("frequency_mhz", 0)))
        summary_path = run_root / "gli_flow_summary.json"
        if manifest.get("status") != "completed" or not summary_path.is_file():
            pending.append(f"{run_root.name}: {manifest.get('status', 'summary missing')}")
            incomplete_point_rows.extend(collect_incomplete_points(run_root, manifest, experiment_root))
            continue
        summary = read_json(summary_path)
        row = validate_run(run_root, manifest, summary)
        if key in seen:
            raise ValueError(f"Duplicate completed matrix entry for {key}")
        seen.add(key)
        run_rows.append(row)

        for item in summary["real_trajectory"]:
            feedback = item.get("seg_ccr") or {}
            ccr = feedback.get("ccr") or {}
            iteration = int(item["iteration"])
            trajectory_rows.append({
                "run": run_root.name,
                "design": row["design"],
                "frequency_mhz": row["frequency_mhz"],
                "clock_period_ns": row["clock_period_ns"],
                "iteration": iteration,
                "wns_ns": item["wns_ns"],
                "tns_ns": item["tns_ns"],
                "timing_met": item.get("timing_met"),
                "setup_violation_count": item.get("setup_violation_count"),
                "hold_violation_count": item.get("hold_violation_count"),
                "runtime_s": item.get("runtime_s"),
                "reported_setup_path_count": feedback.get("reported_setup_path_count", 0),
                "seg_checksum": feedback.get("seg_checksum"),
                "ccr_status": ccr.get("analysis_status", "no_comparison"),
                "degraded_paths": ccr.get("degraded_paths", 0),
                "candidate_cause_count": ccr.get("candidate_cause_count", 0),
                "ranked_cause_count": ccr.get("ranked_cause_count", 0),
            })
            graphs = feedback.get("seg_path_graphs") or []
            if not graphs and isinstance(feedback.get("seg_path_graph"), dict):
                graphs = [feedback["seg_path_graph"]]
            for graph in graphs:
                path_rows.append({
                    "run": run_root.name,
                    "design": row["design"],
                    "frequency_mhz": row["frequency_mhz"],
                    "iteration": iteration,
                    "path_key": graph.get("path_key"),
                    "source": graph.get("source"),
                    "endpoint": graph.get("endpoint"),
                    "slack_ns": graph.get("slack_ns"),
                    "arrival_ns": graph.get("arrival_ns"),
                    "effective_arrival_ns": graph.get("effective_arrival_ns"),
                    "required_ns": graph.get("required_ns"),
                    "data_delay_ns": graph.get("data_delay_ns"),
                    "reported_cell_arc_count": graph.get("reported_cell_arc_count"),
                    "cells_json": json.dumps(graph.get("cells") or [], sort_keys=True),
                    "scope": graph.get("scope"),
                })
            for cause in ccr.get("cause_rankings") or []:
                ccr_rows.append({
                    "run": run_root.name,
                    "design": row["design"],
                    "frequency_mhz": row["frequency_mhz"],
                    "iteration": iteration,
                    "rank": cause.get("rank"),
                    "event_type": cause.get("event_type"),
                    "node_key": cause.get("node_key"),
                    "cause": cause.get("cause"),
                    "score": cause.get("score"),
                    "score_aggregation": cause.get("score_aggregation"),
                    "supporting_path_count": cause.get("supporting_path_count"),
                    "component_scores_json": json.dumps(cause.get("component_scores") or {}, sort_keys=True),
                    "evidence_json": json.dumps(cause.get("evidence") or [], sort_keys=True),
                })
            for edge in ccr.get("causal_edges") or []:
                edge_rows.append({
                    "run": run_root.name,
                    "design": row["design"],
                    "frequency_mhz": row["frequency_mhz"],
                    "iteration": iteration,
                    "rank": edge.get("rank"),
                    "node_key": edge.get("node_key"),
                    "path_key": edge.get("path_key"),
                    "score": edge.get("score"),
                    "component_scores_json": json.dumps(edge.get("component_scores") or {}, sort_keys=True),
                    "evidence_json": json.dumps(edge.get("evidence") or [], sort_keys=True),
                })

    missing = sorted(EXPECTED - seen)
    if not run_rows:
        raise ValueError(f"No validated completed runs found for tag {run_tag!r}; pending={pending}")
    if (missing or pending) and not allow_partial:
        raise ValueError(f"Matrix is incomplete; missing={missing}, pending={pending}")

    output_root.mkdir(parents=True, exist_ok=True)
    write_csv(output_root / "physical_runs.csv", list(run_rows[0]), run_rows)
    write_csv(output_root / "timing_trajectory.csv", [
        "run", "design", "frequency_mhz", "clock_period_ns", "iteration", "wns_ns", "tns_ns",
        "timing_met", "setup_violation_count", "hold_violation_count", "runtime_s",
        "reported_setup_path_count", "seg_checksum", "ccr_status", "degraded_paths",
        "candidate_cause_count", "ranked_cause_count",
    ], trajectory_rows)
    write_csv(output_root / "seg_reported_paths.csv", [
        "run", "design", "frequency_mhz", "iteration", "path_key", "source", "endpoint", "slack_ns",
        "arrival_ns", "effective_arrival_ns", "required_ns", "data_delay_ns", "reported_cell_arc_count",
        "cells_json", "scope",
    ], path_rows)
    write_csv(output_root / "ccr_cause_rankings.csv", [
        "run", "design", "frequency_mhz", "iteration", "rank", "event_type", "node_key", "cause",
        "score", "score_aggregation", "supporting_path_count", "component_scores_json", "evidence_json",
    ], ccr_rows)
    write_csv(output_root / "ccr_path_edges.csv", [
        "run", "design", "frequency_mhz", "iteration", "rank", "node_key", "path_key", "score",
        "component_scores_json", "evidence_json",
    ], edge_rows)
    write_csv(output_root / "incomplete_physical_points.csv", [
        "run", "design", "frequency_mhz", "clock_period_ns", "iteration", "wns_ns", "tns_ns",
        "setup_violation_count", "hold_violation_count", "run_manifest_status", "case_validation",
        "gds_validated", "summary_sha256", "timing_report_sha256", "summary_relative_path",
        "timing_report_relative_path",
    ], incomplete_point_rows)

    report = {
        "run_tag": run_tag,
        "expected_matrix_cases": [list(item) for item in sorted(EXPECTED)],
        "validated_cases": [list((row["design"], row["frequency_mhz"])) for row in run_rows],
        "missing_cases": [list(item) for item in missing],
        "pending_runs": pending,
        "validated_run_count": len(run_rows),
        "trajectory_points": len(trajectory_rows),
        "seg_path_records": len(path_rows),
        "ccr_ranked_causes": len(ccr_rows),
        "ccr_path_edges": len(edge_rows),
        "incomplete_physical_points": len(incomplete_point_rows),
        "all_validated_runs_physical_pnr_complete": all(
            row["physical_pnr_completed"] for row in run_rows
        ),
        "all_runs_physical_pnr_complete": (
            len(run_rows) == len(EXPECTED)
            and not missing
            and not pending
            and all(row["physical_pnr_completed"] for row in run_rows)
        ),
        "all_runs_signoff_verified": (
            len(run_rows) == len(EXPECTED)
            and not missing
            and not pending
            and all(row["signoff_status"] == "verified" for row in run_rows)
        ),
    }
    (output_root / "evidence_summary.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = [
        "# GLI-FLOW paper evidence export",
        "",
        f"Run tag: {run_tag}",
        f"Validated completed matrix cases: {len(run_rows)} of {len(EXPECTED)}",
        f"Trajectory points: {len(trajectory_rows)}",
        f"SEG reported paths: {len(path_rows)}",
        f"CCR ranked causes: {len(ccr_rows)}",
        f"Incomplete case physical points with report hash checks: {len(incomplete_point_rows)}",
        "",
        "Only completed manifests whose timing records, SEG checks, and GDS size/hash validate are included.",
        "CCR rows preserve the implementation's deterministic heuristic scores; an empty table means no cause was ranked in those run pairs.",
        "Single-corner timing closure is not foundry signoff.",
        "",
        "Incomplete manifest entries (the state is the last recorded manifest value and does not confirm a live process):",
        *(f"- {item}" for item in (pending + [f"{design} at {frequency} MHz" for design, frequency in missing])),
    ]
    (output_root / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--run-tag", default="ieee_v2")
    parser.add_argument("--allow-partial", action="store_true")
    args = parser.parse_args()
    report = export(args.experiment_root.resolve(), args.output_root.resolve(), args.run_tag, args.allow_partial)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

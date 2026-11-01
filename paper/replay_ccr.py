#!/usr/bin/env python3
"""Replay SEG/CCR from completed physical reports without rerunning PnR."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from paper.export_results import DESIGNS, EXPECTED, read_json, validate_run, write_csv
from src.runners.orfs_runner import ORFSRunResult
from src.runners.physical_feedback import PhysicalFeedbackTracker


SEG_SOURCE_FILES = (
    "src/runners/physical_feedback.py",
    "src/seg/builder.py",
    "src/seg/diff.py",
    "src/seg/graph.py",
    "src/parsers/opensta_timing.py",
    "src/ccr/resolver.py",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _recorded_hashes(manifest: dict[str, Any]) -> dict[str, str]:
    return {
        str(item.get("path")): str(item.get("sha256"))
        for item in manifest.get("software_source_hashes") or []
        if isinstance(item, dict)
    }


def _seg_source_provenance(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    recorded = _recorded_hashes(manifest)
    result = {}
    for relative in SEG_SOURCE_FILES:
        source = PROJECT_ROOT / relative
        if not source.is_file():
            raise FileNotFoundError(f"SEG replay source is missing: {source}")
        replay_hash = sha256(source)
        recorded_hash = recorded.get(relative)
        result[relative] = {
            "physical_run_sha256": recorded_hash,
            "replay_sha256": replay_hash,
            "physical_run_hash_recorded": recorded_hash is not None,
            "matches_physical_run": recorded_hash == replay_hash if recorded_hash else None,
        }
    return result


def _iteration_report(run_root: Path, top_module: str, iteration: int) -> tuple[Path, dict[str, Any]]:
    iteration_dir = run_root / "workspace" / "gli_flow_runs" / top_module / f"iter_{iteration}"
    iteration_summary_path = iteration_dir / "summary.json"
    if not iteration_summary_path.is_file():
        raise FileNotFoundError(f"Per-iteration physical summary is missing: {iteration_summary_path}")
    iteration_summary = read_json(iteration_summary_path)
    timing_report = iteration_summary.get("timing_report") or {}
    snapshot = Path(str(timing_report.get("snapshot_path") or ""))
    if not snapshot.is_absolute():
        snapshot = iteration_dir / snapshot
    if not snapshot.is_file():
        raise FileNotFoundError(f"Immutable timing report snapshot is missing: {snapshot}")
    actual_hash = sha256(snapshot)
    if actual_hash != timing_report.get("sha256"):
        raise ValueError(f"Per-iteration report hash does not match: {snapshot}")
    if snapshot.stat().st_size != timing_report.get("size_bytes"):
        raise ValueError(f"Per-iteration report size does not match: {snapshot}")
    return snapshot, iteration_summary


def replay_run(run_root: Path, manifest: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    name = run_root.name
    source_provenance = _seg_source_provenance(manifest)
    validate_run(run_root, manifest, summary)

    design = str(manifest["design"])
    frequency = int(manifest["frequency_mhz"])
    tracker = PhysicalFeedbackTracker(str(summary["design"]), llm_call_fn=None)
    report_records: list[dict[str, Any]] = []
    replayed: list[dict[str, Any]] = []
    baseline_config = (summary.get("physical_baseline") or {}).get("baseline_config") or {}

    trajectory = sorted(summary["real_trajectory"], key=lambda item: int(item["iteration"]))
    for item in trajectory:
        feedback = item.get("seg_ccr") or {}
        top_module = str(manifest.get("top_module") or summary["design"])
        report_path, iteration_summary = _iteration_report(run_root, top_module, int(item["iteration"]))
        if not math.isclose(float(iteration_summary.get("wns_ns")), float(item["wns_ns"]), rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(f"{name}: per-iteration WNS differs from the run summary at iteration {item['iteration']}")
        if not math.isclose(float(iteration_summary.get("tns_ns")), float(item["tns_ns"]), rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(f"{name}: per-iteration TNS differs from the run summary at iteration {item['iteration']}")
        report_text = report_path.read_text(encoding="utf-8", errors="replace")
        report_hash = sha256(report_path)
        iteration = int(item["iteration"])
        config = item.get("config") if isinstance(item.get("config"), dict) else None
        if config is None:
            if iteration != 0:
                raise ValueError(f"{name}: missing physical configuration for iteration {iteration}")
            config = baseline_config

        wns = float(item["wns_ns"])
        tns = float(item["tns_ns"])
        setup_count = int(item.get("setup_violation_count") or 0)
        hold_count = int(item.get("hold_violation_count") or 0)
        result = ORFSRunResult(
            success=True,
            wns_ns=wns,
            tns_ns=tns,
            num_violations=setup_count + hold_count,
            setup_violation_count=setup_count,
            hold_violation_count=hold_count,
            timing_evidence_complete=bool(item.get("timing_evidence_complete")),
            timing_report_path=str(report_path),
            timing_report_text=report_text,
        )
        snapshot = tracker.record(
            result,
            iteration=iteration,
            clock_period_ns=float(manifest["clock_period_ns"]),
            config=config,
        )
        if snapshot.seg is None:
            raise ValueError(f"{name}: SEG rebuild failed at iteration {iteration}")
        if snapshot.summary.get("validation_errors"):
            raise ValueError(f"{name}: replayed SEG validation failed at iteration {iteration}")
        if not feedback.get("seg_checksum"):
            raise ValueError(f"{name}: physical-run SEG checksum is missing at iteration {iteration}")
        if not math.isclose(snapshot.seg.wns_ns, wns, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(f"{name}: replayed WNS differs at iteration {iteration}")
        if not math.isclose(snapshot.seg.tns_ns, tns, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(f"{name}: replayed TNS differs at iteration {iteration}")

        replayed_ccr = snapshot.summary.get("ccr") or {}
        replay_path_graphs = snapshot.summary.get("seg_path_graphs") or []
        replay_path_count = len(replay_path_graphs)
        replayed.append({
            "iteration": iteration,
            "report_sha256": report_hash,
            "seg_checksum": snapshot.seg.checksum,
            "wns_ns": wns,
            "tns_ns": tns,
            "timing_met": item.get("timing_met"),
            "setup_violation_count": setup_count,
            "hold_violation_count": hold_count,
            "runtime_s": item.get("runtime_s"),
            "physical_run_seg_checksum": feedback.get("seg_checksum"),
            "physical_run_reported_setup_path_count": int(
                feedback.get("reported_setup_path_count") or 0
            ),
            "replay_reported_setup_path_count": replay_path_count,
            "analysis_status": replayed_ccr.get("analysis_status", "baseline"),
            "degraded_paths": replayed_ccr.get("degraded_paths", 0),
            "candidate_cause_count": replayed_ccr.get("candidate_cause_count", 0),
            "candidate_exclusion_counts": replayed_ccr.get("candidate_exclusion_counts", {}),
            "candidate_filter_policy": replayed_ccr.get("candidate_filter_policy", ""),
            "ranked_cause_count": replayed_ccr.get("ranked_cause_count", 0),
            "scored_path_edge_count": replayed_ccr.get("scored_path_edge_count", 0),
            "scoring_method": replayed_ccr.get("scoring_method", ""),
            "scoring_weights": replayed_ccr.get("scoring_weights", {}),
            "cause_rankings": replayed_ccr.get("cause_rankings", []),
            "causal_edges": replayed_ccr.get("causal_edges", []),
            "path_graphs": replay_path_graphs,
        })
        report_records.append({
            "iteration": iteration,
            "report_sha256": report_hash,
            "physical_run_reported_setup_path_count": int(
                feedback.get("reported_setup_path_count") or 0
            ),
            "replay_reported_setup_path_count": replay_path_count,
            "physical_run_seg_checksum": feedback.get("seg_checksum"),
            "replay_seg_checksum": snapshot.seg.checksum,
        })

    return {
        "run": name,
        "design": design,
        "frequency_mhz": frequency,
        "clock_period_ns": float(manifest["clock_period_ns"]),
        "run_software_revision": manifest.get("software_revision"),
        "run_resolver_sha256": _recorded_hashes(manifest).get("src/ccr/resolver.py"),
        "replay_resolver_sha256": sha256(PROJECT_ROOT / "src/ccr/resolver.py"),
        "seg_source_provenance": source_provenance,
        "report_records": report_records,
        "iterations": replayed,
    }


def export(experiment_root: Path, output_root: Path, run_tag: str, allow_partial: bool) -> dict[str, Any]:
    paper_runs = experiment_root / "outputs" / "paper_runs"
    if not paper_runs.is_dir():
        raise FileNotFoundError(f"Paper run directory is missing: {paper_runs}")
    runs: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    pending: list[str] = []

    for run_root in sorted(path for path in paper_runs.iterdir() if path.is_dir()):
        manifest_path = run_root / "run_manifest.json"
        if not manifest_path.is_file():
            continue
        manifest = read_json(manifest_path)
        if manifest.get("run_tag") != run_tag:
            continue
        if str(manifest.get("design")) not in DESIGNS:
            continue
        summary_path = run_root / "gli_flow_summary.json"
        if manifest.get("status") != "completed" or not summary_path.is_file():
            pending.append(f"{run_root.name}: {manifest.get('status', 'summary missing')}")
            continue
        summary = read_json(summary_path)
        key = (str(manifest.get("design")), int(manifest.get("frequency_mhz", 0)))
        if key in seen:
            raise ValueError(f"Duplicate completed matrix case: {key}")
        seen.add(key)
        runs.append(replay_run(run_root, manifest, summary))

    missing = sorted(EXPECTED - seen)
    if not runs:
        raise ValueError(f"No completed cases found for run tag {run_tag!r}; pending={pending}")
    if (missing or pending) and not allow_partial:
        raise ValueError(f"Matrix is incomplete; missing={missing}, pending={pending}")

    output_root.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 2,
        "run_tag": run_tag,
        "analysis": "offline replay from immutable OpenSTA timing report snapshots using the current SEG/CCR sources; no physical design rerun",
        "validated_runs": len(runs),
        "expected_runs": len(EXPECTED),
        "missing_cases": [list(item) for item in missing],
        "pending_runs": pending,
        "resolver_sha256": sha256(PROJECT_ROOT / "src/ccr/resolver.py"),
        "replay_seg_sources": {
            relative: sha256(PROJECT_ROOT / relative)
            for relative in SEG_SOURCE_FILES
        },
        "runs": runs,
    }
    json_path = output_root / "ccr_replay.json"
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    status_rows = []
    trajectory_rows = []
    path_rows = []
    cause_rows = []
    edge_rows = []
    for run in runs:
        for item in run["iterations"]:
            trajectory_rows.append({
                "run": run["run"],
                "design": run["design"],
                "frequency_mhz": run["frequency_mhz"],
                "clock_period_ns": run["clock_period_ns"],
                "iteration": item["iteration"],
                "wns_ns": item["wns_ns"],
                "tns_ns": item["tns_ns"],
                "timing_met": item["timing_met"],
                "setup_violation_count": item["setup_violation_count"],
                "hold_violation_count": item["hold_violation_count"],
                "runtime_s": item["runtime_s"],
                "reported_setup_path_count": item["replay_reported_setup_path_count"],
                "seg_checksum": item["seg_checksum"],
                "ccr_status": item["analysis_status"],
                "degraded_paths": item["degraded_paths"],
                "candidate_cause_count": item["candidate_cause_count"],
                "ranked_cause_count": item["ranked_cause_count"],
                "candidate_exclusion_counts_json": json.dumps(
                    item["candidate_exclusion_counts"], sort_keys=True
                ),
                "candidate_filter_policy": item["candidate_filter_policy"],
            })
            status_rows.append({
                "run": run["run"],
                "design": run["design"],
                "frequency_mhz": run["frequency_mhz"],
                "iteration": item["iteration"],
                "analysis_status": item["analysis_status"],
                "degraded_paths": item["degraded_paths"],
                "candidate_cause_count": item["candidate_cause_count"],
                "candidate_exclusion_counts_json": json.dumps(
                    item["candidate_exclusion_counts"], sort_keys=True
                ),
                "candidate_filter_policy": item["candidate_filter_policy"],
                "ranked_cause_count": item["ranked_cause_count"],
                "scored_path_edge_count": item["scored_path_edge_count"],
                "scoring_method": item["scoring_method"],
                "scoring_weights_json": json.dumps(item["scoring_weights"], sort_keys=True),
                "report_sha256": item["report_sha256"],
                "physical_run_seg_checksum": item["physical_run_seg_checksum"],
                "replay_seg_checksum": item["seg_checksum"],
                "physical_run_reported_setup_path_count": item[
                    "physical_run_reported_setup_path_count"
                ],
                "replay_reported_setup_path_count": item[
                    "replay_reported_setup_path_count"
                ],
            })
            for graph in item["path_graphs"]:
                path_rows.append({
                    "run": run["run"],
                    "design": run["design"],
                    "frequency_mhz": run["frequency_mhz"],
                    "iteration": item["iteration"],
                    "path_key": graph.get("path_key"),
                    "source": graph.get("source"),
                    "endpoint": graph.get("endpoint"),
                    "path_group": graph.get("path_group"),
                    "path_type": graph.get("path_type"),
                    "slack_ns": graph.get("slack_ns"),
                    "arrival_ns": graph.get("arrival_ns"),
                    "effective_arrival_ns": graph.get("effective_arrival_ns"),
                    "required_ns": graph.get("required_ns"),
                    "data_delay_ns": graph.get("data_delay_ns"),
                    "reported_cell_arc_count": graph.get("reported_cell_arc_count"),
                    "ordered_traversal_ids_json": json.dumps(
                        graph.get("ordered_traversal_ids") or [], sort_keys=True
                    ),
                    "cells_json": json.dumps(graph.get("cells") or [], sort_keys=True),
                    "scope": graph.get("scope"),
                })
            for cause in item["cause_rankings"]:
                cause_rows.append({
                    "run": run["run"],
                    "design": run["design"],
                    "frequency_mhz": run["frequency_mhz"],
                    "iteration": item["iteration"],
                    "rank": cause.get("rank"),
                    "event_type": cause.get("event_type"),
                    "node_key": cause.get("node_key"),
                    "fingerprint": cause.get("fingerprint"),
                    "cause": cause.get("cause"),
                    "score": cause.get("score"),
                    "score_aggregation": cause.get("score_aggregation"),
                    "supporting_path_count": cause.get("supporting_path_count"),
                    "affected_paths_json": json.dumps(cause.get("affected_paths") or [], sort_keys=True),
                    "component_scores_json": json.dumps(cause.get("component_scores") or {}, sort_keys=True),
                    "evidence_json": json.dumps(cause.get("evidence") or [], sort_keys=True),
                })
            for edge in item["causal_edges"]:
                edge_rows.append({
                    "run": run["run"],
                    "design": run["design"],
                    "frequency_mhz": run["frequency_mhz"],
                    "iteration": item["iteration"],
                    "pair_rank": edge.get("rank"),
                    "event_type": edge.get("event_type"),
                    "node_key": edge.get("node_key"),
                    "path_key": edge.get("path_key"),
                    "fingerprint": edge.get("fingerprint"),
                    "cause": edge.get("cause"),
                    "score": edge.get("score"),
                    "component_scores_json": json.dumps(edge.get("component_scores") or {}, sort_keys=True),
                    "evidence_json": json.dumps(edge.get("evidence") or [], sort_keys=True),
                })

    write_csv(output_root / "timing_trajectory.csv", [
        "run", "design", "frequency_mhz", "clock_period_ns", "iteration", "wns_ns", "tns_ns",
        "timing_met", "setup_violation_count", "hold_violation_count", "runtime_s",
        "reported_setup_path_count", "seg_checksum", "ccr_status", "degraded_paths",
        "candidate_cause_count", "ranked_cause_count", "candidate_exclusion_counts_json",
        "candidate_filter_policy",
    ], trajectory_rows)
    write_csv(output_root / "seg_reported_paths.csv", [
        "run", "design", "frequency_mhz", "iteration", "path_key", "source", "endpoint",
        "path_group", "path_type", "slack_ns", "arrival_ns", "effective_arrival_ns", "required_ns",
        "data_delay_ns", "reported_cell_arc_count", "ordered_traversal_ids_json", "cells_json", "scope",
    ], path_rows)

    write_csv(output_root / "ccr_iteration_status.csv", [
        "run", "design", "frequency_mhz", "iteration", "analysis_status", "degraded_paths",
        "candidate_cause_count", "candidate_exclusion_counts_json", "candidate_filter_policy",
        "ranked_cause_count", "scored_path_edge_count", "scoring_method",
        "scoring_weights_json", "report_sha256", "physical_run_seg_checksum", "replay_seg_checksum",
        "physical_run_reported_setup_path_count", "replay_reported_setup_path_count",
    ], status_rows)
    write_csv(output_root / "ccr_cause_rankings.csv", [
        "run", "design", "frequency_mhz", "iteration", "rank", "event_type", "node_key",
        "fingerprint", "cause", "score", "score_aggregation", "supporting_path_count",
        "affected_paths_json", "component_scores_json", "evidence_json",
    ], cause_rows)
    write_csv(output_root / "ccr_path_edges.csv", [
        "run", "design", "frequency_mhz", "iteration", "pair_rank", "event_type", "node_key",
        "path_key", "fingerprint", "cause", "score", "component_scores_json", "evidence_json",
    ], edge_rows)

    # Keep the compact status files consistent with the replayed ranking data.
    # The first pass exporter reads rankings embedded in older physical-run
    # summaries; replay replaces those rows with rankings rebuilt from the
    # immutable timing reports and current SEG/CCR implementation.
    evidence_path = output_root / "evidence_summary.json"
    if evidence_path.is_file():
        evidence = read_json(evidence_path)
        evidence.update({
            "run_tag": run_tag,
            "validated_cases": [
                [run["design"], run["frequency_mhz"]] for run in runs
            ],
            "missing_cases": [list(item) for item in missing],
            "pending_runs": pending,
            "validated_run_count": len(runs),
            "trajectory_points": len(trajectory_rows),
            "seg_path_records": len(path_rows),
            "ccr_ranked_causes": len(cause_rows),
            "ccr_path_edges": len(edge_rows),
            "all_runs_physical_pnr_complete": (
                len(runs) == len(EXPECTED) and not missing and not pending
            ),
        })
        evidence_path.write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    readme_path = output_root / "README.md"
    partial_path = output_root / "incomplete_physical_points.csv"
    partial_count = 0
    if partial_path.is_file():
        with partial_path.open("r", encoding="utf-8", newline="") as stream:
            partial_count = sum(1 for _ in csv.DictReader(stream))
    readme_path.write_text(
        "\n".join([
            "# GLI-FLOW paper evidence export",
            "",
            f"Run tag: {run_tag}",
            f"Validated completed matrix cases: {len(runs)} of {len(EXPECTED)}",
            f"Physical trajectory points: {len(trajectory_rows)}",
            f"SEG reported paths: {len(path_rows)}",
            f"CCR ranked candidates after offline replay: {len(cause_rows)}",
            f"CCR path edges after offline replay: {len(edge_rows)}",
            f"Hash checked points in incomplete cases: {partial_count}",
            "",
            "CCR data were reconstructed from immutable OpenSTA report snapshots with the recorded replay source hashes.",
            "Only completed physical runs with validated timing and GDS evidence are included.",
            "Per point reports from incomplete cases are isolated in `incomplete_physical_points.csv` and are not included in complete case statistics.",
            "Single corner timing closure is not foundry signoff.",
            "",
            "Incomplete manifest entries (the state is the last recorded manifest value and does not confirm a live process):",
            *(f"- {item}" for item in (pending + [
                f"{design} at {frequency} MHz" for design, frequency in missing
            ])),
            "",
        ]),
        encoding="utf-8",
    )
    return {
        "run_tag": run_tag,
        "validated_runs": len(runs),
        "missing_cases": [list(item) for item in missing],
        "pending_runs": pending,
        "timing_report_count": sum(len(run["report_records"]) for run in runs),
        "replayed_iterations": sum(len(run["iterations"]) for run in runs),
        "seg_path_records": len(path_rows),
        "ranked_causes": len(cause_rows),
        "path_edges": len(edge_rows),
        "ccr_replay_json": str(json_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--run-tag", required=True)
    parser.add_argument("--allow-partial", action="store_true")
    args = parser.parse_args()
    result = export(
        args.experiment_root.resolve(),
        args.output_root.resolve(),
        args.run_tag,
        args.allow_partial,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

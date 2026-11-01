#!/usr/bin/env python3
"""Export measured physical matrix data as CSV tables and vector SVG figures."""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def _write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _fmt(value: Any, digits: int = 3) -> str:
    number = _number(value)
    return "n/a" if number is None else f"{number:.{digits}f}"


def _svg_text(x: float, y: float, text: str, *, size: int = 18, color: str = "#243447", weight: str = "400", anchor: str = "start") -> str:
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="Arial, sans-serif" '
        f'font-size="{size}px" font-weight="{weight}" text-anchor="{anchor}" '
        f'fill="{color}">{html.escape(text)}</text>'
    )


def _svg_header(width: int, height: int, title: str, subtitle: str) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        _svg_text(48, 54, title, size=28, weight="700"),
        _svg_text(48, 84, subtitle, size=15, color="#5d6c7b"),
    ]


def _plot_trajectory(records: dict[str, dict[str, Any]], figure_dir: Path) -> None:
    width, height = 1500, 760
    output = _svg_header(
        width, height,
        "Measured timing trajectory",
        "OpenROAD full-design WNS by optimization iteration; each panel uses the physical SDC target shown in the legend.",
    )
    colors = {50: "#276FBF", 100: "#D55E00"}
    panels = [("uart", 70, 390), ("ibex", 805, 390)]
    for design, left, panel_width in panels:
        output.append(_svg_text(left, 132, design.upper(), size=20, weight="700"))
        plot_left, plot_top = left + 65, 165
        plot_width, plot_height = panel_width - 105, 490
        points_by_freq: dict[int, list[tuple[int, float]]] = {}
        values = []
        for (run_design, frequency), summary in records.items():
            if run_design != design:
                continue
            trajectory = summary.get("real_trajectory") or []
            points = [
                (int(item["iteration"]), float(item["wns_ns"]))
                for item in trajectory
                if isinstance(item, dict)
                and isinstance(item.get("iteration"), int)
                and _number(item.get("wns_ns")) is not None
            ]
            points_by_freq[frequency] = points
            values.extend(value for _, value in points)
        if not values:
            output.append(_svg_text(plot_left + 20, plot_top + 100, "No completed physical trajectory", size=17, color="#8b3a3a"))
            continue
        low, high = min(values), max(values)
        span = max(0.2, high - low)
        low -= max(0.1, span * 0.12)
        high += max(0.1, span * 0.12)
        if low < 0 < high:
            zero_y = plot_top + (high / (high - low)) * plot_height
            output.append(f'<line x1="{plot_left}" y1="{zero_y:.1f}" x2="{plot_left + plot_width}" y2="{zero_y:.1f}" stroke="#b84a4a" stroke-width="2" stroke-dasharray="7 6"/>')
            output.append(_svg_text(plot_left + plot_width - 2, zero_y - 8, "0 ns", size=12, color="#a34141", anchor="end"))
        for tick in range(5):
            value = low + (high - low) * tick / 4
            y = plot_top + (high - value) / (high - low) * plot_height
            output.append(f'<line x1="{plot_left}" y1="{y:.1f}" x2="{plot_left + plot_width}" y2="{y:.1f}" stroke="#e4e9ee" stroke-width="1"/>')
            output.append(_svg_text(plot_left - 10, y + 5, f"{value:.2f}", size=12, color="#657586", anchor="end"))
        output.append(f'<line x1="{plot_left}" y1="{plot_top}" x2="{plot_left}" y2="{plot_top + plot_height}" stroke="#718096" stroke-width="1.2"/>')
        output.append(f'<line x1="{plot_left}" y1="{plot_top + plot_height}" x2="{plot_left + plot_width}" y2="{plot_top + plot_height}" stroke="#718096" stroke-width="1.2"/>')
        max_iteration = max((iteration for points in points_by_freq.values() for iteration, _ in points), default=5)
        for iteration in range(max_iteration + 1):
            x = plot_left + iteration / max(1, max_iteration) * plot_width
            output.append(_svg_text(x, plot_top + plot_height + 25, str(iteration), size=12, color="#657586", anchor="middle"))
        for frequency, points in sorted(points_by_freq.items()):
            if not points:
                continue
            xy = [
                (
                    plot_left + iteration / max(1, max_iteration) * plot_width,
                    plot_top + (high - value) / (high - low) * plot_height,
                )
                for iteration, value in points
            ]
            color = colors.get(frequency, "#48566a")
            path_data = " ".join(("M" if index == 0 else "L") + f" {x:.1f} {y:.1f}" for index, (x, y) in enumerate(xy))
            output.append(f'<path d="{path_data}" fill="none" stroke="{color}" stroke-width="3"/>')
            for x, y in xy:
                output.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{color}" stroke="#ffffff" stroke-width="1.5"/>')
            last_x = plot_left + 4
            last_y = plot_top + 18 + (0 if frequency == 50 else 24)
            output.append(f'<line x1="{last_x}" y1="{last_y - 5}" x2="{last_x + 32}" y2="{last_y - 5}" stroke="{color}" stroke-width="3"/>')
            output.append(_svg_text(last_x + 40, last_y, f"{frequency} MHz", size=13, color="#425466"))
        output.append(_svg_text(plot_left + plot_width / 2, plot_top + plot_height + 55, "Optimization iteration (0 = baseline)", size=13, color="#425466", anchor="middle"))
        output.append(_svg_text(plot_left - 48, plot_top + plot_height / 2, "WNS (ns)", size=13, color="#425466", anchor="middle"))
    output.append(_svg_text(48, 735, "Measured OpenROAD summary metrics. A positive WNS indicates the setup target was met for the analyzed corner; it does not establish multi-corner signoff.", size=12, color="#657586"))
    output.append("</svg>")
    figure_dir.mkdir(parents=True, exist_ok=True)
    (figure_dir / "timing_trajectory.svg").write_text("\n".join(output) + "\n", encoding="utf-8")


def _seg_figure(run_name: str, graph: dict[str, Any] | None, path: Path) -> None:
    if not isinstance(graph, dict):
        graph = {}
    cells = [item for item in (graph.get("cells") or []) if isinstance(item, dict)]
    width = max(1100, 260 * (len(cells) + 2))
    height = 270
    title = f"SEG reported critical path: {run_name}"
    subtitle = (
        f"{graph.get('source', 'No detailed path')} → {graph.get('endpoint', 'available')}  |  "
        f"slack {_fmt(graph.get('slack_ns'))} ns  |  data delay {_fmt(graph.get('data_delay_ns'))} ns  |  "
        f"{graph.get('scope', 'No detailed setup path was recorded.')}."
    )
    output = _svg_header(width, height, title, subtitle)
    if not cells:
        output.append(_svg_text(48, 155, "No detailed cell path was recorded for this run.", size=18, color="#7c4a03"))
    else:
        nodes = [{"id": graph.get("source", "startpoint"), "cell_type": "Startpoint", "order": -1}, *cells, {"id": graph.get("endpoint", "endpoint"), "cell_type": "Endpoint", "order": len(cells)}]
        y, box_h, box_w = 110, 94, 220
        for index, node in enumerate(nodes):
            x = 32 + index * 260
            is_terminal = index in {0, len(nodes) - 1}
            color = "#1d5d86" if is_terminal else "#2f7f70"
            if index:
                output.append(f'<line x1="{x - 40}" y1="{y + box_h / 2}" x2="{x - 8}" y2="{y + box_h / 2}" stroke="#8091a3" stroke-width="2" marker-end="url(#arrow)"/>')
            output.append(f'<rect x="{x}" y="{y}" width="{box_w}" height="{box_h}" rx="8" fill="{"#e8f1f6" if is_terminal else "#edf6f3"}" stroke="{color}" stroke-width="2"/>')
            output.append(_svg_text(x + 12, y + 25, str(node.get("cell_type", "cell")), size=13, color=color, weight="700"))
            output.append(_svg_text(x + 12, y + 50, str(node.get("id", "unknown"))[:30], size=12))
            delay = _number(node.get("incremental_delay_ns"))
            if not is_terminal:
                output.append(_svg_text(x + 12, y + 75, f"cell arc {delay:.3f} ns" if delay is not None else "cell arc not parsed", size=12, color="#657586"))
            output.append(_svg_text(x + box_w / 2, y + box_h + 23, "START" if index == 0 else "END" if index == len(nodes) - 1 else f"order {node.get('order', index - 1)}", size=11, color="#657586", anchor="middle"))
    output.insert(3, '<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto"><path d="M0,0 L0,6 L7,3 z" fill="#8091a3"/></marker></defs>')
    output.append("</svg>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


def _ccr_figure(run_name: str, iteration: int, ccr: dict[str, Any], path: Path) -> None:
    causes = [item for item in (ccr.get("cause_rankings") or []) if isinstance(item, dict)]
    width, row_h = 1100, 66
    height = 170 + max(1, min(15, len(causes))) * row_h
    output = _svg_header(
        width, height,
        f"CCR candidate ranking: {run_name}, iteration {iteration}",
        f"Status: {ccr.get('analysis_status', 'not recorded')}  |  Deterministic score is a heuristic ranking, not probability or proof of causation.",
    )
    if not causes:
        status = str(ccr.get("analysis_status") or "no comparison")
        output.append(_svg_text(48, 155, f"No cause ranking was produced ({status}).", size=18, color="#7c4a03"))
        output.append(_svg_text(48, 185, f"Degraded paths: {ccr.get('degraded_paths', 'n/a')}  |  Candidate changes: {ccr.get('candidate_cause_count', 'n/a')}", size=14, color="#657586"))
    else:
        shown = causes[:15]
        max_score = max((_number(item.get("score")) or 0.0 for item in shown), default=0.0)
        left, bar_w = 48, 560
        for index, item in enumerate(shown):
            y = 126 + index * row_h
            label = str(item.get("cause") or item.get("node_key") or "Unspecified change")
            if len(label) > 78:
                label = label[:75] + "…"
            score = _number(item.get("score"))
            output.append(_svg_text(left, y + 16, f"#{item.get('rank', index + 1)}  {label}", size=14, weight="700"))
            output.append(f'<rect x="{left}" y="{y + 25}" width="{bar_w}" height="12" rx="6" fill="#e5ebf0"/>')
            ratio = max(0.0, min(1.0, score / max_score)) if score is not None and max_score > 0 else 0.0
            output.append(f'<rect x="{left}" y="{y + 25}" width="{bar_w * ratio:.1f}" height="12" rx="6" fill="#3478a5"/>')
            output.append(_svg_text(left + bar_w + 18, y + 36, _fmt(score), size=13, color="#425466"))
            output.append(_svg_text(left, y + 57, f"supporting paths: {item.get('supporting_path_count', 0)}  |  components: {json.dumps(item.get('component_scores') or {}, sort_keys=True)}", size=11, color="#657586"))
    output.append("</svg>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


def export(experiment_root: Path) -> dict[str, int]:
    paper_root = experiment_root / "outputs" / "paper_runs"
    records: dict[tuple[str, int], dict[str, Any]] = {}
    run_rows = []
    trajectory_rows = []
    ccr_status_rows = []
    edge_rows = []
    cause_rows = []
    seg_rows = []

    for run_root in sorted(path for path in paper_root.iterdir() if path.is_dir()):
        manifest_path = run_root / "run_manifest.json"
        summary_path = run_root / "gli_flow_summary.json"
        if not manifest_path.is_file() or not summary_path.is_file():
            continue
        manifest = _read_json(manifest_path)
        summary = _read_json(summary_path)
        design = str(manifest["design"])
        frequency = int(manifest["frequency_mhz"])
        records[(design, frequency)] = summary
        run_rows.append({
            "run": run_root.name,
            "design": design,
            "frequency_mhz": frequency,
            "clock_period_ns": manifest.get("clock_period_ns"),
            "physical_pnr_completed": summary.get("physical_pnr_completed"),
            "timing_closed_physical": summary.get("timing_closed_physical"),
            "signoff_status": summary.get("signoff_status"),
            "iterations_recorded": len(summary.get("real_trajectory") or []),
            "best_wns_ns": summary.get("best_real_wns_ns"),
            "gds_path": (summary.get("gds_output") or {}).get("path"),
            "gds_sha256": (summary.get("gds_output") or {}).get("sha256"),
        })

        trajectory = summary.get("real_trajectory") or []
        for item in trajectory:
            if not isinstance(item, dict):
                continue
            feedback = item.get("seg_ccr") if isinstance(item.get("seg_ccr"), dict) else {}
            path_graphs = feedback.get("seg_path_graphs") or []
            if not path_graphs and isinstance(feedback.get("seg_path_graph"), dict):
                path_graphs = [feedback["seg_path_graph"]]
            for graph in path_graphs:
                if not isinstance(graph, dict):
                    continue
                seg_rows.append({
                    "run": run_root.name,
                    "design": design,
                    "frequency_mhz": frequency,
                    "iteration": item.get("iteration"),
                    "path_key": graph.get("path_key"),
                    "source": graph.get("source"),
                    "endpoint": graph.get("endpoint"),
                    "slack_ns": graph.get("slack_ns"),
                    "arrival_ns": graph.get("arrival_ns"),
                    "effective_arrival_ns": graph.get("effective_arrival_ns"),
                    "required_ns": graph.get("required_ns"),
                    "data_delay_ns": graph.get("data_delay_ns"),
                    "logic_delay_ns": graph.get("logic_delay_ns"),
                    "route_delay_ns": graph.get("route_delay_ns"),
                    "reported_cell_arc_count": graph.get("reported_cell_arc_count"),
                    "path_group": graph.get("path_group"),
                    "reported_cell_count": graph.get("cell_count"),
                    "reported_cells_json": json.dumps(graph.get("cells") or [], sort_keys=True),
                    "scope": graph.get("scope"),
                })

            ccr = feedback.get("ccr") if isinstance(feedback.get("ccr"), dict) else {}
            ccr_status_rows.append({
                "run": run_root.name,
                "design": design,
                "frequency_mhz": frequency,
                "iteration": item.get("iteration"),
                "analysis_status": ccr.get("analysis_status", "no_comparison"),
                "degraded_paths": ccr.get("degraded_paths", ""),
                "candidate_cause_count": ccr.get("candidate_cause_count", ""),
                "ranked_cause_count": ccr.get("ranked_cause_count", ""),
                "scored_path_edge_count": ccr.get("scored_path_edge_count", ""),
                "scoring_method": ccr.get("scoring_method", ""),
                "scoring_weights_json": json.dumps(ccr.get("scoring_weights") or {}, sort_keys=True),
            })
            for cause in ccr.get("cause_rankings") or []:
                if isinstance(cause, dict):
                    cause_rows.append({
                        "run": run_root.name,
                        "design": design,
                        "frequency_mhz": frequency,
                        "iteration": item.get("iteration"),
                        "rank": cause.get("rank"),
                        "event_type": cause.get("event_type"),
                        "node_key": cause.get("node_key"),
                        "fingerprint": cause.get("fingerprint"),
                        "cause": cause.get("cause"),
                        "score": cause.get("score"),
                        "score_aggregation": cause.get("score_aggregation"),
                        "supporting_path_count": cause.get("supporting_path_count"),
                        "affected_paths_json": json.dumps(cause.get("affected_paths") or []),
                        "component_scores_json": json.dumps(cause.get("component_scores") or {}, sort_keys=True),
                        "evidence_json": json.dumps(cause.get("evidence") or [], ensure_ascii=False),
                    })
            for edge in ccr.get("causal_edges") or []:
                if isinstance(edge, dict):
                    edge_rows.append({
                        "run": run_root.name,
                        "design": design,
                        "frequency_mhz": frequency,
                        "iteration": item.get("iteration"),
                        "pair_rank": edge.get("rank"),
                        "event_type": edge.get("event_type"),
                        "node_key": edge.get("node_key"),
                        "path_key": edge.get("path_key"),
                        "fingerprint": edge.get("fingerprint"),
                        "cause": edge.get("cause"),
                        "score": edge.get("score"),
                        "component_scores_json": json.dumps(edge.get("component_scores") or {}, sort_keys=True),
                        "evidence_json": json.dumps(edge.get("evidence") or [], ensure_ascii=False),
                    })

        if trajectory:
            latest = max(
                (item for item in trajectory if isinstance(item, dict)),
                key=lambda item: int(item.get("iteration", -1)),
            )
            feedback = latest.get("seg_ccr") if isinstance(latest.get("seg_ccr"), dict) else {}
            _seg_figure(run_root.name, feedback.get("seg_path_graph"), paper_root / "figures" / f"seg_{run_root.name}.svg")
            _ccr_figure(
                run_root.name,
                int(latest.get("iteration", -1)),
                feedback.get("ccr") if isinstance(feedback.get("ccr"), dict) else {},
                paper_root / "figures" / f"ccr_{run_root.name}_iter_{latest.get('iteration', 'unknown')}.svg",
            )

            for item in trajectory:
                if not isinstance(item, dict):
                    continue
                feedback = item.get("seg_ccr") if isinstance(item.get("seg_ccr"), dict) else {}
                ccr = feedback.get("ccr") if isinstance(feedback.get("ccr"), dict) else {}
                _ccr_figure(
                    run_root.name,
                    int(item.get("iteration", -1)),
                    ccr,
                    paper_root / "figures" / f"ccr_{run_root.name}_iter_{item.get('iteration', 'unknown')}.svg",
                )

        for item in trajectory:
            if not isinstance(item, dict):
                continue
            feedback = item.get("seg_ccr") if isinstance(item.get("seg_ccr"), dict) else {}
            ccr = feedback.get("ccr") if isinstance(feedback.get("ccr"), dict) else {}
            trajectory_rows.append({
                "run": run_root.name,
                "design": design,
                "frequency_mhz": frequency,
                "clock_period_ns": manifest.get("clock_period_ns"),
                "iteration": item.get("iteration"),
                "wns_ns": item.get("wns_ns"),
                "tns_ns": item.get("tns_ns"),
                "timing_met": item.get("timing_met"),
                "setup_violation_count": item.get("setup_violation_count"),
                "hold_violation_count": item.get("hold_violation_count"),
                "runtime_s": item.get("runtime_s"),
                "config_json": json.dumps(item.get("config") or {}, sort_keys=True),
                "reported_setup_path_count": feedback.get("reported_setup_path_count", ""),
                "ccr_status": ccr.get("analysis_status", "no_comparison"),
            })

    if not run_rows:
        raise FileNotFoundError(f"No completed run summaries found under {paper_root}")
    table_dir = paper_root / "tables"
    _write_csv(table_dir / "physical_runs.csv", [
        "run", "design", "frequency_mhz", "clock_period_ns", "physical_pnr_completed",
        "timing_closed_physical", "signoff_status", "iterations_recorded", "best_wns_ns",
        "gds_path", "gds_sha256",
    ], run_rows)
    _write_csv(table_dir / "timing_trajectory.csv", [
        "run", "design", "frequency_mhz", "clock_period_ns", "iteration", "wns_ns", "tns_ns",
        "timing_met", "setup_violation_count", "hold_violation_count", "runtime_s", "config_json",
        "reported_setup_path_count", "ccr_status",
    ], trajectory_rows)
    _write_csv(table_dir / "seg_reported_paths.csv", [
        "run", "design", "frequency_mhz", "iteration", "path_key", "source", "endpoint", "slack_ns",
        "arrival_ns", "effective_arrival_ns", "required_ns", "data_delay_ns", "logic_delay_ns", "route_delay_ns", "reported_cell_arc_count",
        "path_group", "reported_cell_count", "reported_cells_json", "scope",
    ], seg_rows)
    _write_csv(table_dir / "ccr_iteration_status.csv", [
        "run", "design", "frequency_mhz", "iteration", "analysis_status", "degraded_paths",
        "candidate_cause_count", "ranked_cause_count", "scored_path_edge_count", "scoring_method",
        "scoring_weights_json",
    ], ccr_status_rows)
    _write_csv(table_dir / "ccr_cause_rankings.csv", [
        "run", "design", "frequency_mhz", "iteration", "rank", "event_type", "node_key",
        "fingerprint", "cause", "score", "score_aggregation", "supporting_path_count",
        "affected_paths_json", "component_scores_json", "evidence_json",
    ], cause_rows)
    _write_csv(table_dir / "ccr_path_edges.csv", [
        "run", "design", "frequency_mhz", "iteration", "pair_rank", "event_type", "node_key",
        "path_key", "fingerprint", "cause", "score", "component_scores_json", "evidence_json",
    ], edge_rows)
    _plot_trajectory(records, paper_root / "figures")

    report = [
        "# GLI-Flow physical experiment matrix",
        "",
        "This report contains measured outputs only. Timing values come from the OpenROAD physical trajectory; SEG paths are the detailed paths printed by OpenSTA. CCR scores are deterministic heuristic rankings, not calibrated probabilities or proof of causation.",
        "",
        "| Run | Target | Physical PnR | Timing target met | Signoff | Iterations | Best WNS (ns) | GDS SHA-256 |",
        "|---|---:|---|---|---|---:|---:|---|",
    ]
    for row in sorted(run_rows, key=lambda item: (item["design"], item["frequency_mhz"])):
        report.append(
            f"| {row['run']} | {row['frequency_mhz']} MHz | {row['physical_pnr_completed']} | "
            f"{row['timing_closed_physical']} | {row['signoff_status']} | {row['iterations_recorded']} | "
            f"{_fmt(row['best_wns_ns'])} | `{row['gds_sha256'] or 'not available'}` |"
        )
    report.extend([
        "",
        "Figures are vector SVG files under `figures/`. Tables preserve per-iteration metrics, reported SEG paths, CCR candidate rankings, per-path edges, and score-component evidence under `tables/`.",
        "",
        "A run may show `timing_closed_physical=true` for the configured single corner. The current matrix does not establish multi-corner signoff unless its summary explicitly records complete corner evidence.",
    ])
    (paper_root / "paper_report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return {
        "runs": len(run_rows),
        "trajectory_rows": len(trajectory_rows),
        "seg_path_rows": len(seg_rows),
        "ccr_cause_rows": len(cause_rows),
        "ccr_path_edge_rows": len(edge_rows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment-root", type=Path, required=True)
    args = parser.parse_args()
    counts = export(args.experiment_root.expanduser().resolve())
    print(json.dumps(counts, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

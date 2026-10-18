#!/usr/bin/env python3
"""Generate CSV, PNG graphs, and a report from genuine GLI/OpenROAD evidence."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent
OUTPUTS = ROOT / "outputs"
DESIGNS = ("uart", "picorv32", "ibex")
COLORS = {"uart": "#2878b5", "picorv32": "#e07a1f", "ibex": "#3a9d5d"}


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _critical_delay(record: dict[str, Any]) -> float | None:
    path = record.get("seg_ccr", {}).get("seg_path_graph") or {}
    for key in ("data_delay_ns", "arrival_ns"):
        value = _finite(path.get(key))
        if value is not None and value >= 0:
            return value
    return None


def _top_ccr(record: dict[str, Any]) -> tuple[str, float | None, int]:
    edges = record.get("seg_ccr", {}).get("ccr", {}).get("causal_edges") or []
    if not edges:
        return "", None, 0
    edge = max(edges, key=lambda item: float(item.get("score", float("-inf"))))
    return str(edge.get("cause", "")), _finite(edge.get("score")), len(edges)


def load_evidence() -> dict[str, dict[str, Any]]:
    evidence = {}
    problems = []
    for design in DESIGNS:
        path = OUTPUTS / design / "gli_flow_summary.json"
        if not path.is_file():
            problems.append(f"{design}: missing {path}")
            continue
        summary = json.loads(path.read_text(encoding="utf-8"))
        trajectory = summary.get("real_trajectory") or []
        if not summary.get("physical_pnr_completed") or not trajectory:
            problems.append(f"{design}: no completed physical trajectory")
        if not summary.get("ai_enabled"):
            problems.append(f"{design}: LLM assistance was not enabled")
        if summary.get("max_iterations_requested") != 5:
            problems.append(f"{design}: max-iteration setting was not 5")
        if summary.get("physical_constraint_source") != "input_sdc":
            problems.append(f"{design}: the retained SDC was not authoritative")
        for record in trajectory:
            iteration = record.get("iteration")
            if not record.get("timing_evidence_complete"):
                problems.append(f"{design} iteration {iteration}: incomplete timing evidence")
            if _finite(record.get("design_area_um2")) is None:
                problems.append(f"{design} iteration {iteration}: missing physical area")
            if _critical_delay(record) is None:
                problems.append(f"{design} iteration {iteration}: missing detailed critical-path delay")
        evidence[design] = summary
    if problems:
        raise RuntimeError("Refusing to create graphs from incomplete evidence:\n- " + "\n- ".join(problems))
    return evidence


def build_rows(evidence: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for design, summary in evidence.items():
        trajectory = summary["real_trajectory"]
        baseline_wns = float(trajectory[0]["wns_ns"])
        previous_wns = baseline_wns
        for record in trajectory:
            cause, score, edge_count = _top_ccr(record)
            path = record.get("seg_ccr", {}).get("seg_path_graph") or {}
            wns = float(record["wns_ns"])
            rows.append({
                "design": design,
                "iteration": int(record["iteration"]),
                "clock_period_ns": float(record["clock_period_ns"]),
                "wns_ns": wns,
                "tns_ns": float(record["tns_ns"]),
                "critical_path_delay_ns": _critical_delay(record),
                "critical_path_slack_ns": _finite(path.get("slack_ns")),
                "design_area_um2": float(record["design_area_um2"]),
                "utilization_percent": _finite(record.get("utilization_percent")),
                "timing_violations": int(record["num_violations"]),
                "setup_violations": int(record["setup_violation_count"]),
                "hold_violations": int(record["hold_violation_count"]),
                "timing_met": bool(record["timing_met"]),
                "runtime_s": float(record["runtime_s"]),
                "wns_improvement_from_baseline_ns": wns - baseline_wns,
                "wns_improvement_from_previous_ns": wns - previous_wns,
                "seg_checksum": record.get("seg_ccr", {}).get("seg_checksum", ""),
                "seg_reported_setup_paths": int(
                    record.get("seg_ccr", {}).get("reported_setup_path_count", 0)
                ),
                "ccr_causal_edge_count": edge_count,
                "ccr_top_score": score,
                "ccr_top_cause": cause,
                "timing_report": record.get("timing_report", {}).get("snapshot_path", ""),
            })
            previous_wns = wns
    return rows


def write_csv(rows: list[dict[str, Any]]) -> Path:
    path = OUTPUTS / "summary.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


def plot_timing(rows: list[dict[str, Any]]) -> Path:
    figure, axes = plt.subplots(2, 1, figsize=(10, 8), sharex=True)
    for design in DESIGNS:
        selected = [row for row in rows if row["design"] == design]
        x = [row["iteration"] for row in selected]
        axes[0].plot(x, [row["wns_ns"] for row in selected], "o-", label=design, color=COLORS[design])
        axes[1].plot(x, [row["tns_ns"] for row in selected], "o-", label=design, color=COLORS[design])
    axes[0].axhline(0, color="black", linewidth=0.8)
    axes[1].axhline(0, color="black", linewidth=0.8)
    axes[0].set_ylabel("WNS (ns)")
    axes[1].set_ylabel("TNS (ns)")
    axes[1].set_xlabel("Physical iteration (0 = baseline)")
    axes[0].set_title("Real routed timing trajectory")
    for axis in axes:
        axis.grid(True, alpha=0.25)
        axis.legend()
    figure.tight_layout()
    path = OUTPUTS / "timing_trajectory.png"
    figure.savefig(path, dpi=180)
    plt.close(figure)
    return path


def plot_area_and_delay(rows: list[dict[str, Any]]) -> Path:
    figure, axes = plt.subplots(2, 1, figsize=(10, 8), sharex=True)
    for design in DESIGNS:
        selected = [row for row in rows if row["design"] == design]
        x = [row["iteration"] for row in selected]
        axes[0].plot(x, [row["critical_path_delay_ns"] for row in selected], "o-", label=design, color=COLORS[design])
        axes[1].plot(x, [row["design_area_um2"] for row in selected], "o-", label=design, color=COLORS[design])
    axes[0].set_ylabel("Detailed path delay (ns)")
    axes[1].set_ylabel("Placed cell area (µm²)")
    axes[1].set_xlabel("Physical iteration (0 = baseline)")
    axes[0].set_title("Critical path and physical area")
    for axis in axes:
        axis.grid(True, alpha=0.25)
        axis.legend()
    figure.tight_layout()
    path = OUTPUTS / "area_critical_path.png"
    figure.savefig(path, dpi=180)
    plt.close(figure)
    return path


def plot_seg(evidence: dict[str, dict[str, Any]]) -> Path:
    figure, axes = plt.subplots(len(DESIGNS), 1, figsize=(13, 8))
    for axis, design in zip(axes, DESIGNS):
        record = evidence[design]["real_trajectory"][-1]
        graph = record.get("seg_ccr", {}).get("seg_path_graph") or {}
        cells = graph.get("cells") or []
        shown = cells[:14]
        if shown:
            x = list(range(len(shown)))
            delays = [_finite(cell.get("incremental_delay_ns")) or 0.0 for cell in shown]
            axis.plot(x, delays, "o-", color=COLORS[design])
            axis.set_xticks(x, [str(cell.get("id", "")).split("/")[-1][-24:] for cell in shown], rotation=35, ha="right", fontsize=7)
            axis.set_ylabel("Incr. delay (ns)")
        else:
            axis.text(0.5, 0.5, "No cell traversal details printed by STA", ha="center", va="center", transform=axis.transAxes)
        axis.set_title(
            f"{design}: final SEG worst path, {graph.get('source', '?')} → {graph.get('endpoint', '?')} "
            f"(slack {float(graph.get('slack_ns', 0.0)):+.3f} ns)"
        )
        axis.grid(True, alpha=0.2)
    figure.suptitle("SEG critical-path graphs from routed OpenSTA reports", fontsize=14)
    figure.tight_layout()
    path = OUTPUTS / "seg_critical_paths.png"
    figure.savefig(path, dpi=180)
    plt.close(figure)
    return path


def plot_ccr(rows: list[dict[str, Any]]) -> Path:
    figure, axis = plt.subplots(figsize=(10, 5.5))
    any_scores = False
    for design in DESIGNS:
        selected = [row for row in rows if row["design"] == design and row["ccr_top_score"] is not None]
        if not selected:
            continue
        any_scores = True
        axis.plot(
            [row["iteration"] for row in selected],
            [row["ccr_top_score"] for row in selected],
            "o-",
            label=design,
            color=COLORS[design],
        )
        for row in selected:
            label = str(row["ccr_top_cause"])[:38]
            axis.annotate(label, (row["iteration"], row["ccr_top_score"]), fontsize=7, xytext=(4, 5), textcoords="offset points")
    if not any_scores:
        axis.text(0.5, 0.5, "CCR produced no causal edges; no degradation was attributed", ha="center", va="center", transform=axis.transAxes)
    axis.set_xlabel("Physical iteration")
    axis.set_ylabel("Top CCR causal score")
    axis.set_title("CCR-ranked causes from consecutive physical SEG differences")
    axis.grid(True, alpha=0.25)
    if any_scores:
        axis.legend()
    figure.tight_layout()
    path = OUTPUTS / "ccr_causal_scores.png"
    figure.savefig(path, dpi=180)
    plt.close(figure)
    return path


def write_report(evidence: dict[str, dict[str, Any]], rows: list[dict[str, Any]]) -> Path:
    finals = {design: [row for row in rows if row["design"] == design][-1] for design in DESIGNS}
    baselines = {
        design: next(row for row in rows if row["design"] == design)
        for design in DESIGNS
    }
    best = {
        design: max((row for row in rows if row["design"] == design), key=lambda row: row["wns_ns"])
        for design in DESIGNS
    }
    best_final_wns = max(DESIGNS, key=lambda design: finals[design]["wns_ns"])
    lowest_area = min(DESIGNS, key=lambda design: finals[design]["design_area_um2"])
    largest_gain = max(
        DESIGNS,
        key=lambda design: finals[design]["wns_ns"] - baselines[design]["wns_ns"],
    )
    ccr_edges = sum(row["ccr_causal_edge_count"] for row in rows)

    table_lines = [
        "| Design | Baseline WNS (ns) | Final WNS (ns) | Best WNS (ns) | Final TNS (ns) | Final violations | Final path delay (ns) | Final area (µm²) | Closed |",
        "|---|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for design in DESIGNS:
        final = finals[design]
        table_lines.append(
            f"| {design} | {baselines[design]['wns_ns']:.3f} | {final['wns_ns']:.3f} | "
            f"{best[design]['wns_ns']:.3f} | {final['tns_ns']:.3f} | {final['timing_violations']} | "
            f"{final['critical_path_delay_ns']:.3f} | {final['design_area_um2']:.2f} | "
            f"{'yes' if final['timing_met'] else 'no'} |"
        )

    text = f"""# GLI-Flow three-design timing-closure experiment

## Method

UART, PicoRV32, and Ibex were synthesized, placed, clock-tree synthesized,
routed, and analyzed by OpenROAD through GLI-Flow on the `sky130hd` platform.
The retained project SDC for every design uses a fixed 10.000 ns clock, 1.000
ns/0.200 ns maximum/minimum I/O delays, 0.200 ns setup uncertainty, 0.100 ns
hold uncertainty, 0.100 ns input transition, and 0.050 pF output load. Gemini
assistance was enabled and the maximum closure-iteration setting was 5.

All numbers below come from summaries whose physical timing evidence is marked
complete. The placed-cell area is parsed from OpenROAD's physical report; it is
not GLI's pre-layout area estimate. The detailed critical-path delay is from the
worst setup path printed in the routed OpenSTA report.

## Results

{chr(10).join(table_lines)}

The best final WNS was produced by **{best_final_wns}**
({finals[best_final_wns]['wns_ns']:+.3f} ns). The smallest final placed-cell
area was **{lowest_area}** ({finals[lowest_area]['design_area_um2']:.2f} µm²).
The largest baseline-to-final WNS change was **{largest_gain}**
({finals[largest_gain]['wns_ns'] - baselines[largest_gain]['wns_ns']:+.3f} ns).
These comparisons use a common constraint budget but do not imply equal
functionality or microarchitectural complexity.

## SEG and CCR interpretation

GLI-Flow's implemented graph is the **SEG** (semantic evidence graph); the code
does not define a separate SWG metric. For every successful physical run, the
SEG records the full-design WNS/TNS context plus the detailed setup paths that
OpenSTA printed. Consecutive SEGs are diffed, so endpoint/path changes and
physical-parameter changes remain tied to their actual run evidence.

CCR then ranks causal edges only when the SEG diff contains a timing
degradation. Across these runs it emitted **{ccr_edges} causal edges**. Their
scores and descriptions are shown in `ccr_causal_scores.png`; an empty graph is
a genuine result meaning no causal degradation was attributed. Validated CCR
proposals are restricted by GLI-Flow to supported physical knobs before they
can affect a later iteration. SEG/CCR therefore provide diagnosis and grounded
feedback; OpenROAD WNS/TNS remain the timing-closure authority.

## Artifacts and limitations

- `summary.csv` contains every measured iteration and timing-evidence path.
- `timing_trajectory.png` compares WNS and TNS.
- `area_critical_path.png` compares detailed path delay and placed-cell area.
- `seg_critical_paths.png` visualizes final detailed SEG path traversals.
- `ccr_causal_scores.png` shows actual CCR scores, when present.
- Each design directory retains its SDC, full GLI transcript, summary, and
  per-iteration OpenROAD logs/reports copied before the next clean run.

Only paths printed by OpenSTA can appear in a detailed SEG. Full-design WNS,
TNS, and violation counts are kept separately and are not extrapolated from
that limited path sample.
"""
    path = OUTPUTS / "technical_report.md"
    path.write_text(text, encoding="utf-8")
    return path


def main() -> int:
    evidence = load_evidence()
    rows = build_rows(evidence)
    artifacts = [
        write_csv(rows),
        plot_timing(rows),
        plot_area_and_delay(rows),
        plot_seg(evidence),
        plot_ccr(rows),
        write_report(evidence, rows),
    ]
    for artifact in artifacts:
        print(artifact)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

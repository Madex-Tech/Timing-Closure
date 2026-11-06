#!/usr/bin/env python3
"""Render figures from validated cases and hash checked incomplete point reports."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch


COLORS = {
    "50": "#276FBF",
    "100": "#D55E00",
    "proximity": "#2D6A9F",
    "magnitude": "#62A87C",
    "breadth": "#E3A43B",
    "precedent": "#8D70B2",
}
# Journal evidence scope: UART and the prepared Ibex subset only.
DESIGNS = ("uart", "ibex")
EXPECTED = {(design, frequency) for design in DESIGNS for frequency in (50, 100)}


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def _set_style() -> None:
    plt.rcParams.update({
        "font.family": "DejaVu Sans",
        "font.size": 10,
        "axes.titlesize": 11,
        "axes.labelsize": 10,
        "legend.fontsize": 9,
        "xtick.labelsize": 9,
        "ytick.labelsize": 9,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "axes.spines.top": False,
        "axes.spines.right": False,
    })


def _timing_trajectories(
    rows: list[dict[str, str]], partial_rows: list[dict[str, str]], output: Path
) -> None:
    cases = [(design, frequency) for frequency in (50, 100)
             for design in DESIGNS]
    fig, axes = plt.subplots(2, 2, figsize=(6.4, 3.8), constrained_layout=True)
    for axis, (design, frequency) in zip(axes.flat, cases):
        series = sorted(
            (row for row in rows if row["design"] == design
             and int(row["frequency_mhz"]) == frequency),
            key=lambda row: int(row["iteration"]),
        )
        partial = sorted(
            (row for row in partial_rows if row["design"] == design
             and int(row["frequency_mhz"]) == frequency),
            key=lambda row: int(row["iteration"]),
        )
        axis.set_xlim(-0.15, 5.15)
        axis.set_xticks(range(6))
        axis.set_title(f"{design.upper()}, {frequency} MHz", loc="left", fontweight="bold")
        axis.set_xlabel("Iteration")
        axis.grid(axis="y", color="#DDE3E8", linewidth=0.7)
        axis.spines["left"].set_color("#9BA8B4")
        axis.spines["bottom"].set_color("#9BA8B4")
        if not series:
            if partial:
                x_partial = np.asarray([int(row["iteration"]) for row in partial])
                y_partial = np.asarray([float(row["wns_ns"]) for row in partial])
                axis.scatter(x_partial, y_partial, s=23, marker="o", facecolors="none",
                             edgecolors=COLORS[str(frequency)], linewidths=1.2, zorder=3)
                pad = max(0.10, (float(np.max(y_partial)) - float(np.min(y_partial))) * 0.2,
                          abs(float(np.mean(y_partial))) * 0.04)
                axis.set_ylim(float(np.min(y_partial)) - pad,
                              float(np.max(y_partial)) + pad)
                axis.text(0.98, 0.03, "Partial case", transform=axis.transAxes,
                          ha="right", va="bottom", fontsize=6.5, color="#697887")
            else:
                axis.text(0.5, 0.5, "Physical run not complete", transform=axis.transAxes,
                          ha="center", va="center", color="#697887")
                axis.set_ylim(-1.0, 1.0)
            continue
        if [int(row["iteration"]) for row in series] != list(range(6)):
            raise ValueError(f"{design}/{frequency}: expected six physical points")
        x = np.asarray([int(row["iteration"]) for row in series])
        y = np.asarray([float(row["wns_ns"]) for row in series])
        axis.plot(x, y, marker="o", markersize=4, linewidth=1.7,
                  color=COLORS[str(frequency)])
        axis.axhline(0.0, color="#9D3D3D", linewidth=0.9, linestyle="--")
        low, high = float(np.min(y)), float(np.max(y))
        pad = max(0.06, (high - low) * 0.2)
        axis.set_ylim(low - pad, high + pad)
    for axis in axes[:, 0]:
        axis.set_ylabel("Full design WNS (ns)")
    fig.savefig(output, bbox_inches="tight")
    plt.close(fig)


def _violation_counts(
    rows: list[dict[str, str]], partial_rows: list[dict[str, str]], output: Path
) -> None:
    cases = [(design, frequency) for frequency in (50, 100)
             for design in DESIGNS]
    fig, axes = plt.subplots(2, 2, figsize=(6.4, 3.2), sharey=True, constrained_layout=True)
    all_counts = [
        int(row[key] or 0)
        for row in rows
        for key in ("setup_violation_count", "hold_violation_count")
    ]
    all_counts.extend(
        int(row[key] or 0)
        for row in partial_rows
        for key in ("setup_violation_count", "hold_violation_count")
    )
    y_max = max(1, max(all_counts, default=0) + 1)
    for axis, (design, frequency) in zip(axes.flat, cases):
        case = sorted(
            (row for row in rows if row["design"] == design and int(row["frequency_mhz"]) == frequency),
            key=lambda row: int(row["iteration"]),
        )
        partial = sorted(
            (row for row in partial_rows if row["design"] == design
             and int(row["frequency_mhz"]) == frequency),
            key=lambda row: int(row["iteration"]),
        )
        if not case:
            axis.set_title(f"{design.upper()}, {frequency} MHz", loc="left", fontweight="bold")
            axis.set_xticks(np.arange(6), [str(i) for i in range(6)])
            if partial:
                x = np.asarray([int(row["iteration"]) for row in partial], dtype=float)
                setup = np.asarray([int(row["setup_violation_count"] or 0) for row in partial])
                hold = np.asarray([int(row["hold_violation_count"] or 0) for row in partial])
                axis.scatter(x - 0.09, setup, marker="s", s=27, facecolors="none",
                             edgecolors="#276FBF", linewidths=1.1, zorder=3)
                axis.scatter(x + 0.09, hold, marker="o", s=27, facecolors="none",
                             edgecolors="#D55E00", linewidths=1.1, zorder=3)
                axis.set_ylim(-0.15, y_max)
                axis.text(0.98, 0.92, "Partial case", transform=axis.transAxes,
                          ha="right", va="top", fontsize=6.5, color="#697887")
            else:
                axis.text(0.5, 0.5, "Physical run not complete", transform=axis.transAxes,
                          ha="center", va="center", color="#697887")
                axis.set_ylim(0, y_max)
            axis.grid(axis="y", color="#DDE3E8", linewidth=0.7)
            axis.spines["left"].set_color("#9BA8B4")
            axis.spines["bottom"].set_color("#9BA8B4")
            continue
        if [int(row["iteration"]) for row in case] != list(range(6)):
            raise ValueError(f"{design}/{frequency}: expected six physical points")
        x = np.arange(6, dtype=float)
        setup = np.asarray([int(row["setup_violation_count"] or 0) for row in case])
        hold = np.asarray([int(row["hold_violation_count"] or 0) for row in case])
        width = 0.34
        axis.bar(x - width / 2, setup, width, color="#276FBF", label="Setup violations")
        axis.bar(x + width / 2, hold, width, color="#D55E00", label="Hold violations")
        axis.set_xticks(x, [str(i) for i in range(6)])
        axis.set_title(f"{design.upper()}, {frequency} MHz", loc="left", fontweight="bold")
        axis.set_xlabel("Iteration")
        axis.grid(axis="y", color="#DDE3E8", linewidth=0.7)
        axis.spines["left"].set_color("#9BA8B4")
        axis.spines["bottom"].set_color("#9BA8B4")
        axis.set_ylim(0, y_max)
        for values, offset in ((setup, -width / 2), (hold, width / 2)):
            for index, value in enumerate(values):
                if value:
                    axis.text(index + offset, value + 0.04, str(value), ha="center", va="bottom", fontsize=7)
    axes[0, 0].set_ylabel("Violation count")
    axes[1, 0].set_ylabel("Violation count")
    # Place a clean shared legend across the top of the entire figure
    handles, labels_leg = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels_leg, loc="lower center", bbox_to_anchor=(0.5, -0.14),
               ncol=2, frameon=False, fontsize=9.0)
    fig.savefig(output, bbox_inches="tight")
    plt.close(fig)


def _short_cell_type(value: str) -> str:
    return value.rsplit("__", 1)[-1].replace("sky130_fd_sc_hd_", "")


def _short_instance(value: str, limit: int = 15) -> str:
    short = value.rsplit("/", 1)[-1]
    if len(short) <= limit:
        return short
    if "." in short:
        prefix, suffix = short.rsplit(".", 1)
        if len(prefix) <= limit:
            if "$" in suffix:
                signal, cell_suffix = suffix.split("$", 1)
                return prefix + "\n" + signal + "\n$" + cell_suffix
            wrapped_suffix = "\n".join(
                suffix[index : index + limit] for index in range(0, len(suffix), limit)
            )
            return f"{prefix}\n{wrapped_suffix}"
    return short[: limit - 1] + "…"


def _seg_path(rows: list[dict[str, str]], output: Path) -> None:
    choices = [
        row for row in rows
        if row["design"] == "uart" and row["frequency_mhz"] == "50" and row["iteration"] == "5"
    ]
    if not choices:
        raise ValueError("No UART 50 MHz iteration 5 path is available for the SEG figure")
    selected = min(choices, key=lambda row: float(row["slack_ns"]))
    cells = json.loads(selected.get("cells_json") or "[]")
    nodes = [
        {"type": "Startpoint", "id": selected["source"], "delay": None},
        *[
            {
                "type": _short_cell_type(str(cell.get("cell_type") or "cell")),
                "id": str(cell.get("id") or "unknown"),
                "delay": cell.get("incremental_delay_ns"),
            }
            for cell in cells
        ],
        {"type": "Endpoint", "id": selected["endpoint"], "delay": None},
    ]
    columns = min(6, len(nodes))
    rows_count = (len(nodes) + columns - 1) // columns
    positions: list[tuple[float, float]] = []
    for index in range(len(nodes)):
        row_index, column = divmod(index, columns)
        if row_index % 2:
            column = columns - 1 - column
        positions.append((float(column), float(rows_count - 1 - row_index)))

    fig_width = 7.2
    fig_height = max(2.0, 1.15 * rows_count + 0.9)
    fig, axis = plt.subplots(figsize=(fig_width, fig_height))
    axis.set_xlim(-0.62, columns - 0.38)
    axis.set_ylim(-0.42, rows_count - 0.45)
    axis.axis("off")
    box_w, box_h = 0.90, 0.72

    for index in range(len(nodes) - 1):
        x0, y0 = positions[index]
        x1, y1 = positions[index + 1]
        dx, dy = x1 - x0, y1 - y0
        start = (x0 + (0.47 if dx > 0 else -0.47 if dx < 0 else 0), y0 + (0.31 if dy > 0 else -0.31 if dy < 0 else 0))
        end = (x1 - (0.47 if dx > 0 else -0.47 if dx < 0 else 0), y1 - (0.31 if dy > 0 else -0.31 if dy < 0 else 0))
        axis.add_patch(FancyArrowPatch(start, end, arrowstyle="-|>", mutation_scale=8, linewidth=0.9, color="#778899", zorder=1))

    for index, (node, (x, y)) in enumerate(zip(nodes, positions)):
        terminal = index in (0, len(nodes) - 1)
        face, edge = ("#EAF1F7", "#27698E") if terminal else ("#EDF5F1", "#397B66")
        axis.add_patch(FancyBboxPatch(
            (x - box_w / 2, y - box_h / 2), box_w, box_h,
            boxstyle="round,pad=0.025,rounding_size=0.04",
            facecolor=face, edgecolor=edge, linewidth=1.0, zorder=2,
        ))
        axis.text(x, y + 0.22, node["type"], ha="center", va="center", fontsize=5.8, fontweight="bold", color=edge, zorder=3)
        axis.text(x, y - 0.045, _short_instance(node["id"]), ha="center", va="center", fontsize=4.8, color="#243447", zorder=3)
        if node["delay"] is not None:
            axis.text(x, y - 0.275, f"{float(node['delay']):.3f} ns", ha="center", va="center", fontsize=5.0, color="#657586", zorder=3)

    axis.set_title(
        f"SEG path sample, UART 50 MHz, iteration 5\n"
        f"Slack {float(selected['slack_ns']):.3f} ns; data delay {float(selected['data_delay_ns']):.3f} ns; "
        f"{len(cells)} reported cell arcs",
        loc="left", fontsize=8.2, fontweight="bold", pad=8,
    )
    fig.savefig(output, bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)


def _ccr_ranking(rows: list[dict[str, str]], output: Path) -> None:
    groups: dict[tuple[str, str, str, str], list[dict[str, str]]] = {}
    for row in rows:
        key = (row["run"], row["design"], row["frequency_mhz"], row["iteration"])
        groups.setdefault(key, []).append(row)
    selected_group = min(
        groups.items(), key=lambda item: (-len(item[1]), item[0])
    ) if groups else None
    selected = sorted(selected_group[1], key=lambda row: int(row["rank"]))[:8] if selected_group else []
    if not selected:
        raise ValueError("No replayed CCR ranking is available for Ibex 50 MHz iteration 1")
    labels = []
    contributions: dict[str, list[float]] = {
        name: [] for name in ("proximity", "magnitude", "breadth", "precedent")
    }
    scores = []
    weights = {"proximity": 0.35, "magnitude": 0.30, "breadth": 0.20, "precedent": 0.15}
    short_names = {
        "constraints/orfs_cts_buf_distance": "CTS buffer distance",
        "constraints/orfs_max_fanout": "Maximum fanout",
        "constraints/orfs_place_density": "Placement density",
    }
    for row in selected:
        label = row.get("cause") or row.get("node_key") or "Unspecified change"
        labels.append(short_names.get(row.get("node_key", ""), label[:28]))
        components = json.loads(row.get("component_scores_json") or "{}")
        for name in contributions:
            contributions[name].append(weights[name] * float(components.get(name, 0.0)))
        scores.append(float(row["score"]))

    fig_height = max(3.0, 0.38 * len(selected) + 1.5)
    fig, axis = plt.subplots(figsize=(7.1, fig_height), constrained_layout=True)
    y = np.arange(len(selected))
    left = np.zeros(len(selected))
    labels_for_legend = {
        "proximity": "0.35 × proximity",
        "magnitude": "0.30 × magnitude",
        "breadth": "0.20 × breadth",
        "precedent": "0.15 × precedent",
    }
    for component, values in contributions.items():
        widths = np.asarray(values)
        axis.barh(y, widths, left=left, height=0.58, color=COLORS[component], label=labels_for_legend[component])
        left += widths
    axis.set_yticks(y, labels, fontsize=9.5)
    axis.invert_yaxis()
    for index, score in enumerate(scores):
        axis.text(score + 0.008, index, f"{score:.3f}", va="center", fontsize=9.0, color="#243447", fontweight="bold")
    axis.set_xlim(0, max(0.5, max(scores) + 0.12))
    axis.set_xlabel("Weighted score contribution", fontsize=10)
    run, design, frequency, iteration = selected_group[0]
    all_tied = len({round(float(row["score"]), 12) for row in selected}) == 1
    tie_note = "All displayed scores tie; stable order is not causal priority." if all_tied else "Scores are heuristic, not ground truth."
    axis.set_title(
        f"CCR candidates, {design.upper()} {frequency} MHz, comparison ending at iteration {iteration}\n"
        f"{tie_note}",
        loc="left", fontsize=10.5, fontweight="bold",
    )
    axis.grid(axis="x", color="#DDE3E8", linewidth=0.7)
    axis.set_axisbelow(True)
    axis.spines["left"].set_visible(False)
    axis.spines["bottom"].set_color("#9BA8B4")
    axis.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.18),
                ncol=4, fontsize=9.0)
    fig.savefig(output, bbox_inches="tight")
    plt.close(fig)


def _ccr_status_counts(rows: list[dict[str, str]], output: Path) -> None:
    status_names = ("ranked", "no_degradation", "no_ranked_causes")
    fig, axes = plt.subplots(3, 2, figsize=(7.2, 5.3), sharey=True, constrained_layout=True)
    for axis, (design, frequency) in zip(axes.flat, sorted(EXPECTED)):
        case = [row for row in rows if row["design"] == design
                and int(row["frequency_mhz"]) == frequency and int(row["iteration"]) > 0]
        counts = {status: sum(row["ccr_status"] == status for row in case)
                  for status in status_names}
        x = np.arange(len(status_names))
        vals = [counts[status] for status in status_names]
        if not case:
            axis.text(0.5, 0.5, "Physical run not complete", transform=axis.transAxes,
                      ha="center", va="center", color="#697887")
        else:
            bars = axis.bar(x, vals, color=("#276FBF", "#62A87C", "#D55E00"), width=0.65)
            for bar, value in zip(bars, vals):
                axis.text(bar.get_x() + bar.get_width()/2, value + 0.04, str(value),
                          ha="center", va="bottom", fontsize=7)
        axis.set_xticks(x, ["Ranked", "No degradation", "No ranked\ncause"])
        axis.set_title(f"{design.upper()}, {frequency} MHz", loc="left", fontweight="bold")
        axis.set_ylim(0, 6)
        axis.grid(axis="y", color="#DDE3E8", linewidth=0.7)
        axis.set_axisbelow(True)
    for axis in axes[:, 0]:
        axis.set_ylabel("Adjacent run comparisons")
    fig.savefig(output, bbox_inches="tight")
    plt.close(fig)


def render(data_dir: Path, output_dir: Path) -> list[Path]:
    _set_style()
    trajectory = read_csv(data_dir / "timing_trajectory.csv")
    partial = read_csv(data_dir / "incomplete_physical_points.csv")
    paths = read_csv(data_dir / "seg_reported_paths.csv")
    rankings = read_csv(data_dir / "ccr_cause_rankings.csv")
    output_dir.mkdir(parents=True, exist_ok=True)
    outputs = [
        output_dir / "timing_trajectories.pdf",
        output_dir / "timing_violation_counts.pdf",
        output_dir / "seg_uart_50mhz_iteration_5.pdf",
        output_dir / "ccr_ranked_candidates.pdf",
        output_dir / "ccr_status_counts.pdf",
    ]
    _timing_trajectories(trajectory, partial, outputs[0])
    _violation_counts(trajectory, partial, outputs[1])
    _seg_path(paths, outputs[2])
    _ccr_ranking(rankings, outputs[3])
    _ccr_status_counts(trajectory, outputs[4])
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "figures")
    args = parser.parse_args()
    outputs = render(args.data_dir.resolve(), args.output_dir.resolve())
    print(json.dumps([str(path) for path in outputs], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

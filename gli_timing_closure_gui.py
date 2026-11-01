"""Windows desktop interface for GLI-Flow."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import unicodedata
from importlib import import_module
from pathlib import Path, PurePosixPath
from tkinter import filedialog, messagebox, ttk
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent
APP_NAME = "GLI-Flow"
if getattr(sys, "frozen", False):
    # Packaged builds live beside the backend sources, examples, and WSL setup
    # script. Keep project data outside PyInstaller's temporary extraction dir.
    PROJECT_ROOT = Path(sys.executable).resolve().parent
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

_monaco_editor_module = import_module("src.gui.monaco_editor")
MonacoEditorServer = _monaco_editor_module.MonacoEditorServer
launch_monaco_url = _monaco_editor_module.launch_monaco_url

COLORS = {
    "app": "#F3F5F8",
    "surface": "#FFFFFF",
    "sidebar": "#172638",
    "sidebar_text": "#EAF0F6",
    "text": "#1D2939",
    "muted": "#667085",
    "border": "#D8DEE8",
    "accent": "#27678A",
    "accent_hover": "#1F5877",
    "positive": "#176B45",
    "positive_bg": "#EAF5EF",
    "warning": "#8A5B00",
    "warning_bg": "#FFF5DB",
    "negative": "#A12B25",
    "negative_bg": "#FBEDEC",
    "neutral_bg": "#EEF2F6",
    "log_bg": "#101923",
    "log_text": "#D6DEE8",
}

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _decode_wsl_output(data: bytes) -> str:
    if b"\x00" in data[:32]:
        return data.decode("utf-16-le", errors="replace").replace("\x00", "")
    return data.decode("utf-8", errors="replace")


def _wsl_executable() -> str | None:
    return shutil.which("wsl.exe") or shutil.which("wsl")


def _run_wsl_path(wsl: str, path: str | Path, style: str = "-u") -> str:
    completed = subprocess.run(
        [wsl, "--exec", "wslpath", style, str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=12,
        check=False,
        creationflags=CREATE_NO_WINDOW,
    )
    output = _decode_wsl_output(completed.stdout).strip()
    if completed.returncode != 0 or not output:
        detail = _decode_wsl_output(completed.stderr).strip()
        raise RuntimeError(detail or "WSL could not translate the selected path.")
    return output


def _wsl_command(wsl: str, linux_root: str, *args: str) -> list[str]:
    return [wsl, "--cd", linux_root, "--exec", *args]


def _find_number(value: Any, keys: tuple[str, ...]) -> float | None:
    if isinstance(value, dict):
        for key in keys:
            candidate = value.get(key)
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                return float(candidate)
        for nested in value.values():
            found = _find_number(nested, keys)
            if found is not None:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_number(nested, keys)
            if found is not None:
                return found
    return None


def _iteration_comparison_rows(
    reference_run: dict[str, Any],
    reference_record: dict[str, Any],
    compared_run: dict[str, Any],
    compared_record: dict[str, Any],
) -> list[tuple[str, str, str, str, str]]:
    """Format measured iteration and run-budget values for the comparison table."""
    rows: list[tuple[str, str, str, str, str]] = []

    def add_numeric(
        label: str,
        left: Any,
        right: Any,
        precision: int,
        preference: str,
        unit: str = "",
        signed: bool = False,
    ) -> None:
        valid_left = (
            isinstance(left, (int, float))
            and not isinstance(left, bool)
            and math.isfinite(float(left))
        )
        valid_right = (
            isinstance(right, (int, float))
            and not isinstance(right, bool)
            and math.isfinite(float(right))
        )
        if precision == 0:
            left_text = str(int(left)) if valid_left else "—"
            right_text = str(int(right)) if valid_right else "—"
        else:
            number_format = f"{{:{'+' if signed else ''}.{precision}f}}{{}}"
            left_text = number_format.format(float(left), unit) if valid_left else "—"
            right_text = number_format.format(float(right), unit) if valid_right else "—"
        if not (valid_left and valid_right):
            rows.append((label, left_text, right_text, "—", "Not recorded for both runs"))
            return
        delta = float(right) - float(left)
        delta_text = f"{delta:+.{precision}f}{unit}"
        if math.isclose(delta, 0.0, abs_tol=10 ** (-precision), rel_tol=0.0):
            interpretation = "No measured change"
        elif preference == "higher":
            interpretation = "Improved" if delta > 0 else "Regressed"
        elif preference == "lower":
            interpretation = "Improved" if delta < 0 else "Regressed"
        else:
            interpretation = "Compared value is higher" if delta > 0 else "Compared value is lower"
        rows.append((label, left_text, right_text, delta_text, interpretation))

    add_numeric(
        "Requested optimization limit",
        reference_run.get("max_iterations_requested"),
        compared_run.get("max_iterations_requested"),
        0,
        "neutral",
    )
    add_numeric(
        "Optimization iterations attempted",
        reference_run.get("physical_iterations_attempted"),
        compared_run.get("physical_iterations_attempted"),
        0,
        "neutral",
    )
    add_numeric(
        "Successful optimization iterations",
        reference_run.get("physical_iterations_completed"),
        compared_run.get("physical_iterations_completed"),
        0,
        "neutral",
    )
    add_numeric(
        "Selected iteration",
        reference_record.get("iteration"),
        compared_record.get("iteration"),
        0,
        "neutral",
    )
    add_numeric(
        "CLI clock hint",
        reference_run.get("clock_period_ns"),
        compared_run.get("clock_period_ns"),
        3,
        "neutral",
        " ns",
    )
    add_numeric(
        "WNS",
        reference_record.get("wns_ns"),
        compared_record.get("wns_ns"),
        3,
        "higher",
        " ns",
        signed=True,
    )
    add_numeric(
        "TNS",
        reference_record.get("tns_ns"),
        compared_record.get("tns_ns"),
        3,
        "higher",
        " ns",
        signed=True,
    )
    add_numeric(
        "Setup violations",
        reference_record.get("setup_violation_count"),
        compared_record.get("setup_violation_count"),
        0,
        "lower",
    )
    add_numeric(
        "Hold violations",
        reference_record.get("hold_violation_count"),
        compared_record.get("hold_violation_count"),
        0,
        "lower",
    )
    add_numeric(
        "Total violations",
        reference_record.get("num_violations"),
        compared_record.get("num_violations"),
        0,
        "lower",
    )
    add_numeric(
        "Runtime",
        reference_record.get("runtime_s"),
        compared_record.get("runtime_s"),
        1,
        "lower",
        " s",
    )

    left_constraints = str(reference_run.get("physical_constraint_source") or "unknown")
    right_constraints = str(compared_run.get("physical_constraint_source") or "unknown")
    constraint_note = (
        "Supplied SDC governs physical timing"
        if left_constraints == right_constraints == "input_sdc"
        else "Generated constraints govern physical timing"
        if left_constraints == right_constraints == "generated_sdc"
        else "Confirm constraint files before interpreting deltas"
    )
    rows.append(("Physical constraint source", left_constraints, right_constraints, "—", constraint_note))

    left_met = reference_record.get("timing_met")
    right_met = compared_record.get("timing_met")

    def met_text(value: Any) -> str:
        if value is True:
            return "MET"
        if value is False:
            return "NOT MET"
        return "—"
    if left_met is True and right_met is True:
        met_interpretation = "Met in both iterations"
    elif left_met is False and right_met is True:
        met_interpretation = "Compared iteration met timing"
    elif left_met is True and right_met is False:
        met_interpretation = "Compared iteration lost timing closure"
    elif left_met is False and right_met is False:
        met_interpretation = "Neither iteration met timing"
    else:
        met_interpretation = "Timing status not recorded for both"
    rows.append(("Timing target", met_text(left_met), met_text(right_met), "—", met_interpretation))

    def describe(record: dict[str, Any]) -> str:
        changes = record.get("changes")
        if not isinstance(changes, dict) or not changes:
            return "Baseline"
        parts = [f"{key}={value}" for key, value in sorted(changes.items())]
        return "; ".join(parts)

    rows.append(
        (
            "Applied changes",
            describe(reference_record),
            describe(compared_record),
            "—",
            "See selected run evidence",
        )
    )
    left_cause = str(reference_record.get("top_cause") or "—")
    right_cause = str(compared_record.get("top_cause") or "—")
    rows.append(("Top CCR cause", left_cause, right_cause, "—", "Ranked evidence for each iteration"))
    return rows


def _report_float(pattern: str, text: str, flags: int = re.IGNORECASE) -> float | None:
    match = re.search(pattern, text, flags)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _extract_openroad_critical_path(report_text: str) -> dict[str, Any] | None:
    """Extract the worst max-delay OpenSTA path and its ordered data arcs."""
    number = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
    blocks = re.split(r"(?=^Startpoint:\s*)", report_text, flags=re.MULTILINE)
    candidates: list[dict[str, Any]] = []
    for block in blocks:
        source_match = re.search(r"(?m)^Startpoint:\s*(\S+)", block)
        endpoint_match = re.search(r"(?m)^Endpoint:\s*(\S+)", block)
        type_match = re.search(r"(?m)^Path Type:\s*(\S+)", block)
        group_match = re.search(r"(?m)^Path Group:\s*(\S+)", block)
        if not source_match or not endpoint_match or not type_match:
            continue
        if type_match.group(1).lower() not in {"max", "setup"}:
            continue
        if group_match and group_match.group(1).lower() in {"async", "asynchronous"}:
            continue
        slack = _report_float(
            rf"slack\s*\((?:MET|VIOLATED)\)\s*:?\s*({number})\s*(?:ns)?",
            block,
        )
        if slack is None:
            slack = _report_float(rf"({number})\s+slack\s*\((?:MET|VIOLATED)\)", block)
        if slack is None:
            continue

        elements: list[dict[str, Any]] = []
        data_block = re.split(r"(?im)^\s*data arrival time\b", block, maxsplit=1)[0]
        for line in data_block.splitlines():
            arrow = re.search(r"\s[<>^v]\s+", line)
            if not arrow:
                net_match = re.match(r"\s*(\S+)\s+\(net\)\s*$", line)
                if net_match:
                    elements.append({
                        "name": net_match.group(1),
                        "kind": "net",
                        "delay_ns": None,
                        "cumulative_ns": None,
                    })
                continue
            description = line[arrow.end():].strip()
            item_match = re.match(r"(?P<name>\S+)\s+\((?P<kind>[^()]+)\)\s*$", description)
            if not item_match:
                continue
            name = item_match.group("name")
            kind = item_match.group("kind").strip()
            if name.lower() == "clock" or "edge" in kind.lower():
                continue
            if kind.lower() not in {"net", "in", "out", "input", "output"} and not re.search(
                r"(?:sky130|asap7|nangate|gf\d|lvt|hvt|_[xX]\d+$)", kind, re.IGNORECASE
            ):
                continue
            numeric = re.findall(number, line[:arrow.start()])
            delay_ns = None
            cumulative_ns = None
            if numeric:
                cumulative_ns = float(numeric[-1])
                if len(numeric) >= 2:
                    delay_ns = float(numeric[-2])
            elements.append({
                "name": name,
                "kind": kind,
                "delay_ns": delay_ns,
                "cumulative_ns": cumulative_ns,
            })

        candidates.append({
            "source": source_match.group(1),
            "destination": endpoint_match.group(1),
            "path_group": group_match.group(1) if group_match else "",
            "path_type": type_match.group(1),
            "slack_ns": slack,
            "elements": elements,
        })
    return min(candidates, key=lambda path: path["slack_ns"]) if candidates else None


def _extract_vivado_critical_path(report_text: str) -> dict[str, Any] | None:
    """Use the repository's report parser for Vivado setup paths."""
    try:
        from src.parsers.vivado_timing import parse_timing_path

        parsed_paths = parse_timing_path(report_text)
    except (ImportError, AttributeError, ValueError, TypeError, IndexError):
        return None
    candidates: list[dict[str, Any]] = []
    for path in parsed_paths:
        if str(path.path_type).lower() != "setup" or not math.isfinite(float(path.slack_ns)):
            continue
        elements = []
        for cell in path.cells:
            instance = str(cell.instance)
            if instance.endswith("/C") or "setup_" in str(cell.prop_type).lower():
                continue
            elements.append({
                "name": instance or str(cell.cell_type),
                "kind": str(cell.cell_type),
                "delay_ns": float(cell.incr_ns),
                "cumulative_ns": float(cell.path_ns),
            })
        candidates.append({
            "source": str(path.source),
            "destination": str(path.destination),
            "path_group": str(path.path_group),
            "path_type": str(path.path_type),
            "slack_ns": float(path.slack_ns),
            "data_path_delay_ns": float(path.data_path_delay_ns),
            "logic_delay_ns": float(path.logic_delay_ns),
            "route_delay_ns": float(path.route_delay_ns),
            "logic_levels": int(path.logic_levels),
            "elements": elements,
        })
    return min(candidates, key=lambda path: path["slack_ns"]) if candidates else None


def _extract_critical_path(report_text: str) -> dict[str, Any] | None:
    if not report_text.strip():
        return None
    openroad_path = _extract_openroad_critical_path(report_text)
    return openroad_path or _extract_vivado_critical_path(report_text)


class GLITimingClosureApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._wsl: str | None = _wsl_executable()
        self._linux_root = ""
        self._probe: dict[str, Any] = {}
        self._job_kind: str | None = None
        self._bridge_pid: int | None = None
        self._cancel_when_started = False
        self._summary: dict[str, Any] = {}
        self._summary_path = ""
        self._artifacts: list[dict[str, str]] = []
        self._comparison_runs: list[dict[str, Any]] = []
        self._history_loading = False
        self._history_loaded = False
        self._main_scroll_update_pending = False
        self._timing_report_text = ""
        self._timing_report_path = ""
        self._parsed_timing_report = ""
        self._critical_path: dict[str, Any] | None = None
        self.project_root: Path | None = None
        self._tree_paths: dict[str, Path] = {}
        self._monaco_editor = MonacoEditorServer(PROJECT_ROOT / "editor")
        self._tree_revision = 0
        self._project_scanning = False
        self._project_sdc_count = 0
        self._project_rtl_dirs: list[str] = []
        self._project_scan_incomplete = False
        self._source_selection_explicit = False
        self._job_running = False
        self._close_after_job = False
        self._configure_window()
        self._build_styles()
        self._build_layout()
        self._set_input_mode()
        self.root.after(100, self._poll_events)
        self.refresh_backend_status()

    def _configure_window(self) -> None:
        self.root.title(APP_NAME)
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        width = min(1480, max(900, screen_width - 60))
        height = min(920, max(620, screen_height - 90))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(900, width), min(620, height))
        self.root.configure(background=COLORS["app"])
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("App.TFrame", background=COLORS["app"])
        style.configure("Sidebar.TFrame", background=COLORS["sidebar"])
        style.configure("Card.TFrame", background=COLORS["surface"])
        style.configure(
            "TLabel",
            background=COLORS["app"],
            foreground=COLORS["text"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "Muted.TLabel",
            background=COLORS["app"],
            foreground=COLORS["muted"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "Card.TLabel",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "CardMuted.TLabel",
            background=COLORS["surface"],
            foreground=COLORS["muted"],
            font=("Segoe UI", 8),
        )
        style.configure(
            "Title.TLabel",
            background=COLORS["app"],
            foreground=COLORS["text"],
            font=("Segoe UI Semibold", 21),
        )
        style.configure(
            "Section.TLabel",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            font=("Segoe UI Semibold", 11),
        )
        style.configure(
            "AppSection.TLabel",
            background=COLORS["app"],
            foreground=COLORS["text"],
            font=("Segoe UI Semibold", 11),
        )
        style.configure(
            "Sidebar.TLabel",
            background=COLORS["sidebar"],
            foreground=COLORS["sidebar_text"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "SidebarBrand.TLabel",
            background=COLORS["sidebar"],
            foreground="#FFFFFF",
            font=("Segoe UI Semibold", 13),
        )
        style.configure(
            "SidebarSub.TLabel",
            background=COLORS["sidebar"],
            foreground="#AEBECE",
            font=("Segoe UI", 8),
        )
        style.configure(
            "TEntry",
            fieldbackground=COLORS["surface"],
            foreground=COLORS["text"],
            padding=(8, 7),
            bordercolor=COLORS["border"],
            lightcolor=COLORS["border"],
            darkcolor=COLORS["border"],
        )
        style.map("TEntry", bordercolor=[("focus", COLORS["accent"])])
        style.configure(
            "TCombobox",
            fieldbackground=COLORS["surface"],
            background=COLORS["surface"],
            foreground=COLORS["text"],
            padding=(7, 5),
            bordercolor=COLORS["border"],
        )
        style.configure(
            "TButton",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            bordercolor=COLORS["border"],
            padding=(11, 7),
            font=("Segoe UI Semibold", 9),
        )
        style.map(
            "TButton",
            background=[("active", "#F0F4F7"), ("disabled", "#E9EDF2")],
            foreground=[("disabled", "#98A2B3")],
        )
        style.configure(
            "Primary.TButton",
            background=COLORS["accent"],
            foreground="#FFFFFF",
            bordercolor=COLORS["accent"],
            padding=(15, 8),
            font=("Segoe UI Semibold", 9),
        )
        style.map(
            "Primary.TButton",
            background=[("active", COLORS["accent_hover"]), ("disabled", "#A7B7C4")],
            bordercolor=[("active", COLORS["accent_hover"])],
            foreground=[("disabled", "#FFFFFF")],
        )
        style.configure(
            "Danger.TButton",
            background=COLORS["negative_bg"],
            foreground=COLORS["negative"],
            bordercolor=COLORS["negative_bg"],
            padding=(11, 7),
        )
        style.map("Danger.TButton", background=[("active", "#F6DAD8")])
        style.configure(
            "TCheckbutton",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "TNotebook",
            background=COLORS["surface"],
            borderwidth=0,
            tabmargins=(0, 5, 0, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background="#F0F3F6",
            foreground=COLORS["muted"],
            padding=(13, 8),
            font=("Segoe UI Semibold", 9),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLORS["surface"])],
            foreground=[("selected", COLORS["accent"])],
            focuscolor=[("focus", COLORS["surface"])],
        )
        # Native Windows themes draw a dotted rectangle around the tab label
        # whenever the notebook receives focus. Remove only that focus element
        # while preserving the active theme's tab and padding elements.
        def without_tab_focus(
            layout: list[tuple[str, dict[str, Any]]],
        ) -> list[tuple[str, dict[str, Any]]]:
            cleaned: list[tuple[str, dict[str, Any]]] = []
            for element, raw_options in layout:
                if element.lower().endswith(".focus"):
                    children = raw_options.get("children")
                    if isinstance(children, (list, tuple)):
                        cleaned.extend(without_tab_focus(list(children)))
                    continue
                options = dict(raw_options)
                children = options.get("children")
                if isinstance(children, (list, tuple)):
                    options["children"] = without_tab_focus(list(children))
                cleaned.append((element, options))
            return cleaned

        tab_layout = without_tab_focus(style.layout("TNotebook.Tab"))
        if tab_layout:
            style.layout("TNotebook.Tab", tab_layout)
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor="#E7ECF1",
            background=COLORS["accent"],
            bordercolor="#E7ECF1",
            lightcolor=COLORS["accent"],
            darkcolor=COLORS["accent"],
        )
        style.configure(
            "Project.Treeview",
            background=COLORS["sidebar"],
            fieldbackground=COLORS["sidebar"],
            foreground=COLORS["sidebar_text"],
            borderwidth=0,
            rowheight=24,
            font=("Segoe UI", 9),
        )
        style.map(
            "Project.Treeview",
            background=[("selected", "#31516C")],
            foreground=[("selected", "#FFFFFF")],
        )
        style.configure(
            "Comparison.Treeview",
            background=COLORS["surface"],
            fieldbackground=COLORS["surface"],
            foreground=COLORS["text"],
            bordercolor=COLORS["border"],
            rowheight=25,
            font=("Segoe UI", 8),
        )
        style.configure(
            "Comparison.Treeview.Heading",
            background=COLORS["neutral_bg"],
            foreground=COLORS["text"],
            font=("Segoe UI Semibold", 8),
        )

    def _build_layout(self) -> None:
        outer = ttk.Frame(self.root, style="App.TFrame")
        outer.pack(fill="both", expand=True)

        self.sidebar = tk.Frame(outer, background=COLORS["sidebar"], width=258)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)

        brand = ttk.Frame(self.sidebar, style="Sidebar.TFrame")
        brand.pack(fill="x", padx=18, pady=(19, 19))
        self._sidebar_label("GLI", "SidebarBrand.TLabel", parent=brand, pady=(0, 3))
        self._sidebar_label("RTL-TO-GDSII WORKBENCH", "SidebarSub.TLabel", parent=brand, pady=(0, 0))

        project_heading = tk.Frame(self.sidebar, background=COLORS["sidebar"])
        project_heading.pack(fill="x", padx=13, pady=(2, 7))
        tk.Label(
            project_heading,
            text="PROJECT EXPLORER",
            background=COLORS["sidebar"],
            foreground="#AEBECE",
            font=("Segoe UI Semibold", 8),
            anchor="w",
        ).pack(side="left", fill="x", expand=True)
        self.open_project_button = ttk.Button(project_heading, text="Open project", command=self.browse_project)
        self.open_project_button.pack(side="right")

        self.project_name_label = tk.Label(
            self.sidebar,
            text="No project open",
            background=COLORS["sidebar"],
            foreground="#FFFFFF",
            font=("Segoe UI Semibold", 10),
            anchor="w",
            justify="left",
            wraplength=224,
        )
        self.project_name_label.pack(fill="x", padx=14, pady=(1, 2))
        self.project_path_label = tk.Label(
            self.sidebar,
            text="Choose a project folder to browse RTL, SDC and reports.",
            background=COLORS["sidebar"],
            foreground="#AEBECE",
            font=("Segoe UI", 8),
            anchor="w",
            justify="left",
            wraplength=224,
        )
        self.project_path_label.pack(fill="x", padx=14, pady=(0, 9))

        tree_host = tk.Frame(self.sidebar, background=COLORS["sidebar"])
        tree_host.pack(fill="both", expand=True, padx=(10, 4), pady=(0, 6))
        self.project_tree = ttk.Treeview(
            tree_host,
            show="tree",
            selectmode="browse",
            style="Project.Treeview",
        )
        self.project_tree.pack(side="left", fill="both", expand=True)
        tree_scroll = ttk.Scrollbar(tree_host, orient="vertical", command=self.project_tree.yview)
        tree_scroll.pack(side="right", fill="y")
        self.project_tree.configure(yscrollcommand=tree_scroll.set)
        self.project_tree.bind("<<TreeviewSelect>>", self._on_project_tree_select)

        explorer_actions = tk.Frame(self.sidebar, background=COLORS["sidebar"])
        explorer_actions.pack(fill="x", padx=10, pady=(2, 8))
        self.set_source_button = ttk.Button(explorer_actions, text="Set source folder", command=self.set_selected_as_rtl)
        self.set_source_button.pack(
            side="left", fill="x", expand=True
        )
        self.refresh_tree_button = ttk.Button(explorer_actions, text="Refresh", command=self.refresh_project_tree)
        self.refresh_tree_button.pack(
            side="left", padx=(5, 0)
        )
        self.open_editor_button = ttk.Button(
            self.sidebar,
            text="Open in Monaco",
            command=self.open_selected_in_monaco,
        )
        self.open_editor_button.pack(fill="x", padx=10, pady=(0, 8))

        sidebar_footer = tk.Frame(self.sidebar, background=COLORS["sidebar"])
        sidebar_footer.pack(side="bottom", fill="x", padx=14, pady=14)
        tk.Label(
            sidebar_footer,
            text="Windows desktop workspace",
            background=COLORS["sidebar"],
            foreground="#AEBECE",
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            sidebar_footer,
            text="WSL backend",
            background=COLORS["sidebar"],
            foreground="#AEBECE",
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x", pady=(3, 0))

        main_host = ttk.Frame(outer, style="App.TFrame")
        main_host.pack(side="left", fill="both", expand=True)
        self.main_canvas = tk.Canvas(
            main_host,
            background=COLORS["app"],
            borderwidth=0,
            highlightthickness=0,
        )
        self.main_scrollbar = ttk.Scrollbar(
            main_host,
            orient="vertical",
            command=self.main_canvas.yview,
        )
        self.main_canvas.configure(yscrollcommand=self.main_scrollbar.set)
        self.main_scrollbar.pack(side="right", fill="y")
        self.main_canvas.pack(side="left", fill="both", expand=True)
        self.main = ttk.Frame(self.main_canvas, style="App.TFrame", padding=(26, 22, 26, 20))
        self._main_window = self.main_canvas.create_window((0, 0), window=self.main, anchor="nw")
        self.main.bind("<Configure>", self._sync_main_scrollregion)
        self.main_canvas.bind("<Configure>", self._resize_main_window)
        self.root.bind_all("<MouseWheel>", self._on_main_mousewheel, add="+")
        self.root.bind_all("<Button-4>", self._on_main_mousewheel, add="+")
        self.root.bind_all("<Button-5>", self._on_main_mousewheel, add="+")
        self.main.columnconfigure(0, weight=1)
        self.main.rowconfigure(5, weight=1)

        header = ttk.Frame(self.main, style="App.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 17))
        header.columnconfigure(0, weight=1)
        title_stack = ttk.Frame(header, style="App.TFrame")
        title_stack.grid(row=0, column=0, sticky="w")
        ttk.Label(title_stack, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_stack,
            text="RTL-to-GDSII workbench with timing closure through WSL",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(4, 0))
        self.refresh_button = ttk.Button(header, text="Refresh status", command=self.refresh_backend_status)
        self.refresh_button.grid(row=0, column=1, sticky="e", padx=(14, 0))

        self.status_strip = ttk.Frame(self.main, style="App.TFrame")
        self.status_strip.grid(row=1, column=0, sticky="ew", pady=(0, 15))
        for column in range(4):
            self.status_strip.columnconfigure(column, weight=1, uniform="status")
        self.status_cards: dict[str, dict[str, Any]] = {}
        self._make_status_card(self.status_strip, 0, "wsl", "WSL", "Checking availability")
        self._make_status_card(self.status_strip, 1, "python", "Python backend", "Checking dependencies")
        self._make_status_card(self.status_strip, 2, "physical", "Physical PnR", "Checking tools")
        self._make_status_card(self.status_strip, 3, "ai", "LLM provider", "Checking configuration")

        self.llm_card = self._card(self.main)
        self.llm_card.grid(row=2, column=0, sticky="ew", pady=(0, 15))
        self.llm_card.columnconfigure(0, weight=1)
        llm_heading = ttk.Frame(self.llm_card, style="Card.TFrame", padding=(17, 13, 17, 0))
        llm_heading.grid(row=0, column=0, sticky="ew")
        llm_heading.columnconfigure(0, weight=1)
        ttk.Label(llm_heading, text="LLM timing proposals", style="Section.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.configure_llm_button = ttk.Button(
            llm_heading,
            text="Configure provider",
            command=self.configure_llm,
        )
        self.configure_llm_button.grid(row=0, column=1, sticky="e")
        self.llm_description = ttk.Label(
            self.llm_card,
            text=(
                "Opt in to model-generated RTL and timing recommendations during RTL-to-GDSII or timing-report analysis. "
                "Results and their LLM or fallback provenance appear in the AI and optimization tab."
            ),
            style="CardMuted.TLabel",
            wraplength=1120,
            justify="left",
        )
        self.llm_description.grid(row=1, column=0, sticky="ew", padx=17, pady=(7, 3))
        llm_controls = ttk.Frame(self.llm_card, style="Card.TFrame", padding=(17, 3, 17, 12))
        llm_controls.grid(row=2, column=0, sticky="ew")
        llm_controls.columnconfigure(1, weight=1)
        self.ai_enabled = tk.BooleanVar(value=False)
        self.ai_toggle = ttk.Checkbutton(
            llm_controls,
            text="Enable LLM suggestions for the next run",
            variable=self.ai_enabled,
        )
        self.ai_toggle.grid(row=0, column=0, sticky="w", padx=(0, 14))
        self.llm_status_label = ttk.Label(
            llm_controls,
            text="Checking the WSL project configuration…",
            style="CardMuted.TLabel",
            wraplength=760,
            justify="left",
        )
        self.llm_status_label.grid(row=0, column=1, sticky="w")

        self.form_card = self._card(self.main)
        self.form_card.grid(row=3, column=0, sticky="ew", pady=(0, 15))
        self.form_card.columnconfigure(0, weight=1)
        ttk.Label(self.form_card, text="Run configuration", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", padx=17, pady=(15, 13)
        )

        form = ttk.Frame(self.form_card, style="Card.TFrame", padding=(17, 0, 17, 7))
        form.grid(row=1, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Flow", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=5)
        self.input_mode = tk.StringVar(value="RTL to GDSII")
        self.mode_combo = ttk.Combobox(
            form,
            textvariable=self.input_mode,
            values=("RTL to GDSII", "Timing report"),
            state="readonly",
            width=22,
        )
        self.mode_combo.grid(row=0, column=1, sticky="w", pady=5)
        self.mode_combo.bind("<<ComboboxSelected>>", lambda _event: self._set_input_mode())

        self.input_label = ttk.Label(form, text="RTL source", style="Card.TLabel")
        self.input_label.grid(row=1, column=0, sticky="w", pady=5)
        self.input_path = tk.StringVar()
        self.path_entry = ttk.Entry(form, textvariable=self.input_path)
        self.path_entry.grid(row=1, column=1, sticky="ew", pady=5)
        path_actions = ttk.Frame(form, style="Card.TFrame")
        path_actions.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=5)
        self.browse_button = ttk.Button(path_actions, text="Browse file", command=self.browse_input)
        self.browse_button.pack(side="left")
        self.folder_button = ttk.Button(path_actions, text="Browse folder", command=self.browse_folder)
        self.folder_button.pack(side="left", padx=(6, 0))
        self.sample_button = ttk.Button(path_actions, text="Pass candidate", command=self.load_sample)
        self.sample_button.pack(side="left", padx=(6, 0))
        self.fail_sample_button = ttk.Button(
            path_actions,
            text="Fail candidate",
            command=self.load_timing_fail_sample,
        )
        self.fail_sample_button.pack(side="left", padx=(6, 0))

        self.sdc_row = ttk.Frame(form, style="Card.TFrame")
        self.sdc_row.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(3, 3))
        self.sdc_row.columnconfigure(1, weight=1)
        ttk.Label(self.sdc_row, text="Timing constraints (SDC)", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=5
        )
        self.sdc_path = tk.StringVar()
        self.sdc_entry = ttk.Entry(self.sdc_row, textvariable=self.sdc_path)
        self.sdc_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=5)
        self.sdc_browse_button = ttk.Button(self.sdc_row, text="Browse SDC", command=self.browse_sdc)
        self.sdc_browse_button.grid(row=0, column=2, sticky="e", pady=5)

        self.rtl_options = ttk.Frame(form, style="Card.TFrame")
        self.rtl_options.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(7, 1))
        for index, weight in enumerate((1, 1, 1, 1)):
            self.rtl_options.columnconfigure(index, weight=weight)
        self.top_module = tk.StringVar()
        self.clock_period = tk.StringVar(value="20.0")
        self.clock_port = tk.StringVar(value="clk")
        self.max_iterations = tk.StringVar(value="5")
        self.rtl_entries: list[ttk.Entry] = []
        self._add_option(
            self.rtl_options,
            0,
            "Top module",
            self.top_module,
            "Auto-detect if unambiguous; enter if needed",
        )
        self._add_option(self.rtl_options, 1, "Clock period (ns, analysis hint)", self.clock_period, "10.0")
        self._add_option(self.rtl_options, 2, "Clock port", self.clock_port, "clk")
        self._add_option(self.rtl_options, 3, "Max iterations", self.max_iterations, "5")

        self.advanced_toggle = ttk.Button(
            form,
            text="Show advanced physical options",
            command=self.toggle_advanced_options,
        )
        self.advanced_toggle.grid(row=4, column=0, sticky="w", pady=(5, 3))
        self.advanced_options = ttk.Frame(form, style="Card.TFrame")
        self.advanced_options.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(3, 6))
        for index in range(3):
            self.advanced_options.columnconfigure(index, weight=1)
        self.platform = tk.StringVar()
        self.pdk_root = tk.StringVar()
        self.corner_libraries = tk.StringVar()
        self._add_option(self.advanced_options, 0, "ORFS platform", self.platform, "Auto-detect")
        self._add_option(self.advanced_options, 1, "PDK root (optional)", self.pdk_root, "Installed PDK directory")
        self._add_option(
            self.advanced_options,
            2,
            "Corner libraries (NAME=path; ...)",
            self.corner_libraries,
            "Optional multi-corner Liberty files",
        )
        self.advanced_options.grid_remove()
        self.advanced_visible = False

        self.form_footer = ttk.Frame(self.form_card, style="Card.TFrame", padding=(17, 6, 17, 15))
        self.form_footer.grid(row=2, column=0, sticky="ew")
        self.form_footer.columnconfigure(0, weight=1)
        self.backend_note = ttk.Label(
            self.form_footer,
            text="Physical implementation runs in WSL. Timing results come from OpenROAD static timing analysis.",
            style="CardMuted.TLabel",
        )
        self.backend_note.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        self.setup_button = ttk.Button(
            self.form_footer,
            text="Set up WSL dependencies",
            command=self.setup_backend,
        )
        self.setup_button.grid(row=1, column=0, sticky="w")
        self.stop_button = ttk.Button(
            self.form_footer,
            text="Stop",
            style="Danger.TButton",
            command=self.stop_job,
            state="disabled",
        )
        self.stop_button.grid(row=1, column=2, sticky="e", padx=(0, 6))
        self.run_button = ttk.Button(
            self.form_footer,
            text="Run RTL to GDSII",
            style="Primary.TButton",
            command=self.run_analysis,
            state="disabled",
        )
        self.run_button.grid(row=1, column=3, sticky="e")

        result_heading = ttk.Frame(self.main, style="App.TFrame")
        result_heading.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        result_heading.columnconfigure(0, weight=1)
        ttk.Label(result_heading, text="Run results", style="AppSection.TLabel").grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(result_heading, mode="indeterminate", length=130)
        self.progress.grid(row=0, column=1, sticky="e", padx=(0, 10))
        self.run_status = ttk.Label(result_heading, text="No run started", style="Muted.TLabel")
        self.run_status.grid(row=0, column=2, sticky="e")

        results_area = ttk.Frame(self.main, style="App.TFrame")
        results_area.grid(row=5, column=0, sticky="nsew")
        results_area.columnconfigure(0, weight=1)
        results_area.rowconfigure(2, weight=1)

        self.summary_banner = tk.Label(
            results_area,
            text="Open a project and run RTL to GDSII to review physical timing evidence.",
            anchor="w",
            justify="left",
            background=COLORS["neutral_bg"],
            foreground=COLORS["muted"],
            font=("Segoe UI Semibold", 9),
            padx=13,
            pady=10,
            wraplength=1050,
        )
        self.summary_banner.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.metric_row = ttk.Frame(results_area, style="App.TFrame")
        self.metric_row.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        for column in range(3):
            self.metric_row.columnconfigure(column, weight=1, uniform="metric")
        self.metric_labels: dict[str, tk.Label] = {}
        self.metric_titles: dict[str, ttk.Label] = {}
        self._make_metric_card(self.metric_row, 0, "reference", "Reference WNS")
        self._make_metric_card(self.metric_row, 1, "result", "Physical WNS")
        self._make_metric_card(self.metric_row, 2, "iterations", "Iterations")

        # ttk otherwise derives the work area height from the selected page.
        # Some pages have very different requested heights, so tab changes can
        # collapse the whole results section. Fix the page viewport height and
        # let the outer workspace scroll when the screen is smaller.
        self.notebook = ttk.Notebook(results_area, height=560)
        self.notebook.grid(row=2, column=0, sticky="nsew")
        log_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        result_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        graph_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        optimization_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        comparison_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        files_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        self.notebook.add(log_tab, text="Run log")
        self.notebook.add(result_tab, text="Timing detail")
        self.notebook.add(graph_tab, text="Timing graphs")
        self.notebook.add(comparison_tab, text="Compare iterations")
        self.optimization_tab = optimization_tab
        self.notebook.add(optimization_tab, text="AI and optimization")
        physical_feedback_tab = ttk.Frame(self.notebook, style="Card.TFrame")
        self.notebook.add(physical_feedback_tab, text="SEG / CCR")
        physical_feedback_tab.columnconfigure(0, weight=1)
        physical_feedback_tab.rowconfigure(1, weight=1)
        feedback_header = ttk.Frame(physical_feedback_tab, style="Card.TFrame")
        feedback_header.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        ttk.Label(
            feedback_header,
            text="Physical feedback iteration",
            style="Section.TLabel",
        ).pack(side="left")
        self.seg_iteration_var = tk.StringVar(value="No physical iterations")
        self.seg_iteration_picker = ttk.Combobox(
            feedback_header,
            textvariable=self.seg_iteration_var,
            state="readonly",
            width=22,
            values=("No physical iterations",),
        )
        self.seg_iteration_picker.pack(side="right")
        self.seg_iteration_picker.bind("<<ComboboxSelected>>", self._on_seg_iteration_selected)

        self.feedback_notebook = ttk.Notebook(physical_feedback_tab)
        self.feedback_notebook.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        feedback_graphs_tab = ttk.Frame(self.feedback_notebook, style="Card.TFrame")
        feedback_evidence_tab = ttk.Frame(self.feedback_notebook, style="Card.TFrame")
        self.feedback_notebook.add(feedback_graphs_tab, text="Graphs")
        self.feedback_notebook.add(feedback_evidence_tab, text="Run evidence")

        feedback_graphs_tab.columnconfigure(0, weight=1)
        feedback_graphs_tab.rowconfigure(1, weight=3)
        feedback_graphs_tab.rowconfigure(4, weight=2)
        ttk.Label(feedback_graphs_tab, text="SEG · worst reported setup path", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", padx=12, pady=(9, 3)
        )
        self.seg_graph_caption = ttk.Label(
            feedback_graphs_tab,
            text="A physical run with a detailed OpenSTA setup path will populate this graph.",
            style="CardMuted.TLabel",
            wraplength=1100,
        )
        self.seg_graph_caption.grid(row=2, column=0, sticky="ew", padx=12, pady=(2, 8))
        seg_graph_host = ttk.Frame(feedback_graphs_tab, style="Card.TFrame")
        seg_graph_host.grid(row=1, column=0, sticky="nsew", padx=9)
        seg_graph_host.columnconfigure(0, weight=1)
        seg_graph_host.rowconfigure(0, weight=1)
        self.seg_graph_canvas = tk.Canvas(
            seg_graph_host,
            height=220,
            background=COLORS["surface"],
            highlightthickness=0,
        )
        self.seg_graph_canvas.grid(row=0, column=0, sticky="nsew")
        seg_graph_scroll = ttk.Scrollbar(seg_graph_host, orient="horizontal", command=self.seg_graph_canvas.xview)
        seg_graph_scroll.grid(row=1, column=0, sticky="ew")
        self.seg_graph_canvas.configure(xscrollcommand=seg_graph_scroll.set)
        self.seg_graph_canvas.bind("<Configure>", lambda _event: self._draw_seg_ccr_graphs())

        ttk.Label(feedback_graphs_tab, text="CCR · ranked causal evidence", style="Section.TLabel").grid(
            row=3, column=0, sticky="w", padx=12, pady=(1, 3)
        )
        ccr_graph_host = ttk.Frame(feedback_graphs_tab, style="Card.TFrame")
        ccr_graph_host.grid(row=4, column=0, sticky="nsew", padx=9, pady=(0, 4))
        ccr_graph_host.columnconfigure(0, weight=1)
        ccr_graph_host.rowconfigure(0, weight=1)
        self.ccr_graph_canvas = tk.Canvas(
            ccr_graph_host,
            height=165,
            background=COLORS["surface"],
            highlightthickness=0,
        )
        self.ccr_graph_canvas.grid(row=0, column=0, sticky="nsew")
        ccr_graph_scroll = ttk.Scrollbar(ccr_graph_host, orient="vertical", command=self.ccr_graph_canvas.yview)
        ccr_graph_scroll.grid(row=0, column=1, sticky="ns")
        self.ccr_graph_canvas.configure(yscrollcommand=ccr_graph_scroll.set)
        self.ccr_graph_canvas.bind("<Configure>", lambda _event: self._draw_seg_ccr_graphs())
        self.ccr_graph_caption = ttk.Label(
            feedback_graphs_tab,
            text="Cause scores rank evidence strength; they are not probabilities.",
            style="CardMuted.TLabel",
            wraplength=1100,
        )
        self.ccr_graph_caption.grid(row=5, column=0, sticky="ew", padx=12, pady=(0, 7))

        self.seg_ccr_text = tk.Text(
            feedback_evidence_tab,
            background=COLORS["surface"],
            foreground=COLORS["text"],
            relief="flat",
            wrap="word",
            font=("Segoe UI", 9),
            padx=15,
            pady=13,
            state="disabled",
        )
        self.seg_ccr_text.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=10)
        seg_ccr_scroll = ttk.Scrollbar(feedback_evidence_tab, orient="vertical", command=self.seg_ccr_text.yview)
        seg_ccr_scroll.pack(side="right", fill="y", padx=(0, 10), pady=10)
        self.seg_ccr_text.configure(yscrollcommand=seg_ccr_scroll.set)

        comparison_tab.columnconfigure(0, weight=1)
        comparison_tab.rowconfigure(3, weight=1)
        comparison_header = ttk.Frame(comparison_tab, style="Card.TFrame")
        comparison_header.grid(row=0, column=0, sticky="ew", padx=13, pady=(11, 6))
        ttk.Label(
            comparison_header,
            text="Compare measured PnR iterations",
            style="Section.TLabel",
        ).pack(side="left")
        self.iteration_history_button = ttk.Button(
            comparison_header,
            text="Refresh saved runs",
            command=lambda: self.load_iteration_history(force=True),
            state="disabled",
        )
        self.iteration_history_button.pack(side="right")

        comparison_selectors = ttk.Frame(comparison_tab, style="Card.TFrame")
        comparison_selectors.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 6))
        comparison_selectors.columnconfigure(0, weight=1, uniform="comparison")
        comparison_selectors.columnconfigure(1, weight=1, uniform="comparison")
        self.comparison_run_combos: dict[str, ttk.Combobox] = {}
        self.comparison_iteration_combos: dict[str, ttk.Combobox] = {}
        for column, side, heading in (
            (0, "reference", "Reference run and iteration"),
            (1, "compared", "Compared run and iteration"),
        ):
            selector = ttk.Frame(comparison_selectors, style="Card.TFrame", padding=(7, 4))
            selector.grid(row=0, column=column, sticky="ew", padx=4)
            selector.columnconfigure(1, weight=1)
            ttk.Label(selector, text=heading, style="Card.TLabel").grid(
                row=0, column=0, columnspan=2, sticky="w", pady=(0, 4)
            )
            ttk.Label(selector, text="Saved run", style="CardMuted.TLabel").grid(
                row=1, column=0, sticky="w", padx=(0, 8), pady=2
            )
            run_combo = ttk.Combobox(selector, state="readonly", width=42)
            run_combo.grid(row=1, column=1, sticky="ew", pady=2)
            run_combo.bind(
                "<<ComboboxSelected>>",
                lambda _event, selected_side=side: self._on_comparison_run_selected(selected_side),
            )
            self.comparison_run_combos[side] = run_combo
            ttk.Label(selector, text="Iteration", style="CardMuted.TLabel").grid(
                row=2, column=0, sticky="w", padx=(0, 8), pady=2
            )
            iteration_combo = ttk.Combobox(selector, state="readonly", width=42)
            iteration_combo.grid(row=2, column=1, sticky="ew", pady=2)
            iteration_combo.bind("<<ComboboxSelected>>", lambda _event: self._render_iteration_comparison())
            self.comparison_iteration_combos[side] = iteration_combo

        self.iteration_comparison_status = ttk.Label(
            comparison_tab,
            text="Refresh saved runs to compare iteration limits and measured results. Select the same run on both sides to compare iterations within one run.",
            style="CardMuted.TLabel",
            wraplength=1100,
            justify="left",
        )
        self.iteration_comparison_status.grid(row=2, column=0, sticky="ew", padx=14, pady=(2, 6))
        compare_table_host = ttk.Frame(comparison_tab, style="Card.TFrame")
        compare_table_host.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 4))
        compare_table_host.columnconfigure(0, weight=1)
        compare_table_host.rowconfigure(0, weight=1)
        compare_columns = ("metric", "reference", "compared", "delta", "interpretation")
        self.iteration_comparison_table = ttk.Treeview(
            compare_table_host,
            columns=compare_columns,
            show="headings",
            height=11,
            style="Comparison.Treeview",
            selectmode="none",
        )
        for column, title, width in (
            ("metric", "Metric", 190),
            ("reference", "Reference", 200),
            ("compared", "Compared", 200),
            ("delta", "Change", 115),
            ("interpretation", "Interpretation", 280),
        ):
            self.iteration_comparison_table.heading(column, text=title, anchor="w")
            self.iteration_comparison_table.column(column, width=width, minwidth=90, anchor="w", stretch=True)
        self.iteration_comparison_table.grid(row=0, column=0, sticky="nsew")
        compare_vertical = ttk.Scrollbar(
            compare_table_host, orient="vertical", command=self.iteration_comparison_table.yview
        )
        compare_vertical.grid(row=0, column=1, sticky="ns")
        compare_horizontal = ttk.Scrollbar(
            compare_table_host, orient="horizontal", command=self.iteration_comparison_table.xview
        )
        compare_horizontal.grid(row=1, column=0, sticky="ew")
        self.iteration_comparison_table.configure(
            yscrollcommand=compare_vertical.set,
            xscrollcommand=compare_horizontal.set,
        )
        ttk.Label(
            comparison_tab,
            text=(
                "Only measured physical iterations are compared. The baseline is iteration 0; requested limits count "
                "optimization iterations after the baseline. A supplied SDC governs physical timing; the CLI clock "
                "value is shown as a hint."
            ),
            style="CardMuted.TLabel",
            wraplength=1100,
        ).grid(row=4, column=0, sticky="ew", padx=14, pady=(2, 9))
        self.notebook.add(files_tab, text="Output files")

        # Keep every page's requested viewport identical. Without this, the
        # Windows theme can resize the notebook when a tab with a shorter
        # requested content height is selected.
        for page in (
            log_tab,
            result_tab,
            graph_tab,
            optimization_tab,
            comparison_tab,
            physical_feedback_tab,
            files_tab,
        ):
            page.configure(height=560)
            page.pack_propagate(False)
            page.grid_propagate(False)

        self.log_text = tk.Text(
            log_tab,
            background=COLORS["log_bg"],
            foreground=COLORS["log_text"],
            insertbackground="#FFFFFF",
            selectbackground="#31516C",
            relief="flat",
            wrap="word",
            font=("Cascadia Mono", 9),
            padx=12,
            pady=11,
            state="disabled",
        )
        self.log_text.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=10)
        log_scroll = ttk.Scrollbar(log_tab, orient="vertical", command=self.log_text.yview)
        log_scroll.pack(side="right", fill="y", padx=(0, 10), pady=10)
        self.log_text.configure(yscrollcommand=log_scroll.set)

        self.detail_text = tk.Text(
            result_tab,
            background=COLORS["surface"],
            foreground=COLORS["text"],
            relief="flat",
            wrap="word",
            font=("Segoe UI", 9),
            padx=16,
            pady=13,
            state="disabled",
        )
        self.detail_text.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=10)
        detail_scroll = ttk.Scrollbar(result_tab, orient="vertical", command=self.detail_text.yview)
        detail_scroll.pack(side="right", fill="y", padx=(0, 10), pady=10)
        self.detail_text.configure(yscrollcommand=detail_scroll.set)

        graph_tab.columnconfigure(0, weight=1)
        graph_tab.rowconfigure(1, weight=1)
        graph_tab.rowconfigure(4, weight=1)
        ttk.Label(graph_tab, text="Physical WNS by iteration", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", padx=13, pady=(12, 4)
        )
        self.trajectory_canvas = tk.Canvas(
            graph_tab,
            height=205,
            background=COLORS["surface"],
            highlightthickness=0,
        )
        self.trajectory_canvas.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.trajectory_canvas.bind("<Configure>", lambda _event: self._draw_trajectory_graph())
        ttk.Label(graph_tab, text="Worst setup path", style="Section.TLabel").grid(
            row=2, column=0, sticky="w", padx=13, pady=(3, 3)
        )
        self.path_caption = ttk.Label(
            graph_tab,
            text="A path diagram is shown when the timing report contains a detailed setup path.",
            style="CardMuted.TLabel",
            wraplength=1060,
        )
        self.path_caption.grid(row=3, column=0, sticky="ew", padx=13, pady=(0, 3))
        path_canvas_host = ttk.Frame(graph_tab, style="Card.TFrame")
        path_canvas_host.grid(row=4, column=0, sticky="nsew", padx=10, pady=(0, 10))
        path_canvas_host.columnconfigure(0, weight=1)
        path_canvas_host.rowconfigure(0, weight=1)
        self.path_canvas = tk.Canvas(
            path_canvas_host,
            height=190,
            background=COLORS["surface"],
            highlightthickness=0,
        )
        self.path_canvas.grid(row=0, column=0, sticky="nsew")
        path_scroll = ttk.Scrollbar(path_canvas_host, orient="horizontal", command=self.path_canvas.xview)
        path_scroll.grid(row=1, column=0, sticky="ew")
        self.path_canvas.configure(xscrollcommand=path_scroll.set)
        self.path_canvas.bind("<Configure>", lambda _event: self._draw_path_graph())

        optimization_tab.columnconfigure(0, weight=1)
        optimization_tab.rowconfigure(2, weight=1)
        ttk.Label(optimization_tab, text="Optimization proposals", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", padx=14, pady=(13, 5)
        )
        self.optimization_source_label = ttk.Label(
            optimization_tab,
            text="No optimization plan has been returned.",
            style="CardMuted.TLabel",
            wraplength=1060,
        )
        self.optimization_source_label.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))
        optimization_text_host = ttk.Frame(optimization_tab, style="Card.TFrame")
        optimization_text_host.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))
        optimization_text_host.columnconfigure(0, weight=1)
        optimization_text_host.rowconfigure(0, weight=1)
        self.optimization_text = tk.Text(
            optimization_text_host,
            background=COLORS["surface"],
            foreground=COLORS["text"],
            relief="flat",
            wrap="word",
            font=("Segoe UI", 9),
            padx=14,
            pady=10,
            state="disabled",
        )
        self.optimization_text.grid(row=0, column=0, sticky="nsew")
        optimization_scroll = ttk.Scrollbar(
            optimization_text_host,
            orient="vertical",
            command=self.optimization_text.yview,
        )
        optimization_scroll.grid(row=0, column=1, sticky="ns")
        self.optimization_text.configure(yscrollcommand=optimization_scroll.set)

        files_header = ttk.Frame(files_tab, style="Card.TFrame", padding=(12, 10, 12, 5))
        files_header.pack(fill="x")
        ttk.Label(files_header, text="Generated artifacts", style="Section.TLabel").pack(side="left")
        self.open_output_button = ttk.Button(files_header, text="Open output folder", command=self.open_output_folder, state="disabled")
        self.open_output_button.pack(side="right")
        artifact_host = ttk.Frame(files_tab, style="Card.TFrame")
        artifact_host.pack(fill="both", expand=True, padx=12, pady=7)
        self.artifact_list = tk.Listbox(
            artifact_host,
            background=COLORS["surface"],
            foreground=COLORS["text"],
            selectbackground="#DDEAF1",
            selectforeground=COLORS["text"],
            relief="flat",
            highlightthickness=0,
            activestyle="none",
            font=("Segoe UI", 9),
        )
        self.artifact_list.pack(side="left", fill="both", expand=True)
        artifact_scroll = ttk.Scrollbar(artifact_host, orient="vertical", command=self.artifact_list.yview)
        artifact_scroll.pack(side="right", fill="y")
        self.artifact_list.configure(yscrollcommand=artifact_scroll.set)
        self.artifact_list.bind("<Double-Button-1>", lambda _event: self.open_selected_artifact())
        file_actions = ttk.Frame(files_tab, style="Card.TFrame", padding=(12, 3, 12, 10))
        file_actions.pack(fill="x")
        ttk.Button(file_actions, text="Open selected file", command=self.open_selected_artifact).pack(side="right")

    def _resize_main_window(self, event: tk.Event) -> None:
        self.main_canvas.itemconfigure(self._main_window, width=max(1, event.width))
        self._queue_main_scroll_update()

    def _sync_main_scrollregion(self, _event: tk.Event | None = None) -> None:
        self._queue_main_scroll_update()

    def _queue_main_scroll_update(self) -> None:
        if self._main_scroll_update_pending:
            return
        self._main_scroll_update_pending = True
        self.root.after_idle(self._update_main_scrollregion)

    def _update_main_scrollregion(self) -> None:
        self._main_scroll_update_pending = False
        try:
            width = max(1, self.main_canvas.winfo_width())
            viewport_height = max(1, self.main_canvas.winfo_height())
            # Width is the only forced dimension. Forcing the canvas window's
            # height from its own requested height creates a geometry feedback
            # loop when a Notebook tab changes its child layout.
            self.main_canvas.itemconfigure(self._main_window, width=width)
            bounds = self.main_canvas.bbox(self._main_window)
            content_height = max(
                viewport_height,
                bounds[3] if bounds else self.main.winfo_reqheight(),
            )
            self.main_canvas.configure(scrollregion=(0, 0, width, content_height))
        except tk.TclError:
            return

    @staticmethod
    def _is_descendant(widget: tk.Misc | None, parent: tk.Misc) -> bool:
        while widget is not None:
            if widget == parent:
                return True
            widget = getattr(widget, "master", None)
        return False

    def _on_main_mousewheel(self, event: tk.Event) -> str | None:
        try:
            pointer_widget = self.root.winfo_containing(event.x_root, event.y_root)
        except tk.TclError:
            return None
        if not self._is_descendant(pointer_widget, self.main):
            return None
        if isinstance(pointer_widget, (tk.Text, tk.Listbox, ttk.Treeview, ttk.Scrollbar)):
            return None

        if getattr(event, "num", None) == 4:
            steps = -1
        elif getattr(event, "num", None) == 5:
            steps = 1
        else:
            delta = int(getattr(event, "delta", 0))
            steps = -int(delta / 120)
            if steps == 0 and delta:
                steps = -1 if delta > 0 else 1
        if steps:
            self.main_canvas.yview_scroll(steps, "units")
            return "break"
        return None

    def _sidebar_label(self, text: str, style: str, parent: ttk.Frame, pady: tuple[int, int]) -> None:
        ttk.Label(parent, text=text, style=style).pack(anchor="w", pady=pady)

    def _card(self, parent: tk.Misc) -> ttk.Frame:
        return ttk.Frame(parent, style="Card.TFrame", padding=0, relief="solid", borderwidth=1)

    def _make_status_card(self, parent: ttk.Frame, column: int, key: str, title: str, value: str) -> None:
        card = self._card(parent)
        card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 5, 5 if column < 3 else 0))
        body = ttk.Frame(card, style="Card.TFrame", padding=(12, 9, 12, 9))
        body.pack(fill="both", expand=True)
        title_label = ttk.Label(body, text=title, style="CardMuted.TLabel")
        title_label.pack(anchor="w")
        value_label = ttk.Label(body, text=value, style="Card.TLabel", font=("Segoe UI Semibold", 9))
        value_label.pack(anchor="w", pady=(4, 0))
        self.status_cards[key] = {"value": value_label, "card": card}

    def _make_metric_card(self, parent: ttk.Frame, column: int, key: str, title: str) -> None:
        card = self._card(parent)
        card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 5, 5 if column < 2 else 0))
        body = ttk.Frame(card, style="Card.TFrame", padding=(13, 9, 13, 9))
        body.pack(fill="both", expand=True)
        title_label = ttk.Label(body, text=title, style="CardMuted.TLabel")
        title_label.pack(anchor="w")
        value = tk.Label(
            body,
            text="—",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            font=("Segoe UI Semibold", 16),
            anchor="w",
        )
        value.pack(anchor="w", pady=(4, 0))
        self.metric_labels[key] = value
        self.metric_titles[key] = title_label

    def _add_option(self, parent: ttk.Frame, column: int, label: str, variable: tk.StringVar, hint: str) -> None:
        frame = ttk.Frame(parent, style="Card.TFrame", padding=(0, 0, 12, 0))
        frame.grid(row=0, column=column, sticky="ew")
        ttk.Label(frame, text=label, style="CardMuted.TLabel").pack(anchor="w", pady=(0, 4))
        entry = ttk.Entry(frame, textvariable=variable)
        entry.pack(fill="x")
        if hint:
            ttk.Label(frame, text=hint, style="CardMuted.TLabel").pack(anchor="w", pady=(3, 0))
        self.rtl_entries.append(entry)

    def _set_input_mode(self) -> None:
        is_rtl = self.input_mode.get() != "Timing report"
        self.rtl_options.grid() if is_rtl else self.rtl_options.grid_remove()
        self.sdc_row.grid() if is_rtl else self.sdc_row.grid_remove()
        self.advanced_toggle.grid() if is_rtl else self.advanced_toggle.grid_remove()
        if is_rtl and self.advanced_visible:
            self.advanced_options.grid()
        else:
            self.advanced_options.grid_remove()
        self.ai_toggle.configure(state="normal")
        self.folder_button.configure(state="normal" if is_rtl else "disabled")
        self.fail_sample_button.configure(state="normal" if is_rtl else "disabled")
        self.path_entry.configure(state="normal")
        self.input_label.configure(text="RTL source directory or file" if is_rtl else "Timing report")
        self.browse_button.configure(text="Browse file")
        self.folder_button.configure(text="Browse source folder")
        self.run_button.configure(text="Run RTL to GDSII" if is_rtl else "Analyze timing report")
        self._update_run_button()
        self._queue_main_scroll_update()

    def browse_input(self) -> None:
        if self.input_mode.get() != "Timing report":
            filetypes = [("RTL source", "*.sv *.v"), ("SystemVerilog", "*.sv"), ("Verilog", "*.v"), ("All files", "*.*")]
            initial = self.project_root or (PROJECT_ROOT / "examples" / "rtl")
        else:
            filetypes = [("Timing reports", "*.rpt *.txt"), ("Vivado reports", "*.rpt"), ("Text files", "*.txt"), ("All files", "*.*")]
            initial = self.project_root or (PROJECT_ROOT / "examples" / "reports")
        chosen = filedialog.askopenfilename(parent=self.root, initialdir=str(initial), filetypes=filetypes)
        if chosen:
            self.input_path.set(chosen)
            if self.input_mode.get() != "Timing report":
                self._source_selection_explicit = True

    def browse_folder(self) -> None:
        current = Path(self.input_path.get()).expanduser() if self.input_path.get().strip() else None
        initial = current if current and current.is_dir() else (self.project_root or (PROJECT_ROOT / "examples" / "rtl"))
        chosen = filedialog.askdirectory(parent=self.root, initialdir=str(initial))
        if chosen:
            self.input_path.set(chosen)
            self._source_selection_explicit = True

    def browse_project(self) -> None:
        initial = self.project_root or PROJECT_ROOT
        chosen = filedialog.askdirectory(parent=self.root, initialdir=str(initial), title="Open RTL project")
        if chosen:
            self.open_project(chosen)

    def open_project(self, folder: str | Path) -> None:
        try:
            root = Path(folder).expanduser().resolve(strict=True)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Could not open the project folder:\n{exc}", parent=self.root)
            return
        if not root.is_dir():
            messagebox.showerror(APP_NAME, "Choose a project directory.", parent=self.root)
            return

        self.project_root = root
        self.project_name_label.configure(text=root.name or str(root))
        self.project_path_label.configure(text=str(root))
        self.input_mode.set("RTL to GDSII")
        self._set_input_mode()
        self.input_path.set(str(root))
        self._source_selection_explicit = False
        self.sdc_path.set("")
        self._project_sdc_count = 0
        self._project_rtl_dirs = []
        self._project_scan_incomplete = False
        self.top_module.set("")
        self._set_run_status("Project opened", "neutral")
        self.refresh_project_tree()

    def refresh_project_tree(self) -> None:
        if self.project_root is None:
            return
        self._tree_revision += 1
        revision = self._tree_revision
        root = self.project_root
        self._project_scanning = True
        self._update_run_button()
        self.project_tree.delete(*self.project_tree.get_children(""))
        self._tree_paths = {"workspace": root}
        self.project_tree.insert("", "end", iid="workspace", text=root.name or str(root), open=True)
        threading.Thread(
            target=self._scan_project_tree,
            args=(root, revision),
            daemon=True,
        ).start()

    def _scan_project_tree(self, root: Path, revision: int) -> None:
        ignored = {
            ".git", ".venv", "venv", "node_modules", "build", "dist", "runs",
            "__pycache__", ".cache", "benchmark_cache", "openroad-flow-scripts",
            "open_pdks", "gli_flow_runs",
        }
        visible_suffixes = {
            ".sv", ".svh", ".v", ".vh", ".h", ".hpp", ".c", ".sdc", ".tcl", ".mk",
            ".py", ".json", ".yaml", ".yml", ".md", ".sh", ".csv", ".xml", ".toml",
            ".ini", ".bat", ".ps1", ".vhd", ".vhdl", ".lib", ".lef", ".gds", ".def",
            ".odb", ".rpt", ".txt", ".log", ".upf",
        }
        items: list[dict[str, Any]] = []
        rtl_directories: set[str] = set()
        sdc_files: set[str] = set()
        max_items = 1800
        max_depth = 5
        max_scanned_directories = 12000
        truncated = False
        scan_incomplete = False
        scanned_directories = 0
        try:
            for current_text, directories, filenames in os.walk(root, followlinks=False):
                scanned_directories += 1
                if scanned_directories > max_scanned_directories:
                    scan_incomplete = True
                    break
                current = Path(current_text)
                relative = current.relative_to(root)
                depth = len(relative.parts)
                eligible_directories = [
                    name for name in directories
                    if name.lower() not in ignored
                    and not name.startswith(".")
                    and not (current / name).is_symlink()
                ]
                if depth >= max_depth and eligible_directories:
                    scan_incomplete = True
                directories[:] = sorted(
                    eligible_directories if depth < max_depth else [],
                    key=str.lower,
                )
                filenames.sort(key=str.lower)
                if any(Path(name).suffix.lower() in {".sv", ".v"} for name in filenames):
                    rtl_directories.add(str(relative) if str(relative) != "." else ".")
                for name in filenames:
                    path = current / name
                    suffix = path.suffix.lower()
                    if suffix == ".sdc":
                        sdc_files.add(str(path.resolve()))
                    if suffix in visible_suffixes:
                        if len(items) < max_items:
                            items.append({"path": str(path.relative_to(root)), "directory": False})
                        else:
                            truncated = True
                for name in directories:
                    if len(items) < max_items:
                        path = current / name
                        items.append({"path": str(path.relative_to(root)), "directory": True})
                    else:
                        truncated = True
        except OSError as exc:
            self.events.put({
                "event": "project_tree_error",
                "root": str(root),
                "revision": revision,
                "message": str(exc),
            })
            return
        self.events.put({
            "event": "project_tree",
            "root": str(root),
            "revision": revision,
            "items": items,
            "rtl_dirs": self._top_level_rtl_directories(rtl_directories),
            "sdc_files": sorted(sdc_files, key=str.lower),
            "truncated": truncated,
            "scan_incomplete": scan_incomplete,
        })

    @staticmethod
    def _top_level_rtl_directories(directories: set[str]) -> list[str]:
        has_root_sources = "." in directories
        ordered = sorted(
            (item for item in directories if item != "."),
            key=lambda item: (len(Path(item).parts), item.lower()),
        )
        selected: list[str] = []
        for candidate in ordered:
            path = Path(candidate)
            if any(path.is_relative_to(Path(parent)) for parent in selected):
                continue
            selected.append(candidate)
        return (["."] if has_root_sources else []) + selected

    def _apply_project_tree(self, event: dict[str, Any]) -> None:
        if event.get("revision") != self._tree_revision:
            return
        if self.project_root is None or Path(str(event.get("root", ""))) != self.project_root:
            return
        self._project_scanning = False
        self._project_rtl_dirs = [str(item) for item in event.get("rtl_dirs", [])]
        self._project_scan_incomplete = bool(event.get("scan_incomplete"))
        path_to_iid = {".": "workspace"}
        self._tree_paths = {"workspace": self.project_root}
        for index, item in enumerate(event.get("items", []), start=1):
            relative = Path(str(item.get("path", "")))
            parent_relative = str(relative.parent) if str(relative.parent) != "." else "."
            parent_iid = path_to_iid.get(parent_relative)
            if parent_iid is None:
                continue
            iid = f"project-item-{index}"
            target = self.project_root / relative
            self.project_tree.insert(
                parent_iid,
                "end",
                iid=iid,
                text=relative.name,
                open=False,
            )
            self._tree_paths[iid] = target
            path_to_iid[str(relative)] = iid
        sdc_candidates = [Path(str(item)) for item in event.get("sdc_files", [])]
        if (
            not self._project_scan_incomplete
            and not self.sdc_path.get().strip()
            and len(sdc_candidates) == 1
        ):
            self.select_sdc(sdc_candidates[0])
        self._project_sdc_count = len(sdc_candidates)
        if self._project_scan_incomplete and not self.sdc_path.get().strip():
            self._project_sdc_count = max(1, self._project_sdc_count)
            self._append_log("Project explorer scan is incomplete. Choose an RTL folder and select the timing constraints explicitly.")
        if len(sdc_candidates) > 1 and not self.sdc_path.get().strip():
            self._append_log(
                f"Project contains {len(sdc_candidates)} SDC files. Select the intended constraints file before running RTL-to-GDSII."
            )
        selected_source = Path(self.input_path.get()).expanduser() if self.input_path.get().strip() else None
        if selected_source and selected_source.resolve() == self.project_root:
            if (
                not self._project_scan_incomplete
                and len(self._project_rtl_dirs) == 1
                and self._project_rtl_dirs[0] != "."
            ):
                selected_source = self.project_root / self._project_rtl_dirs[0]
                self.input_path.set(str(selected_source))
                self._append_log(f"Detected RTL source directory: {selected_source}")
            elif len(self._project_rtl_dirs) > 1:
                self._append_log(
                    f"RTL sources appear in {len(self._project_rtl_dirs)} directories. Select the intended RTL-only folder before running."
                )
        self._update_run_button()
        count = len(event.get("items", []))
        suffix = "; display limit reached" if event.get("truncated") else ""
        self._append_log(f"Project explorer loaded {count} relevant files and folders{suffix}.")

    def _on_project_tree_select(self, _event: Any = None) -> None:
        selection = self.project_tree.selection()
        if not selection:
            return
        path = self._tree_paths.get(selection[0])
        if path is None or path.is_dir():
            return
        suffix = path.suffix.lower()
        if suffix in {".sv", ".v"}:
            self.input_mode.set("RTL to GDSII")
            self._set_input_mode()
            self.input_path.set(str(path))
            self._source_selection_explicit = True
        elif suffix == ".sdc":
            self.select_sdc(path)
        elif suffix in {".rpt", ".txt"}:
            self.input_mode.set("Timing report")
            self._set_input_mode()
            self.input_path.set(str(path))

    def set_selected_as_rtl(self) -> None:
        selection = self.project_tree.selection()
        if not selection:
            messagebox.showinfo(APP_NAME, "Select a project folder or RTL file in the explorer first.", parent=self.root)
            return
        path = self._tree_paths.get(selection[0])
        if path is None:
            return
        source = path if path.is_dir() else path.parent
        self.input_mode.set("RTL to GDSII")
        self._set_input_mode()
        self.input_path.set(str(source))
        self._source_selection_explicit = True

    def open_selected_in_monaco(self) -> None:
        if self.project_root is None:
            messagebox.showinfo(APP_NAME, "Open a project before opening files in Monaco.", parent=self.root)
            return

        selection = self.project_tree.selection()
        selected_path = self._tree_paths.get(selection[0]) if selection else None
        if selected_path is None or selected_path.is_dir():
            selected = filedialog.askopenfilename(
                parent=self.root,
                initialdir=str(selected_path if selected_path and selected_path.is_dir() else self.project_root),
                title="Open project text file in Monaco",
                filetypes=[
                    ("Project text and source", "*.sv *.svh *.v *.vh *.sdc *.tcl *.rpt *.txt *.log *.py *.json *.yaml *.yml *.md *.sh *.csv *.xml *.toml *.ini *.bat *.ps1 *.vhd *.vhdl *.c *.h *.hpp *.mk"),
                    ("All files", "*.*"),
                ],
            )
            if not selected:
                return
            selected_path = Path(selected)

        try:
            url = self._monaco_editor.url_for_file(selected_path, self.project_root)
            launch_monaco_url(url)
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror(APP_NAME, f"Could not open this file in Monaco:\n{exc}", parent=self.root)

    def browse_sdc(self) -> None:
        chosen = filedialog.askopenfilename(
            parent=self.root,
            initialdir=str(self.project_root or PROJECT_ROOT),
            title="Select timing constraints",
            filetypes=[("Synopsys Design Constraints", "*.sdc"), ("All files", "*.*")],
        )
        if chosen:
            self.select_sdc(Path(chosen))

    def select_sdc(self, path: Path) -> None:
        self.sdc_path.set(str(path))
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        active = re.sub(r"(?m)(?<!\\)#.*$", "", source)
        clock_command = re.search(r"(?im)^\s*create_clock\b([^\n]*)", active)
        if clock_command:
            command = clock_command.group(1)
            period_match = re.search(
                r"-period\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)",
                command,
                re.IGNORECASE,
            )
            if period_match:
                time_unit = re.search(r"(?im)^\s*set_units\b[^\n]*?-time\s+([^\s]+)", active)
                unit_text = time_unit.group(1).strip("{}\"'").lower() if time_unit else "ns"
                unit_scales = {"s": 1e9, "ms": 1e6, "us": 1e3, "ns": 1.0, "ps": 1e-3, "fs": 1e-6}
                unit_match = re.fullmatch(r"(?:1)?(s|ms|us|ns|ps|fs)", unit_text)
                scale = unit_scales.get(unit_match.group(1)) if unit_match else None
                if scale is not None:
                    period_ns = float(period_match.group(1)) * scale
                    if math.isfinite(period_ns) and period_ns > 0:
                        self.clock_period.set(f"{period_ns:g}")
            port_match = re.search(
                r"\[\s*get_ports\s+\{?([A-Za-z_][A-Za-z0-9_./]*)",
                command,
                re.IGNORECASE,
            )
            if port_match:
                self.clock_port.set(port_match.group(1))

    def toggle_advanced_options(self) -> None:
        self.advanced_visible = not self.advanced_visible
        if self.advanced_visible:
            self.advanced_options.grid()
            self.advanced_toggle.configure(text="Hide advanced physical options")
        else:
            self.advanced_options.grid_remove()
            self.advanced_toggle.configure(text="Show advanced physical options")
        self._queue_main_scroll_update()

    def configure_llm(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Configure LLM provider")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.configure(background=COLORS["app"])
        dialog.geometry("620x300")

        body = ttk.Frame(dialog, style="App.TFrame", padding=20)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        ttk.Label(body, text="LLM provider settings", style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 9)
        )
        ttk.Label(
            body,
            text="Choose the provider and enter its API key. The key is saved locally in this project's .env file.",
            style="Muted.TLabel",
            wraplength=560,
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 14))

        provider_names = {
            "Google Gemini": ("gemini", "GEMINI_API_KEY"),
            "AICredits.in": ("aicredits", "AICREDITS_API_KEY"),
        }
        current_provider = str(self._probe.get("llm_provider", "")).lower()
        initial_provider = "AICredits.in" if "aicredits" in current_provider else "Google Gemini"
        provider_var = tk.StringVar(value=initial_provider)
        ttk.Label(body, text="Provider", style="Muted.TLabel").grid(row=2, column=0, sticky="w", pady=5)
        provider_combo = ttk.Combobox(
            body,
            textvariable=provider_var,
            values=tuple(provider_names),
            state="readonly",
            width=28,
        )
        provider_combo.grid(row=2, column=1, sticky="w", pady=5)

        key_var = tk.StringVar()
        ttk.Label(body, text="API key", style="Muted.TLabel").grid(row=3, column=0, sticky="w", pady=5)
        key_entry = ttk.Entry(body, textvariable=key_var, show="*", width=58)
        key_entry.grid(row=3, column=1, sticky="ew", pady=5)
        ttk.Label(
            body,
            text="The .env file is plain text and ignored by source control. Provider connectivity is confirmed only after a request completes.",
            style="Muted.TLabel",
            wraplength=560,
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(9, 12))

        actions = ttk.Frame(body, style="App.TFrame")
        actions.grid(row=5, column=0, columnspan=2, sticky="e")

        def save_key() -> None:
            secret = key_var.get().strip()
            if not secret or any(character in secret for character in "\r\n\0"):
                messagebox.showerror(
                    APP_NAME,
                    "Enter a non-empty API key on one line.",
                    parent=dialog,
                )
                return
            provider, env_name = provider_names[provider_var.get()]
            try:
                self._save_llm_configuration(provider, env_name, secret)
            except OSError as exc:
                messagebox.showerror(
                    APP_NAME,
                    f"Could not save the LLM configuration:\n{exc}",
                    parent=dialog,
                )
                return
            key_var.set("")
            dialog.destroy()
            self.llm_status_label.configure(
                text="Key saved locally. Refreshing WSL configuration; the next LLM request will validate the provider.",
            )
            self.refresh_backend_status()

        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(actions, text="Save key", style="Primary.TButton", command=save_key).pack(side="right")
        dialog.bind("<Return>", lambda _event: save_key())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()
        key_entry.focus_set()

    @staticmethod
    def _save_llm_configuration(provider: str, env_name: str, api_key: str) -> None:
        env_path = PROJECT_ROOT / ".env"
        managed_values = {
            "GLI_LLM_PROVIDER": provider,
            env_name: api_key,
        }
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
        except OSError:
            raise

        output: list[str] = []
        written: set[str] = set()
        for line in lines:
            match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            name = match.group(1) if match else ""
            if name in managed_values:
                if name not in written:
                    output.append(f"{name}={managed_values[name]}")
                    written.add(name)
            else:
                output.append(line)
        for name, value in managed_values.items():
            if name not in written:
                output.append(f"{name}={value}")

        temp_path = env_path.with_name(".env.gli-tmp")
        try:
            temp_path.write_text("\n".join(output) + "\n", encoding="utf-8")
            os.replace(temp_path, env_path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def load_sample(self) -> None:
        if self.input_mode.get() != "Timing report":
            self._load_closure_scenario("pass", "demo_counter")
            return
        else:
            sample = PROJECT_ROOT / "examples" / "reports" / "timing_critical.rpt"
        if sample.is_file():
            self.input_path.set(str(sample))

    def load_timing_fail_sample(self) -> None:
        self._load_closure_scenario("fail", "timing_fail_chain")

    def _load_closure_scenario(self, scenario: str, top_module: str) -> None:
        scenario_root = PROJECT_ROOT / "examples" / "closure_scenarios" / scenario
        source_dir = scenario_root / "rtl"
        sdc_path = scenario_root / "constraints" / "timing.sdc"
        source_files = list(source_dir.glob("*.sv")) + list(source_dir.glob("*.v"))
        if not source_files or not sdc_path.is_file():
            messagebox.showerror(
                APP_NAME,
                f"The {scenario} example is incomplete. Its RTL or SDC file is missing.",
                parent=self.root,
            )
            return
        self.open_project(scenario_root)
        self.input_path.set(str(source_dir))
        self.sdc_path.set(str(sdc_path))
        self.top_module.set(top_module)
        self._source_selection_explicit = True
        self.clock_port.set("clk")
        self.select_sdc(sdc_path)
        self._append_log(f"Loaded {scenario} timing-closure example: {scenario_root}")

    def refresh_backend_status(self) -> None:
        if self._job_running:
            return
        self._probe = {}
        self.refresh_button.configure(state="disabled")
        self.setup_button.configure(state="disabled")
        self._set_status("wsl", "Checking WSL", "neutral")
        self._set_status("python", "Checking dependencies", "neutral")
        self._set_status("physical", "Checking tools", "neutral")
        self._set_status("ai", "Checking configuration", "neutral")
        self.llm_status_label.configure(text="Checking the WSL project configuration…")
        self.backend_note.configure(
            text="Checking WSL Python, OpenROAD, Yosys, ORFS, and platform readiness…",
            foreground=COLORS["muted"],
        )
        self._update_run_button()
        threading.Thread(target=self._probe_worker, daemon=True).start()

    def _probe_worker(self) -> None:
        wsl = self._wsl or _wsl_executable()
        if not wsl:
            self.events.put({"event": "probe_error", "message": "WSL was not found. Install or enable Windows Subsystem for Linux, then refresh status."})
            return
        try:
            linux_root = _run_wsl_path(wsl, PROJECT_ROOT)
            self.events.put({"event": "wsl_root", "path": linux_root, "wsl": wsl})
            command = _wsl_command(wsl, linux_root, "python3", "-u", "src/gui/wsl_bridge.py", "probe")
            return_code = self._stream_process(command, "probe")
            if return_code != 0:
                self.events.put({
                    "event": "probe_error",
                    "message": f"WSL preflight command exited with code {return_code}. Check that Python 3 is installed in WSL.",
                })
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
            self.events.put({"event": "probe_error", "message": f"WSL preflight failed: {exc}"})

    def _stream_process(self, command: list[str], job_kind: str) -> int:
        try:
            process = subprocess.Popen(
                command,
                cwd=PROJECT_ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.events.put({"event": "job_error", "job_kind": job_kind, "message": f"Could not start WSL: {exc}"})
            return 1

        if process.stdout is not None:
            for line in process.stdout:
                stripped = line.rstrip("\r\n")
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError:
                    payload = {"event": "log", "text": stripped}
                payload["job_kind"] = job_kind
                self.events.put(payload)
        code = process.wait()
        self.events.put({"event": "process_exit", "job_kind": job_kind, "returncode": code})
        return code

    def _job_worker(self, command: str, args: list[str], job_kind: str) -> None:
        try:
            assert self._wsl and self._linux_root
            full_command = _wsl_command(self._wsl, self._linux_root, "python3", "-u", "src/gui/wsl_bridge.py", command, *args)
            self._stream_process(full_command, job_kind)
        except (OSError, subprocess.TimeoutExpired, RuntimeError, AssertionError) as exc:
            self.events.put({"event": "job_error", "job_kind": job_kind, "message": str(exc)})

    def _poll_events(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(event)
        self.root.after(100, self._poll_events)

    def _handle_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        job_kind = event.get("job_kind")
        if kind == "project_tree":
            self._apply_project_tree(event)
        elif kind == "project_tree_error":
            if event.get("revision") == self._tree_revision:
                self._project_scanning = False
                self._update_run_button()
                self._append_log(f"WARNING: Could not refresh project explorer: {event.get('message', '')}")
        elif kind == "wsl_root":
            self._linux_root = str(event.get("path", ""))
            self._wsl = str(event.get("wsl", self._wsl or ""))
            self._set_status("wsl", "WSL available", "positive")
            self.iteration_history_button.configure(state="normal")
            if not self._history_loaded:
                self.load_iteration_history()
        elif kind == "probe":
            self._probe = event
            self.refresh_button.configure(state="normal")
            self._set_status("wsl", "WSL available", "positive")
            if event.get("python_ready"):
                label = f"Ready · Python {event.get('python_version', '')}"
                self._set_status("python", label, "positive")
            else:
                missing = event.get("missing_modules") or []
                label = "Setup required"
                if missing:
                    label = f"Missing {', '.join(missing[:3])}"
                self._set_status("python", label, "warning")
            if event.get("physical_ready"):
                self._set_status("physical", "OpenROAD flow ready", "positive")
            else:
                missing = event.get("physical_missing") or []
                reason = "Missing: " + ", ".join(missing[:3]) if missing else "Physical flow not ready"
                self._set_status("physical", reason, "warning")
            provider = str(event.get("llm_provider", "No provider configured"))
            if event.get("llm_configured"):
                self._set_status("ai", f"{provider} key found", "positive")
                self.llm_status_label.configure(
                    text=(
                        f"{provider} key found in WSL configuration. The provider is not validated "
                        "until an LLM request completes."
                    )
                )
            else:
                self._set_status("ai", "API key required", "warning")
                self.llm_status_label.configure(
                    text=(
                        "No usable LLM key is configured. Configure a provider to enable model-generated "
                        "proposals; runs without it use deterministic analysis."
                    )
                )
            dependencies_ready = bool(event.get("python_ready"))
            setup_needed = not dependencies_ready
            self.setup_button.configure(state="normal" if setup_needed else "disabled")
            self._update_run_button()
            python_missing = event.get("missing_modules") or []
            physical_missing = event.get("physical_missing") or []
            if not dependencies_ready:
                missing_text = ", ".join(str(item) for item in python_missing) or "required Python packages"
                note = (
                    f"Python backend is missing {missing_text}. Select Set up WSL dependencies, then refresh status. "
                    "RTL-to-GDSII and timing-report analysis stay disabled until Python is ready."
                )
                tone = "warning"
            elif not event.get("physical_ready"):
                missing_text = ", ".join(str(item) for item in physical_missing) or "native physical-design tools"
                note = (
                    f"Python is ready, but RTL-to-GDSII is unavailable: {missing_text}. "
                    "Install or configure the missing WSL tools, then refresh status. Timing-report analysis remains available."
                )
                tone = "warning"
            else:
                note = (
                    "WSL Python, OpenROAD, Yosys, ORFS, and platform libraries are ready. "
                    "Physical timing is evaluated against the selected SDC."
                )
                tone = "muted"
            self.backend_note.configure(text=note, foreground=COLORS[tone])
            if self._wsl and self._linux_root and not self._history_loaded:
                self.load_iteration_history()
        elif kind == "probe_error":
            self._probe = {}
            self._wsl = None
            self._linux_root = None
            self.refresh_button.configure(state="normal")
            self._set_status("wsl", "Unavailable", "negative")
            self._set_status("python", "Not checked", "neutral")
            self._set_status("physical", "Not checked", "neutral")
            self._set_status("ai", "Not checked", "neutral")
            self.llm_status_label.configure(
                text="LLM status is unknown until WSL is available. Configure a key here; it will be read by the WSL backend."
            )
            self.setup_button.configure(state="disabled")
            self.iteration_history_button.configure(state="disabled")
            self.backend_note.configure(
                text=(
                    f"WSL preflight failed: {event.get('message', 'WSL is unavailable')}. "
                    "Resolve the WSL issue and refresh status before running."
                ),
                foreground=COLORS["negative"],
            )
            self._update_run_button()
            self._set_run_status(str(event.get("message", "WSL preflight failed")), "negative")
        elif kind == "started":
            self._bridge_pid = int(event.get("pid") or 0) or None
            if self._cancel_when_started and self._bridge_pid:
                self._signal_bridge(self._bridge_pid)
        elif kind == "log":
            self._append_log(str(event.get("text", "")))
        elif kind == "error":
            message = str(event.get("message", "Backend error"))
            self._append_log(f"ERROR: {message}")
            if job_kind in {"run", "setup"}:
                self._set_run_status(message, "negative")
        elif kind == "warning":
            self._append_log(f"WARNING: {event.get('message', '')}")
        elif kind == "summary":
            self._summary = event.get("summary") or {}
            self._summary_path = str(event.get("summary_path", ""))
            self._artifacts = event.get("artifacts") or []
            self._timing_report_text = str(event.get("timing_report_text", ""))
            self._timing_report_path = str(event.get("timing_report_path", ""))
            self._render_summary()
        elif kind == "comparison_history":
            self._history_loading = False
            self._history_loaded = True
            self._comparison_runs = [
                run for run in event.get("runs", []) if isinstance(run, dict)
            ]
            self._populate_iteration_run_selectors()
            self.iteration_history_button.configure(state="normal" if self._wsl else "disabled")
            self._update_run_button()
        elif kind == "process_exit":
            returncode = int(event.get("returncode", 1))
            if job_kind == "history" and returncode != 0 and self._history_loading:
                self._history_loading = False
                self.iteration_history_button.configure(state="normal" if self._wsl else "disabled")
                self.iteration_comparison_status.configure(
                    text="Could not load saved run summaries. Check WSL access, then refresh saved runs."
                )
                self._update_run_button()
            self._finish_job(job_kind, returncode)
            if job_kind == "run" and returncode == 0:
                self.load_iteration_history(force=True)
        elif kind == "job_error":
            self._append_log(f"ERROR: {event.get('message', 'Backend command failed')}")
            if job_kind == "history":
                self._history_loading = False
                self.iteration_history_button.configure(state="normal" if self._wsl else "disabled")
                self.iteration_comparison_status.configure(
                    text="Could not load saved run summaries. Check WSL access, then refresh saved runs."
                )
                self._update_run_button()
            self._finish_job(job_kind, 1)

    def load_iteration_history(self, force: bool = False) -> None:
        if self._history_loading or (self._history_loaded and not force):
            return
        if not self._wsl or not self._linux_root:
            self.iteration_comparison_status.configure(
                text="WSL is unavailable. Refresh backend status before loading saved physical runs."
            )
            return
        self._history_loading = True
        self.iteration_history_button.configure(state="disabled")
        self.iteration_comparison_status.configure(text="Loading saved measured physical runs from the project…")
        self._update_run_button()
        threading.Thread(
            target=self._job_worker,
            args=("history", [], "history"),
            daemon=True,
        ).start()

    def _populate_iteration_run_selectors(self) -> None:
        labels = [str(run.get("label") or f"Saved run {index + 1}") for index, run in enumerate(self._comparison_runs)]
        for side, combo in self.comparison_run_combos.items():
            combo.configure(values=labels)
            if labels:
                selected = 1 if side == "reference" and len(labels) > 1 else 0
                combo.current(selected)
            else:
                combo.set("")
            self._populate_comparison_iteration_selector(side)
        self._render_iteration_comparison()

    def _on_comparison_run_selected(self, side: str) -> None:
        self._populate_comparison_iteration_selector(side)
        self._render_iteration_comparison()

    def _populate_comparison_iteration_selector(self, side: str) -> None:
        run_combo = self.comparison_run_combos.get(side)
        iteration_combo = self.comparison_iteration_combos.get(side)
        if run_combo is None or iteration_combo is None:
            return
        run_index = run_combo.current()
        if not 0 <= run_index < len(self._comparison_runs):
            iteration_combo.configure(values=())
            iteration_combo.set("")
            return
        trajectory = self._comparison_runs[run_index].get("trajectory")
        trajectory = trajectory if isinstance(trajectory, list) else []
        labels = []
        for item in trajectory:
            if not isinstance(item, dict):
                continue
            iteration = item.get("iteration")
            wns = item.get("wns_ns")
            status = "MET" if item.get("timing_met") is True else "NOT MET" if item.get("timing_met") is False else "STATUS UNKNOWN"
            wns_text = f"{float(wns):+.3f} ns" if isinstance(wns, (int, float)) and math.isfinite(float(wns)) else "WNS unavailable"
            labels.append(f"Iteration {iteration} · {wns_text} · {status}")
        iteration_combo.configure(values=labels)
        if labels:
            iteration_index = 0 if side == "reference" else len(labels) - 1
            iteration_combo.current(iteration_index)
        else:
            iteration_combo.set("")

    def _render_iteration_comparison(self) -> None:
        table = getattr(self, "iteration_comparison_table", None)
        if table is None:
            return
        for item in table.get_children():
            table.delete(item)
        if not self._comparison_runs:
            self.iteration_comparison_status.configure(
                text="No saved physical PnR summaries are available. Complete a physical run, then compare selected iterations or run limits here."
            )
            return

        selected: dict[str, tuple[dict[str, Any], dict[str, Any]] | None] = {}
        for side in ("reference", "compared"):
            run_index = self.comparison_run_combos[side].current()
            run = self._comparison_runs[run_index] if 0 <= run_index < len(self._comparison_runs) else None
            if run is None:
                selected[side] = None
                continue
            trajectory = run.get("trajectory")
            trajectory = trajectory if isinstance(trajectory, list) else []
            iteration_index = self.comparison_iteration_combos[side].current()
            record = trajectory[iteration_index] if 0 <= iteration_index < len(trajectory) else None
            selected[side] = (run, record) if isinstance(record, dict) else None

        reference = selected.get("reference")
        compared = selected.get("compared")
        if reference is None or compared is None:
            self.iteration_comparison_status.configure(
                text="Choose a saved run and a measured iteration on each side to populate the comparison."
            )
            return
        reference_run, reference_record = reference
        compared_run, compared_record = compared
        rows = _iteration_comparison_rows(
            reference_run, reference_record, compared_run, compared_record
        )
        for row in rows:
            table.insert("", "end", values=row)

        warnings: list[str] = []
        if reference_run.get("design") != compared_run.get("design"):
            warnings.append("design names differ")
        left_rtl = reference_run.get("rtl_signature")
        right_rtl = compared_run.get("rtl_signature")
        if left_rtl and right_rtl and left_rtl != right_rtl:
            warnings.append("RTL inputs differ")
        left_sdc = reference_run.get("sdc_signature")
        right_sdc = compared_run.get("sdc_signature")
        if left_sdc and right_sdc and left_sdc != right_sdc:
            warnings.append("SDC contents differ")
        left_clock = reference_run.get("clock_period_ns")
        right_clock = compared_run.get("clock_period_ns")
        if (
            isinstance(left_clock, (int, float))
            and isinstance(right_clock, (int, float))
            and not math.isclose(float(left_clock), float(right_clock), rel_tol=1e-6, abs_tol=1e-9)
        ):
            warnings.append("CLI clock hints differ")
        if reference_run.get("physical_constraint_source") != compared_run.get("physical_constraint_source"):
            warnings.append("physical constraint sources differ")
        status = (
            f"Reference: {reference_run.get('label', 'run')}  |  "
            f"Compared: {compared_run.get('label', 'run')}"
        )
        if warnings:
            status += "  |  Comparison conditions differ: " + ", ".join(warnings) + ". Interpret deltas with care."
        else:
            status += "  |  Design inputs and timing conditions match or are not fully recorded."
        self.iteration_comparison_status.configure(text=status)

    def _set_status(self, key: str, text: str, tone: str) -> None:
        card = self.status_cards.get(key)
        if not card:
            return
        color = {
            "positive": COLORS["positive"],
            "warning": COLORS["warning"],
            "negative": COLORS["negative"],
            "neutral": COLORS["muted"],
        }.get(tone, COLORS["muted"])
        card["value"].configure(text=text, foreground=color)

    def _update_run_button(self) -> None:
        is_report = self.input_mode.get() == "Timing report"
        backend_ready = bool(self._probe.get("python_ready")) and (
            is_report or bool(self._probe.get("physical_ready"))
        )
        ready = backend_ready and bool(self._wsl and self._linux_root)
        self.run_button.configure(
            state=(
                "normal"
                if ready
                and not self._job_running
                and not self._project_scanning
                and not getattr(self, "_history_loading", False)
                else "disabled"
            )
        )

    def _set_run_status(self, text: str, tone: str = "neutral") -> None:
        color = {
            "positive": COLORS["positive"],
            "warning": COLORS["warning"],
            "negative": COLORS["negative"],
            "neutral": COLORS["muted"],
        }.get(tone, COLORS["muted"])
        self.run_status.configure(text=text, foreground=color)

    def _validate_run(self) -> tuple[str, list[str]] | None:
        raw_path = self.input_path.get().strip().strip('"')
        if self._project_scanning:
            messagebox.showinfo(APP_NAME, "Wait for the project scan to finish so its RTL and SDC files can be identified.", parent=self.root)
            return None
        if not raw_path:
            messagebox.showerror(APP_NAME, "Select an RTL source or timing report before starting the run.", parent=self.root)
            return None
        try:
            path = Path(raw_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            messagebox.showerror(APP_NAME, f"Input path does not exist or cannot be resolved:\n{exc}", parent=self.root)
            return None
        self.input_path.set(str(path))

        if self.ai_enabled.get() and not self._probe.get("llm_configured"):
            messagebox.showerror(
                APP_NAME,
                "LLM suggestions are enabled, but the selected provider has no API key in the WSL configuration. Configure a provider or turn off LLM suggestions to use deterministic analysis.",
                parent=self.root,
            )
            return None

        if self.input_mode.get() == "Timing report":
            if path.is_dir():
                report_files = sorted(
                    [*path.glob("*.rpt"), *path.glob("*.txt")],
                    key=lambda report: (report.name.casefold(), report.suffix.lower()),
                )
                if not report_files:
                    messagebox.showerror(APP_NAME, "The selected folder contains no .rpt or .txt reports.", parent=self.root)
                    return None
                # Pass the selected file itself to the CLI. The CLI otherwise
                # scans the directory independently and could choose a
                # different report on WSL.
                path = report_files[0].resolve(strict=True)
                self.input_path.set(str(path))
                messagebox.showinfo(
                    APP_NAME,
                    f"Using the first report in the folder: {path.name}",
                    parent=self.root,
                )
            elif path.suffix.lower() not in {".rpt", ".txt"}:
                messagebox.showerror(APP_NAME, "Timing report inputs must use .rpt or .txt extensions.", parent=self.root)
                return None
            return "report", [] if self.ai_enabled.get() else ["--no-ai"]

        if path.is_file() and path.suffix.lower() not in {".sv", ".v"}:
            messagebox.showerror(APP_NAME, "RTL inputs must use .sv or .v extensions.", parent=self.root)
            return None
        if path.is_file() and not re.fullmatch(r"[A-Za-z0-9_.+-]+", path.name):
            messagebox.showerror(
                APP_NAME,
                "RTL filenames may contain only letters, numbers, dot, underscore, plus, and hyphen so Yosys and ORFS can stage them safely.",
                parent=self.root,
            )
            return None
        if path.is_dir():
            ignored = {".git", ".venv", "venv", "node_modules", "build", "dist", "runs", ".cache", "gli_flow_runs"}
            has_rtl = False
            seen_rtl_names: set[str] = set()
            duplicate_rtl_names: set[str] = set()
            unsafe_rtl_names: set[str] = set()
            try:
                for current_text, directories, filenames in os.walk(path, followlinks=False):
                    directories[:] = [name for name in directories if name.lower() not in ignored and not (Path(current_text) / name).is_symlink()]
                    rtl_names = [name for name in filenames if Path(name).suffix.lower() in {".sv", ".v"}]
                    for name in rtl_names:
                        if not re.fullmatch(r"[A-Za-z0-9_.+-]+", name):
                            unsafe_rtl_names.add(name)
                        if name in seen_rtl_names:
                            duplicate_rtl_names.add(name)
                        seen_rtl_names.add(name)
                    if rtl_names:
                        has_rtl = True
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"Could not inspect RTL source directory:\n{exc}", parent=self.root)
                return None
            if not has_rtl:
                messagebox.showerror(APP_NAME, "The selected directory contains no .sv or .v RTL sources.", parent=self.root)
                return None
            if unsafe_rtl_names:
                names = ", ".join(sorted(unsafe_rtl_names)[:5])
                messagebox.showerror(
                    APP_NAME,
                    "RTL filenames may contain only letters, numbers, dot, underscore, plus, and hyphen "
                    f"so Yosys and ORFS can stage them safely: {names}.",
                    parent=self.root,
                )
                return None
            if duplicate_rtl_names:
                names = ", ".join(sorted(duplicate_rtl_names)[:5])
                messagebox.showerror(
                    APP_NAME,
                    "The selected source tree has duplicate RTL filenames that cannot be staged safely: "
                    f"{names}. Select a narrower source folder or rename the duplicates.",
                    parent=self.root,
                )
                return None
            if (
                self.project_root
                and path.resolve() == self.project_root
                and len(self._project_rtl_dirs) > 1
                and not self._source_selection_explicit
            ):
                messagebox.showerror(
                    APP_NAME,
                    "This project has RTL in multiple directories. Select the intended RTL-only directory in the explorer before running.",
                    parent=self.root,
                )
                return None
            if (
                self.project_root
                and path.resolve() == self.project_root
                and self._project_scan_incomplete
                and not self._source_selection_explicit
            ):
                messagebox.showerror(
                    APP_NAME,
                    "The explorer could not scan the full project. Select a specific RTL-only source directory before running.",
                    parent=self.root,
                )
                return None

        sdc_text = self.sdc_path.get().strip().strip('"')
        if self.project_root and self._project_sdc_count and not sdc_text:
            messagebox.showerror(
                APP_NAME,
                "This project contains one or more SDC files. Select the timing constraints file to prevent an unconstrained physical run.",
                parent=self.root,
            )
            return None
        if sdc_text:
            sdc = Path(sdc_text).expanduser()
            if not sdc.is_file() or sdc.suffix.lower() != ".sdc":
                messagebox.showerror(APP_NAME, "Select an existing .sdc timing constraints file.", parent=self.root)
                return None
            try:
                sdc_source = sdc.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"Could not read the selected SDC file:\n{exc}", parent=self.root)
                return None
            active_sdc = re.sub(r"(?m)(?<!\\)#.*$", "", sdc_source)
            if not re.search(r"\bcreate_clock\b", active_sdc, re.IGNORECASE):
                messagebox.showerror(APP_NAME, "The selected SDC must contain an active create_clock command.", parent=self.root)
                return None
            sdc = sdc.resolve(strict=True)
            if not re.fullmatch(r"[A-Za-z0-9_./:+-]+", sdc.as_posix()):
                messagebox.showerror(
                    APP_NAME,
                    "The backend cannot safely consume SDC paths containing whitespace or Make syntax. Choose a path using letters, numbers, and / _ . : + - characters.",
                    parent=self.root,
                )
                return None
        try:
            period = float(self.clock_period.get().strip())
            if not math.isfinite(period) or period <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "Clock period must be a number greater than zero.", parent=self.root)
            return None
        try:
            iterations = int(self.max_iterations.get().strip())
            if not 1 <= iterations <= 100:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "Max iterations must be an integer from 1 to 100.", parent=self.root)
            return None
        port = self.clock_port.get().strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", port):
            messagebox.showerror(
                APP_NAME,
                "Clock port must be a simple Verilog identifier (letters, numbers, _ or $).",
                parent=self.root,
            )
            return None

        options = ["--clock", f"{period:g}", "--clock-port", port, "--max-iter", str(iterations)]
        top = self.top_module.get().strip()
        if top:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", top):
                messagebox.showerror(
                    APP_NAME,
                    "Top module must be a simple Verilog identifier (letters, numbers, _ or $).",
                    parent=self.root,
                )
                return None
            options.extend(("--top", top))
        if sdc_text:
            options.extend(("--sdc", str(sdc)))

        platform = self.platform.get().strip()
        if platform:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", platform):
                messagebox.showerror(APP_NAME, "ORFS platform names may contain only letters, numbers, underscores, and hyphens.", parent=self.root)
                return None
            options.extend(("--platform", platform))

        pdk_text = self.pdk_root.get().strip().strip('"')
        if pdk_text:
            pdk = Path(pdk_text).expanduser()
            if not pdk.is_dir():
                messagebox.showerror(APP_NAME, "The PDK root must be an existing directory.", parent=self.root)
                return None
            if not re.fullmatch(r"[A-Za-z0-9_./:+-]+", pdk.resolve().as_posix()):
                messagebox.showerror(APP_NAME, "The PDK root path cannot contain whitespace or Make syntax.", parent=self.root)
                return None
            options.extend(("--pdk-root", str(pdk.resolve())))

        corner_text = self.corner_libraries.get().strip()
        if corner_text:
            corner_names: set[str] = set()
            corner_count = 0
            for spec in re.split(r"[;\r\n]+", corner_text):
                spec = spec.strip()
                if not spec:
                    continue
                name, separator, library_text = spec.partition("=")
                library_text = library_text.strip().strip('"')
                normalized_name = name.strip().lower()
                if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name.strip()):
                    messagebox.showerror(
                        APP_NAME,
                        "Corner libraries must use NAME=path.lib entries separated by semicolons.",
                        parent=self.root,
                    )
                    return None
                if normalized_name in corner_names:
                    messagebox.showerror(APP_NAME, f"Timing corner name is repeated: {name.strip()}", parent=self.root)
                    return None
                corner_names.add(normalized_name)
                library = Path(library_text).expanduser()
                if not library.is_file() or (library.suffix.lower() != ".lib" and not library.name.lower().endswith(".lib.gz")):
                    messagebox.showerror(APP_NAME, f"Select an existing .lib or .lib.gz corner library:\n{library}", parent=self.root)
                    return None
                if not re.fullmatch(r"[A-Za-z0-9_./:+-]+", library.resolve().as_posix()):
                    messagebox.showerror(
                        APP_NAME,
                        "Corner-library paths cannot contain whitespace or Make syntax.",
                        parent=self.root,
                    )
                    return None
                options.extend(("--corner", f"{name.strip()}={library.resolve()}"))
                corner_count += 1
            if corner_count == 1:
                messagebox.showerror(APP_NAME, "Multi-corner analysis requires at least two named Liberty corners.", parent=self.root)
                return None

        if not self.ai_enabled.get():
            options.append("--no-ai")
        return "rtl", options

    def run_analysis(self) -> None:
        if self._job_running:
            return
        validated = self._validate_run()
        if not validated:
            return
        if not self._wsl or not self._linux_root:
            messagebox.showerror(APP_NAME, "WSL is not ready. Refresh backend status before starting a run.", parent=self.root)
            return
        if not self._probe.get("python_ready"):
            messagebox.showerror(APP_NAME, "Install the WSL backend dependencies before starting an analysis.", parent=self.root)
            return
        if self.input_mode.get() != "Timing report" and not self._probe.get("physical_ready"):
            missing = self._probe.get("physical_missing") or []
            detail = ", ".join(str(item) for item in missing) or "native physical-design tools"
            messagebox.showerror(
                APP_NAME,
                f"RTL-to-GDSII is unavailable because WSL is missing: {detail}. Install or configure the tools, then refresh backend status.",
                parent=self.root,
            )
            return

        kind, options = validated
        windows_input = self.input_path.get().strip().strip('"')
        self._summary = {}
        self._summary_path = ""
        self._artifacts = []
        self._clear_log()
        self._clear_result_view()
        self._set_job_state("run")
        self._set_run_status("Starting WSL analysis", "neutral")
        self.notebook.select(0)
        self._append_log(f"Input type: {kind}")
        self._append_log(f"Input: {windows_input}")
        if kind == "rtl":
            self._append_log(
                "Execution: RTL synthesis and timing analysis through WSL. "
                "Physical PnR depends on native ORFS readiness; the result distinguishes measured timing from estimates."
            )
        threading.Thread(target=self._run_worker, args=(kind, windows_input, options), daemon=True).start()

    def _run_worker(self, kind: str, windows_input: str, options: list[str]) -> None:
        try:
            assert self._wsl and self._linux_root
            linux_input = _run_wsl_path(self._wsl, windows_input)
            self.events.put({"event": "log", "text": f"WSL input: {linux_input}", "job_kind": "run"})
            linux_options: list[str] = []
            index = 0
            while index < len(options):
                option = options[index]
                linux_options.append(option)
                index += 1
                if option in {"--sdc", "--pdk-root"} and index < len(options):
                    linux_options.append(_run_wsl_path(self._wsl, options[index]))
                    index += 1
                elif option == "--corner" and index < len(options):
                    name, separator, library = options[index].partition("=")
                    if not separator:
                        raise RuntimeError("Invalid corner library argument.")
                    linux_options.append(f"{name}={_run_wsl_path(self._wsl, library)}")
                    index += 1
                elif option in {"--clock", "--clock-port", "--max-iter", "--top", "--platform"} and index < len(options):
                    linux_options.append(options[index])
                    index += 1
            self._job_worker("run", [kind, linux_input, *linux_options], "run")
        except (OSError, subprocess.TimeoutExpired, RuntimeError, AssertionError) as exc:
            self.events.put({"event": "job_error", "job_kind": "run", "message": f"Could not prepare WSL input: {exc}"})

    def setup_backend(self) -> None:
        if self._job_running:
            return
        if not self._wsl or not self._linux_root:
            messagebox.showerror(APP_NAME, "WSL is not ready. Refresh backend status before setup.", parent=self.root)
            return
        self._clear_log()
        self._set_job_state("setup")
        self._set_run_status("Setting up WSL Python environment", "neutral")
        self.notebook.select(0)
        self._append_log("Creating the project WSL virtual environment and installing pyproject dependencies.")
        threading.Thread(target=self._job_worker, args=("setup", [], "setup"), daemon=True).start()

    def stop_job(self) -> None:
        if not self._job_running:
            return
        self._cancel_when_started = True
        self._set_run_status("Stopping backend process", "warning")
        self._append_log("Cancellation requested.")
        if self._bridge_pid:
            self._signal_bridge(self._bridge_pid)

    def _on_close(self) -> None:
        if not self._job_running:
            self._monaco_editor.close()
            self.root.destroy()
            return
        self._close_after_job = True
        self.stop_job()
        self.root.after(250, self._close_when_stopped)

    def _close_when_stopped(self) -> None:
        if not self._close_after_job:
            return
        if self._job_running:
            self.root.after(250, self._close_when_stopped)
            return
        self._monaco_editor.close()
        self.root.destroy()

    def _signal_bridge(self, pid: int) -> None:
        if not self._wsl:
            return

        def send_signal() -> None:
            try:
                subprocess.run(
                    [self._wsl or "wsl.exe", "--exec", "kill", "-TERM", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=False,
                    creationflags=CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass

        threading.Thread(target=send_signal, daemon=True).start()

    def _set_job_state(self, job_kind: str) -> None:
        self._job_running = True
        self._job_kind = job_kind
        self._bridge_pid = None
        self._cancel_when_started = False
        self.refresh_button.configure(state="disabled")
        self.run_button.configure(state="disabled")
        self.setup_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self._set_workspace_controls_enabled(False)
        self.progress.start(10)

    def _set_workspace_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in (
            self.open_project_button,
            self.set_source_button,
            self.refresh_tree_button,
            self.open_editor_button,
            self.path_entry,
            self.browse_button,
            self.folder_button,
            self.sample_button,
            self.fail_sample_button,
            self.iteration_history_button,
            self.sdc_entry,
            self.sdc_browse_button,
            self.advanced_toggle,
            self.ai_toggle,
            self.configure_llm_button,
            *self.rtl_entries,
        ):
            widget.configure(state=state)
        self.mode_combo.configure(state="readonly" if enabled else "disabled")
        self.project_tree.configure(selectmode="browse" if enabled else "none")
        if enabled:
            self._set_input_mode()

    def _finish_job(self, job_kind: str | None, returncode: int) -> None:
        if job_kind != self._job_kind:
            return
        was_cancelled = self._cancel_when_started
        self._job_running = False
        self._job_kind = None
        self._bridge_pid = None
        self.stop_button.configure(state="disabled")
        self.progress.stop()
        self._set_workspace_controls_enabled(True)
        self.iteration_history_button.configure(
            state="normal" if self._wsl and self._linux_root and not self._history_loading else "disabled"
        )
        self.refresh_button.configure(state="normal")
        dependencies_ready = bool(self._probe.get("python_ready"))
        self._update_run_button()
        self.setup_button.configure(state="normal" if not dependencies_ready else "disabled")

        if was_cancelled:
            self._set_run_status("Cancelled", "warning")
        elif returncode == 0:
            if job_kind == "setup":
                self._set_run_status("Dependencies installed; refreshing status", "positive")
                self.refresh_backend_status()
            else:
                self._set_run_status("Analysis complete", "positive")
                if not self._summary:
                    self.summary_banner.configure(
                        text="The backend finished without writing a summary file. Review the run log for details.",
                        background=COLORS["warning_bg"],
                        foreground=COLORS["warning"],
                    )
        else:
            self._set_run_status(f"Backend exited with code {returncode}", "negative")
        self._cancel_when_started = False

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _append_log(self, text: str) -> None:
        cleaned = ANSI_RE.sub("", text)
        for symbol, replacement in {
            "✓": "OK ",
            "✗": "ERROR ",
            "⚠": "WARNING ",
            "→": "->",
            "≥": ">=",
            "│": "|",
        }.items():
            cleaned = cleaned.replace(symbol, replacement)
        cleaned = "".join(
            character
            for character in cleaned
            if unicodedata.category(character) != "So"
        )
        self.log_text.configure(state="normal")
        self.log_text.insert("end", cleaned + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_result_view(self) -> None:
        for label in self.metric_labels.values():
            label.configure(text="—", foreground=COLORS["text"])
        self.summary_banner.configure(
            text="Run in progress. Timing evidence will appear here when the backend completes.",
            background=COLORS["neutral_bg"],
            foreground=COLORS["muted"],
        )
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.configure(state="disabled")
        self.artifact_list.delete(0, "end")
        self.open_output_button.configure(state="disabled")
        self._timing_report_text = ""
        self._timing_report_path = ""
        self._parsed_timing_report = ""
        self._critical_path = None
        self._draw_trajectory_graph()
        self._draw_path_graph()
        self._render_optimization_plan()
        self._render_physical_feedback()

    def _render_summary(self) -> None:
        summary = self._summary
        trajectory = summary.get("real_trajectory")
        trajectory = trajectory if isinstance(trajectory, list) else []
        physical_complete = summary.get("physical_pnr_completed")
        if physical_complete is None:
            physical_complete = any(isinstance(item, dict) and isinstance(item.get("wns_ns"), (int, float)) for item in trajectory)
        physical_wns = summary.get("best_real_wns_ns")
        if not isinstance(physical_wns, (int, float)) or not math.isfinite(float(physical_wns)):
            samples = [
                item.get("wns_ns")
                for item in trajectory
                if isinstance(item, dict)
                and isinstance(item.get("wns_ns"), (int, float))
                and math.isfinite(float(item["wns_ns"]))
            ]
            physical_wns = max(samples) if samples else None

        reference_wns = summary.get("initial_wns_ns")
        reference_label = "Input report WNS"
        if not isinstance(reference_wns, (int, float)):
            reference_wns = summary.get("analysis_wns_ns")
            if not isinstance(reference_wns, (int, float)):
                reference_wns = _find_number(summary.get("analysis", {}), ("wns_ns", "worst_slack_ns"))
            reference_label = "RTL analysis WNS"
        if not isinstance(reference_wns, (int, float)):
            reference_wns = None
        elif not math.isfinite(float(reference_wns)):
            reference_wns = None

        simulated_wns = summary.get("simulated_wns_ns")
        if isinstance(simulated_wns, (int, float)) and not math.isfinite(float(simulated_wns)):
            simulated_wns = None
        mode_name = str(summary.get("execution_mode", ""))
        analysis = summary.get("analysis") if isinstance(summary.get("analysis"), dict) else {}
        rtl_analysis_only = summary.get("mode") == "rtl" and not physical_complete and reference_wns is None
        if physical_complete and isinstance(physical_wns, (int, float)):
            result_label = "Physical WNS"
            result_value = float(physical_wns)
        elif isinstance(simulated_wns, (int, float)):
            result_label = "Simulated WNS estimate"
            result_value = float(simulated_wns)
        else:
            result_label = "Physical WNS"
            result_value = None

        gds_artifacts = [
            item for item in self._artifacts
            if str(item.get("path", "")).lower().endswith(".gds")
        ]

        self._configure_metric_title("reference", reference_label)
        self._configure_metric_title("result", result_label)
        self.metric_labels["reference"].configure(text=self._format_ns(reference_wns))
        self.metric_labels["result"].configure(text=self._format_ns(result_value))
        iterations = summary.get("iterations")
        if rtl_analysis_only:
            resources = analysis.get("resources", {})
            logic_depth = analysis.get("logic_depth", {})
            fanout = analysis.get("fanout", {})
            self._configure_metric_title("reference", "Mapped cells")
            self._configure_metric_title("result", "Maximum logic depth")
            self._configure_metric_title("iterations", "Maximum fanout")
            self.metric_labels["reference"].configure(text=str(resources.get("num_cells", "—")))
            depth = logic_depth.get("max_depth")
            self.metric_labels["result"].configure(text=f"{depth} levels" if depth is not None else "—")
            max_fanout = fanout.get("max_fanout")
            self.metric_labels["iterations"].configure(text=str(max_fanout) if max_fanout is not None else "—")
            iteration_value = None
        elif physical_complete:
            self._configure_metric_title("iterations", "Measured PnR runs")
            iteration_value: int | None = len(trajectory) if trajectory else None
        elif isinstance(iterations, int):
            self._configure_metric_title(
                "iterations",
                "Simulation iterations" if isinstance(simulated_wns, (int, float)) else "Analysis iterations",
            )
            iteration_value = iterations
        else:
            self._configure_metric_title("iterations", "Iterations")
            iteration_value = None
        if not rtl_analysis_only:
            self.metric_labels["iterations"].configure(text=str(iteration_value) if iteration_value is not None else "—")

        if physical_complete and isinstance(physical_wns, (int, float)):
            closed = summary.get("timing_closed_physical", summary.get("timing_closed"))
            signoff_status = str(summary.get("signoff_status", "not_verified"))
            signoff_label = signoff_status.replace("_", " ").title()
            if not isinstance(closed, bool):
                closed = float(physical_wns) >= 0
            if closed:
                self.metric_labels["result"].configure(foreground=COLORS["positive"])
                banner = (
                    f"Physical PnR completed. Measured WNS: {float(physical_wns):+.3f} ns. "
                    f"Timing target met. Signoff status: {signoff_label}."
                )
                tone = "positive" if signoff_status.lower() == "verified" else "warning"
            else:
                self.metric_labels["result"].configure(foreground=COLORS["negative"])
                banner = (
                    f"Physical PnR completed. Measured WNS: {float(physical_wns):+.3f} ns. "
                    f"Timing target not met. Signoff status: {signoff_label}."
                )
                tone = "negative"
        elif isinstance(simulated_wns, (int, float)):
            banner = (
                f"Simulation only. The heuristic estimate is {float(simulated_wns):+.3f} ns; "
                "it is not a routed or sign-off timing result."
            )
            tone = "warning"
        else:
            banner = "Analysis only. No physical PnR result is available for this run."
            tone = "warning"

        if mode_name in {"physical_pnr_failed", "physical_attempt_failed"}:
            banner = "OpenROAD PnR was attempted but produced no measured timing result. Review the run log."
            tone = "negative"
        if physical_complete and summary.get("physical_pnr_attempted") and not gds_artifacts:
            banner += " Final GDSII output was not found in the expected ORFS result directory."
            if tone == "positive":
                tone = "warning"
        banner_colors = {
            "positive": (COLORS["positive_bg"], COLORS["positive"]),
            "warning": (COLORS["warning_bg"], COLORS["warning"]),
            "negative": (COLORS["negative_bg"], COLORS["negative"]),
        }
        bg, fg = banner_colors[tone]
        self.summary_banner.configure(text=banner, background=bg, foreground=fg)

        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        details = [
            f"Design: {summary.get('design', 'Unknown')}",
            f"Execution mode: {mode_name or ('physical_pnr' if physical_complete else 'analysis_only')}",
            f"Reference WNS: {self._format_ns(reference_wns)}",
            f"Signoff status: {str(summary.get('signoff_status', 'not_verified')).replace('_', ' ').title()}",
        ]
        if isinstance(summary.get("initial_tns_ns"), (int, float)):
            details.append(f"Reference TNS: {float(summary['initial_tns_ns']):+.3f} ns")
        resources = analysis.get("resources", {})
        fanout = analysis.get("fanout", {})
        logic_depth = analysis.get("logic_depth", {})
        if isinstance(resources, dict) and isinstance(resources.get("num_cells"), int):
            details.append(f"Mapped cells: {resources['num_cells']}")
        if isinstance(fanout, dict) and isinstance(fanout.get("max_fanout"), int):
            details.append(f"Maximum fanout: {fanout['max_fanout']}")
        if isinstance(logic_depth, dict) and isinstance(logic_depth.get("max_depth"), int):
            details.append(f"Maximum logic depth: {logic_depth['max_depth']} levels")
        if isinstance(physical_wns, (int, float)) and physical_complete:
            details.append(f"Measured physical WNS: {float(physical_wns):+.3f} ns")
        best_record = next(
            (
                item for item in trajectory
                if isinstance(item, dict)
                and isinstance(physical_wns, (int, float))
                and isinstance(item.get("wns_ns"), (int, float))
                and math.isclose(float(item["wns_ns"]), float(physical_wns), rel_tol=0, abs_tol=1e-9)
            ),
            None,
        )
        if best_record:
            if isinstance(best_record.get("tns_ns"), (int, float)):
                details.append(f"Measured TNS: {float(best_record['tns_ns']):+.3f} ns")
            if isinstance(best_record.get("setup_violation_count"), int):
                details.append(f"Setup violations: {best_record['setup_violation_count']}")
            if isinstance(best_record.get("hold_violation_count"), int):
                details.append(f"Hold violations: {best_record['hold_violation_count']}")
        input_sdc = summary.get("input_sdc")
        if isinstance(input_sdc, dict) and input_sdc.get("source_path"):
            details.append(f"Timing constraints: {input_sdc['source_path']}")
        corner_names = summary.get("multi_corner_corners_expected")
        if isinstance(corner_names, list) and corner_names:
            details.append(f"Configured timing corners: {', '.join(str(name) for name in corner_names)}")
        if isinstance(simulated_wns, (int, float)):
            details.append(f"Simulated WNS estimate: {float(simulated_wns):+.3f} ns")
        if isinstance(summary.get("improvement_ns"), (int, float)):
            details.append(f"Simulated improvement: {float(summary['improvement_ns']):+.3f} ns")
        if summary.get("timing_closed_simulation") is True:
            details.append("Simulation target: met (heuristic only)")
        elif summary.get("timing_closed_simulation") is False:
            details.append("Simulation target: not met")
        if iteration_value is not None:
            details.append(f"Iterations: {iteration_value}")
        if self._summary_path:
            details.append(f"Summary file: {self._summary_path}")
        if self._timing_report_path:
            details.append(f"Timing report used for graphs: {self._timing_report_path}")
        if gds_artifacts:
            details.append(f"Final GDSII: {gds_artifacts[0].get('path', '')}")
        elif summary.get("physical_pnr_attempted"):
            details.append("Final GDSII: not found in the expected ORFS output location")
        self.detail_text.insert("end", "\n".join(details))
        self.detail_text.configure(state="disabled")

        self.artifact_list.delete(0, "end")
        for artifact in self._artifacts:
            name = str(artifact.get("name", ""))
            if name:
                self.artifact_list.insert("end", name)
        self.open_output_button.configure(state="normal" if self._summary_path else "disabled")
        self._draw_trajectory_graph()
        self._draw_path_graph()
        self._render_optimization_plan()
        self._render_physical_feedback()
        plan = summary.get("optimization_plan")
        plan = plan if isinstance(plan, dict) else {}
        if self.ai_enabled.get() and (plan or summary.get("ai_timing_actions")):
            self.notebook.select(self.optimization_tab)
        self.root.after_idle(lambda: self.main_canvas.yview_moveto(1.0))

    def _draw_trajectory_graph(self) -> None:
        canvas = getattr(self, "trajectory_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        width = max(420, canvas.winfo_width())
        height = max(150, canvas.winfo_height())
        left, right, top, bottom = 66, width - 22, 24, height - 36

        summary = self._summary if isinstance(self._summary, dict) else {}
        raw_trajectory = summary.get("real_trajectory")
        trajectory = raw_trajectory if isinstance(raw_trajectory, list) else []
        physical = bool(summary.get("physical_pnr_completed"))
        samples: list[dict[str, Any]] = []
        if physical:
            for index, record in enumerate(trajectory):
                if not isinstance(record, dict):
                    continue
                value = record.get("wns_ns")
                if isinstance(value, (int, float)) and math.isfinite(float(value)):
                    samples.append({
                        "label": f"Run {record.get('iteration', index)}",
                        "value": float(value),
                        "met": bool(record.get("timing_met", float(value) >= 0)),
                    })
            if not samples:
                value = summary.get("best_real_wns_ns")
                if isinstance(value, (int, float)) and math.isfinite(float(value)):
                    samples.append({
                        "label": "Best measured run",
                        "value": float(value),
                        "met": bool(summary.get("timing_closed_physical", float(value) >= 0)),
                    })
        else:
            value = summary.get("initial_wns_ns")
            sample_label = "Report reference"
            if not isinstance(value, (int, float)):
                value = summary.get("analysis_wns_ns")
                sample_label = "RTL analysis"
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                samples.append({"label": sample_label, "value": float(value), "met": float(value) >= 0})

        if not samples:
            canvas.create_text(
                width / 2,
                height / 2,
                text="No measured WNS samples are available for this run.",
                fill=COLORS["muted"],
                font=("Segoe UI", 9),
            )
            canvas.create_text(
                width / 2,
                height / 2 + 20,
                text="Physical history appears here after ORFS completes.",
                fill=COLORS["muted"],
                font=("Segoe UI", 8),
            )
            return

        values = [sample["value"] for sample in samples]
        low = min(min(values), 0.0)
        high = max(max(values), 0.0)
        if math.isclose(low, high, rel_tol=0, abs_tol=1e-9):
            low -= 1.0
            high += 1.0
        else:
            padding = max((high - low) * 0.12, 0.05)
            low -= padding
            high += padding
        plot_height = max(1, bottom - top)

        def y_for(value: float) -> float:
            return bottom - ((value - low) / (high - low)) * plot_height

        for index in range(5):
            value = high - (high - low) * index / 4
            y = y_for(value)
            canvas.create_line(left, y, right, y, fill=COLORS["border"], dash=(2, 4))
            canvas.create_text(
                left - 9,
                y,
                text=f"{value:+.2f}",
                anchor="e",
                fill=COLORS["muted"],
                font=("Segoe UI", 8),
            )
        zero_y = y_for(0.0)
        canvas.create_line(left, zero_y, right, zero_y, fill=COLORS["negative"], dash=(5, 3), width=1)
        canvas.create_text(
            right,
            zero_y - 8,
            text="0 ns timing boundary",
            anchor="e",
            fill=COLORS["negative"],
            font=("Segoe UI", 8),
        )

        if len(samples) == 1:
            x_positions = [(left + right) / 2]
        else:
            x_positions = [left + (right - left) * i / (len(samples) - 1) for i in range(len(samples))]
        for index in range(1, len(samples)):
            color = COLORS["positive"] if samples[index]["met"] else COLORS["negative"]
            canvas.create_line(
                x_positions[index - 1], y_for(samples[index - 1]["value"]),
                x_positions[index], y_for(samples[index]["value"]),
                fill=color,
                width=2,
            )
        for index, sample in enumerate(samples):
            color = COLORS["positive"] if sample["met"] else COLORS["negative"]
            x = x_positions[index]
            y = y_for(sample["value"])
            canvas.create_oval(x - 5, y - 5, x + 5, y + 5, fill=color, outline=COLORS["surface"], width=1)
            tick_stride = max(1, (len(samples) - 1) // 5)
            show_label = len(samples) <= 8 or index in {0, len(samples) - 1} or index % tick_stride == 0
            show_value = len(samples) <= 10 or index in {
                0,
                len(samples) - 1,
                min(range(len(samples)), key=lambda item: samples[item]["value"]),
            }
            if show_label:
                canvas.create_text(
                    x,
                    bottom + 16,
                    text=sample["label"],
                    fill=COLORS["muted"],
                    font=("Segoe UI", 8),
                )
            if show_value:
                canvas.create_text(
                    x,
                    y - 12,
                    text=f"{sample['value']:+.3f} ns",
                    fill=color,
                    font=("Segoe UI Semibold", 8),
                )
        title = "Measured OpenROAD WNS history" if physical else "Reference timing value; no physical run is represented"
        canvas.create_text(left, 9, text=title, anchor="w", fill=COLORS["muted"], font=("Segoe UI", 8))

    def _draw_path_graph(self) -> None:
        canvas = getattr(self, "path_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        width = max(420, canvas.winfo_width())
        height = max(140, canvas.winfo_height())
        if self._timing_report_text != self._parsed_timing_report:
            self._critical_path = _extract_critical_path(self._timing_report_text)
            self._parsed_timing_report = self._timing_report_text
        path = self._critical_path
        if not path:
            self.path_caption.configure(
                text="No detailed setup path was found in the timing evidence for this run."
            )
            canvas.configure(scrollregion=(0, 0, width, height))
            canvas.create_text(
                width / 2,
                height / 2,
                text="Path visualization is waiting for a parsed max-delay timing path.",
                fill=COLORS["muted"],
                font=("Segoe UI", 9),
            )
            return

        elements = list(path.get("elements") or [])
        self.path_caption.configure(
            text=(
                f"{str(path.get('path_group') or 'default')} setup path  |  "
                f"{path.get('source', 'Unknown')}  to  {path.get('destination', 'Unknown')}  |  "
                f"slack {float(path['slack_ns']):+.3f} ns  |  {len(elements)} reported path elements"
            )
        )
        display_elements = elements
        if len(display_elements) > 78:
            display_elements = display_elements[:38] + [{
                "name": f"{len(elements) - 76} elements omitted from view",
                "kind": "summary",
                "delay_ns": None,
            }] + display_elements[-39:]
        nodes: list[dict[str, Any]] = [
            {"name": str(path.get("source") or "Startpoint"), "kind": "Source", "delay_ns": None},
            *display_elements,
            {"name": str(path.get("destination") or "Endpoint"), "kind": "Endpoint", "delay_ns": None},
        ]

        box_width = 166
        gap = 42
        left = 18
        box_y = max(48, (height - 62) / 2)
        box_height = 62
        graph_width = left * 2 + len(nodes) * box_width + max(0, len(nodes) - 1) * gap
        canvas.configure(scrollregion=(0, 0, max(width, graph_width), height))
        outline = COLORS["negative"] if float(path["slack_ns"]) < 0 else COLORS["accent"]
        for index, node in enumerate(nodes):
            x = left + index * (box_width + gap)
            kind = str(node.get("kind") or "Cell")
            if index in {0, len(nodes) - 1}:
                fill = outline
                text_color = COLORS["surface"]
                node_outline = outline
                title = "Startpoint" if index == 0 else "Endpoint"
            elif kind.lower() == "net":
                fill = COLORS["neutral_bg"]
                text_color = COLORS["text"]
                node_outline = COLORS["border"]
                title = "Net"
            elif kind.lower() == "summary":
                fill = COLORS["warning_bg"]
                text_color = COLORS["warning"]
                node_outline = COLORS["warning"]
                title = "Path segment"
            else:
                fill = "#EEF5F8"
                text_color = COLORS["text"]
                node_outline = COLORS["accent"]
                title = kind if kind.lower() not in {"source", "endpoint"} else "Cell"

            if index:
                canvas.create_line(
                    x - gap + 5,
                    box_y + box_height / 2,
                    x - 5,
                    box_y + box_height / 2,
                    fill=COLORS["muted"],
                    width=1.4,
                    arrow="last",
                )
            canvas.create_rectangle(
                x,
                box_y,
                x + box_width,
                box_y + box_height,
                fill=fill,
                outline=node_outline,
                width=1.3,
            )
            canvas.create_text(
                x + 9,
                box_y + 12,
                text=title,
                anchor="w",
                fill=text_color if index in {0, len(nodes) - 1} else COLORS["muted"],
                font=("Segoe UI Semibold", 8),
            )
            label = str(node.get("name") or "")
            if len(label) > 25:
                label = "…" + label[-24:]
            canvas.create_text(
                x + 9,
                box_y + 34,
                text=label,
                anchor="w",
                fill=text_color,
                font=("Segoe UI", 8),
            )
            delay = node.get("delay_ns")
            if isinstance(delay, (int, float)) and index not in {0, len(nodes) - 1}:
                canvas.create_text(
                    x + 9,
                    box_y + 51,
                    text=f"incremental {float(delay):+.3f} ns",
                    anchor="w",
                    fill=text_color,
                    font=("Segoe UI", 7),
                )

    def _render_optimization_plan(self) -> None:
        text_widget = getattr(self, "optimization_text", None)
        if text_widget is None:
            return
        summary = self._summary if isinstance(self._summary, dict) else {}
        plan = summary.get("optimization_plan")
        plan = plan if isinstance(plan, dict) else {}
        source = str(plan.get("inference_source") or "").lower()
        provider = str(plan.get("inference_provider") or "").strip()
        plan_summary = str(plan.get("summary") or "").strip()
        if source == "llm":
            source_text = (
                f"LLM-generated proposal{f' from {provider}' if provider else ''}. "
                "Treat proposed improvements as estimates and confirm changes against measured timing evidence."
            )
            source_color = COLORS["accent"]
        elif source == "deterministic_fallback":
            source_text = "The LLM request did not return a plan. The displayed proposals came from deterministic rules."
            source_color = COLORS["warning"]
        elif source == "deterministic" or "deterministic" in plan_summary.lower():
            source_text = "Rule-based proposal; no LLM-generated timing analysis is being presented."
            source_color = COLORS["muted"]
        elif summary.get("ai_enabled") is False:
            source_text = "AI suggestions were disabled for this run."
            source_color = COLORS["muted"]
        elif plan:
            source_text = "The backend returned a plan, but did not record whether it came from an LLM or deterministic rules."
            source_color = COLORS["warning"]
        else:
            source_text = "No optimization plan has been returned for this run."
            source_color = COLORS["muted"]
        self.optimization_source_label.configure(text=source_text, foreground=source_color)

        lines: list[str] = []
        if plan_summary:
            lines.extend([plan_summary, ""])
        plan_iteration = plan.get("iteration")
        if isinstance(plan_iteration, int):
            lines.extend([f"Latest report-flow proposal: iteration {plan_iteration}", ""])
        rtl_changes = plan.get("rtl_changes")
        if isinstance(rtl_changes, list) and rtl_changes:
            lines.append(f"RTL proposals ({len(rtl_changes)})")
            for index, change in enumerate(rtl_changes, start=1):
                if not isinstance(change, dict):
                    continue
                title = str(change.get("description") or change.get("type") or "RTL change").strip()
                location = str(change.get("file") or change.get("module") or "").strip()
                confidence = str(change.get("confidence") or "unspecified")
                lines.append(f"{index}. {title}" + (f" [{location}]" if location else ""))
                lines.append(f"   Confidence: {confidence}")
                rationale = str(change.get("rationale") or change.get("expected_improvement") or "").strip()
                if rationale:
                    lines.append(f"   Rationale: {rationale}")
        constraint_changes = plan.get("constraint_changes")
        if isinstance(constraint_changes, list) and constraint_changes:
            if lines:
                lines.append("")
            lines.append(f"Constraint and implementation proposals ({len(constraint_changes)})")
            for index, change in enumerate(constraint_changes, start=1):
                if not isinstance(change, dict):
                    continue
                parameter = str(change.get("parameter") or "Setting")
                current = str(change.get("current") or change.get("current_value") or "unspecified")
                proposed = str(change.get("proposed") or change.get("proposed_value") or "unspecified")
                category = str(change.get("category") or "proposal")
                confidence = str(change.get("confidence") or "unspecified")
                lines.append(f"{index}. {parameter}: {current} → {proposed} ({category}; {confidence} confidence)")
                rationale = str(change.get("rationale") or "").strip()
                if rationale:
                    lines.append(f"   Rationale: {rationale}")
        timing_actions = summary.get("ai_timing_actions")
        if isinstance(timing_actions, list) and timing_actions:
            if lines:
                lines.append("")
            lines.append("LLM timing-driven iterations")
            for action in timing_actions:
                if not isinstance(action, dict):
                    continue
                iteration = action.get("iteration", "?")
                provider_name = str(action.get("provider") or "LLM provider not recorded")
                outcome = str(action.get("result") or "result not recorded").replace("_", " ")
                lines.append(f"Iteration {iteration}: {outcome} ({provider_name})")
                slack = action.get("critical_path_slack_ns")
                if isinstance(slack, (int, float)) and math.isfinite(float(slack)):
                    lines.append(f"   Critical path slack supplied to the LLM: {float(slack):+.3f} ns")
                lines.append(f"   RTL patch blocks returned: {action.get('patch_count', 0)}")
                if action.get("rtl_check"):
                    lines.append(f"   Yosys syntax check: {str(action['rtl_check'])}")
                if action.get("checker_result"):
                    lines.append(f"   RTL checker: {str(action['checker_result'])}")
                lines.append(f"   Patch accepted: {'yes' if action.get('accepted') else 'no'}")
        feedback = summary.get("rtl_feedback")
        if isinstance(feedback, dict):
            if lines:
                lines.append("")
            lines.append("RTL architectural feedback")
            feedback_source = str(feedback.get("inference_source") or "not recorded")
            feedback_provider = str(feedback.get("inference_provider") or "").strip()
            lines.append(
                f"Inference source: {feedback_source.replace('_', ' ')}"
                + (f" ({feedback_provider})" if feedback_provider else "")
            )
            diagnosis = str(feedback.get("diagnosis") or "").strip()
            if diagnosis:
                lines.append(diagnosis)
            suggestions = feedback.get("suggestions")
            if isinstance(suggestions, list):
                for index, suggestion in enumerate(suggestions, start=1):
                    if not isinstance(suggestion, dict):
                        continue
                    module = str(suggestion.get("module") or "Unknown module")
                    transformation = str(suggestion.get("transformation") or "RTL change")
                    description = str(suggestion.get("description") or "").strip()
                    lines.append(f"{index}. [{module}] {transformation}: {description}")
                    improvement = suggestion.get("expected_improvement_ns")
                    if isinstance(improvement, (int, float)) and math.isfinite(float(improvement)):
                        lines.append(f"   Expected improvement: {float(improvement):+.3f} ns (estimate)")
                    if suggestion.get("changes_functionality"):
                        lines.append("   Review required: this proposal may change functionality.")
                    hint = str(suggestion.get("implementation_hint") or "").strip()
                    if hint:
                        lines.append(f"   Implementation hint: {hint}")
        risk = str(plan.get("risk_assessment") or "").strip()
        strategy = str(plan.get("iteration_strategy") or "").strip()
        if risk:
            lines.extend(["", f"Risk assessment: {risk}"])
        if strategy:
            lines.extend(["", f"Suggested order: {strategy}"])
        estimated_wns = plan.get("estimated_wns_improvement_ns")
        if isinstance(estimated_wns, (int, float)) and math.isfinite(float(estimated_wns)):
            lines.extend(["", f"Estimated WNS improvement: {float(estimated_wns):+.3f} ns (estimate, not measured)"])
        estimated_area = plan.get("estimated_area_reduction_pct")
        if isinstance(estimated_area, (int, float)) and math.isfinite(float(estimated_area)):
            lines.append(f"Estimated area reduction: {float(estimated_area):.1f}% (estimate, not measured)")
        predicted_wns = plan.get("predicted_wns_ns")
        if isinstance(predicted_wns, (int, float)) and math.isfinite(float(predicted_wns)):
            lines.append(f"Predicted WNS after plan: {float(predicted_wns):+.3f} ns (estimate, not measured)")
        if self._critical_path:
            path = self._critical_path
            lines.extend([
                "",
                "Measured timing path context",
                f"Worst setup slack: {float(path['slack_ns']):+.3f} ns",
                f"Startpoint: {path.get('source', 'Unknown')}",
                f"Endpoint: {path.get('destination', 'Unknown')}",
                "This report evidence is measured by STA; proposal text above is not proof of closure.",
            ])
        if not lines:
            lines.append("The backend has not returned an optimization plan or timing-path context.")
        text_widget.configure(state="normal")
        text_widget.delete("1.0", "end")
        text_widget.insert("end", "\n".join(lines))
        text_widget.configure(state="disabled")

    def _render_physical_feedback(self) -> None:
        text_widget = getattr(self, "seg_ccr_text", None)
        if text_widget is None:
            return
        summary = self._summary if isinstance(self._summary, dict) else {}
        history = summary.get("physical_feedback_history")
        if not isinstance(history, list) or not history:
            trajectory = summary.get("real_trajectory")
            trajectory = trajectory if isinstance(trajectory, list) else []
            history = [
                item.get("seg_ccr") for item in trajectory
                if isinstance(item, dict) and isinstance(item.get("seg_ccr"), dict)
            ]
        records = [record for record in history if isinstance(record, dict)]
        self._physical_feedback_records = records
        picker = getattr(self, "seg_iteration_picker", None)
        if picker is not None:
            labels = [
                f"Iteration {record.get('iteration', index)} · "
                f"{str(record.get('status') or 'status').replace('_', ' ')}"
                for index, record in enumerate(records)
            ]
            picker.configure(values=labels or ("No physical iterations",))
            selected_index = len(records) - 1
            self._selected_physical_feedback_index = selected_index
            self.seg_iteration_var.set(labels[selected_index] if labels else "No physical iterations")

        lines: list[str] = []
        if not history:
            if summary.get("mode") == "report":
                lines.append(
                    "Timing-report analysis has no RTL source to implement, "
                    "so no physical SEG / CCR history is created."
                )
                lines.append("Use RTL to GDSII mode to generate SEG / CCR feedback from OpenROAD timing reports.")
            elif summary.get("physical_pnr_attempted"):
                lines.append("No SEG / CCR feedback was recorded for the physical run.")
            else:
                lines.append("SEG / CCR feedback is generated from real OpenROAD timing reports.")
                lines.append("Run the flow with the native WSL ORFS toolchain ready to populate this view.")
        for record in history:
            if not isinstance(record, dict):
                continue
            iteration = record.get("iteration", "?")
            status = str(record.get("status") or "status not recorded").replace("_", " ")
            lines.extend([f"Physical iteration {iteration}: {status}"])
            wns = record.get("wns_ns")
            tns = record.get("tns_ns")
            if isinstance(wns, (int, float)) and math.isfinite(float(wns)):
                lines.append(f"Full-design WNS: {float(wns):+.3f} ns")
            if isinstance(tns, (int, float)) and math.isfinite(float(tns)):
                lines.append(f"Full-design TNS: {float(tns):+.3f} ns")
            clock_context = record.get("clock_period_context_ns")
            if isinstance(clock_context, (int, float)) and math.isfinite(float(clock_context)):
                lines.append(f"Clock period context: {float(clock_context):.3f} ns (staged SDC controls the physical run)")
            path_count = record.get("reported_setup_path_count")
            if isinstance(path_count, int) and path_count > 0:
                lines.append(f"Detailed setup paths in report: {path_count}")
            elif record.get("detail"):
                lines.append(f"Path detail: {record['detail']}")
            if record.get("seg_checksum"):
                lines.append(f"SEG checksum: {record['seg_checksum']}")
            if record.get("validation_errors"):
                lines.append("SEG validation issues:")
                lines.extend(f"  - {issue}" for issue in record["validation_errors"])

            diff = record.get("diff")
            if isinstance(diff, dict):
                lines.append(
                    "SEG diff: "
                    f"{diff.get('event_count', 0)} events, "
                    f"{diff.get('paths_degraded', 0)} degraded paths, "
                    f"{diff.get('paths_improved', 0)} improved paths, "
                    f"{diff.get('constraints_changed', 0)} changed physical settings"
                )
            ccr = record.get("ccr")
            if isinstance(ccr, dict):
                diagnosis = str(ccr.get("diagnosis") or "").strip()
                if diagnosis:
                    lines.extend(["", diagnosis])
            plan = record.get("optimization_plan")
            if isinstance(plan, dict):
                source = str(plan.get("inference_source") or "not recorded").replace("_", " ")
                provider = str(plan.get("inference_provider") or "").strip()
                lines.append(
                    "CCR-grounded optimizer: " + source
                    + (f" ({provider})" if provider else "")
                )
                plan_summary = str(plan.get("summary") or "").strip()
                if plan_summary:
                    lines.append(plan_summary)
            changes = record.get("validated_pnr_changes")
            if isinstance(changes, dict) and changes:
                lines.append(f"Validated next-run ORFS settings: {changes}")
            rejected = record.get("rejected_pnr_changes")
            if isinstance(rejected, list) and rejected:
                lines.append("Rejected out-of-range or unsupported suggestions:")
                lines.extend(f"  - {item}" for item in rejected)
            error = record.get("error")
            if error:
                lines.append(f"Physical run error: {error}")
            if record.get("diagnosis_error"):
                lines.append(f"SEG / CCR diagnostic error: {record['diagnosis_error']}")
            if record.get("optimization_error"):
                lines.append(f"Optimizer error: {record['optimization_error']}")
            lines.append("")
        if not lines:
            lines.append("No SEG / CCR physical timing records are available.")

        text_widget.configure(state="normal")
        text_widget.delete("1.0", "end")
        text_widget.insert("end", "\n".join(lines).rstrip())
        text_widget.configure(state="disabled")
        self._draw_seg_ccr_graphs()

    def _on_seg_iteration_selected(self, _event=None) -> None:
        picker = getattr(self, "seg_iteration_picker", None)
        if picker is None:
            return
        selected = picker.current()
        records = getattr(self, "_physical_feedback_records", [])
        if 0 <= selected < len(records):
            self._selected_physical_feedback_index = selected
            self._draw_seg_ccr_graphs()

    def _draw_seg_ccr_graphs(self) -> None:
        records = getattr(self, "_physical_feedback_records", [])
        index = getattr(self, "_selected_physical_feedback_index", -1)
        record = records[index] if 0 <= index < len(records) else {}
        self._draw_seg_path_graph(record)
        self._draw_ccr_cause_graph(record)

    @staticmethod
    def _draw_feedback_empty(canvas, message: str, detail: str = "") -> None:
        if canvas is None:
            return
        canvas.delete("all")
        width = max(320, canvas.winfo_width())
        height = max(100, canvas.winfo_height())
        canvas.configure(scrollregion=(0, 0, width, height))
        canvas.create_text(
            width / 2, height / 2 - (9 if detail else 0),
            text=message, fill=COLORS["muted"], font=("Segoe UI Semibold", 9),
        )
        if detail:
            canvas.create_text(
                width / 2, height / 2 + 12,
                text=detail, fill=COLORS["muted"], font=("Segoe UI", 8),
            )

    def _draw_seg_path_graph(self, record: dict[str, Any]) -> None:
        canvas = getattr(self, "seg_graph_canvas", None)
        if canvas is None:
            return
        graph = record.get("seg_path_graph")
        if not isinstance(graph, dict):
            self._draw_feedback_empty(
                canvas,
                "No detailed setup path is available for this iteration.",
                "Full-design WNS and TNS remain available in Run evidence.",
            )
            self.seg_graph_caption.configure(
                text="SEG path visualization uses detailed paths printed by OpenSTA; those paths are a timing-report sample."
            )
            return

        cells = graph.get("cells")
        cells = cells if isinstance(cells, list) else []
        nodes: list[dict[str, Any]] = [
            {"kind": "Startpoint", "name": str(graph.get("source") or "Unknown")},
            *[
                cell for cell in cells if isinstance(cell, dict)
            ],
            {"kind": "Endpoint", "name": str(graph.get("endpoint") or "Unknown")},
        ]
        width = max(440, canvas.winfo_width())
        height = max(130, canvas.winfo_height())
        box_y = max(37, (height - 70) / 2)
        box_height = 70
        gap = 32
        positions: list[tuple[float, float]] = []
        x = 16
        total_width = 32
        for node_index, node in enumerate(nodes):
            box_width = 184 if node_index in {0, len(nodes) - 1} else 160
            positions.append((x, box_width))
            x += box_width + gap
            total_width += box_width + gap
        canvas.delete("all")
        canvas.configure(scrollregion=(0, 0, max(width, total_width), height))
        slack = graph.get("slack_ns")
        slack_value = float(slack) if isinstance(slack, (int, float)) and math.isfinite(float(slack)) else None
        path_color = COLORS["negative"] if slack_value is not None and slack_value < 0 else COLORS["accent"]
        path_metrics = []
        data_delay = graph.get("data_delay_ns")
        if isinstance(data_delay, (int, float)) and math.isfinite(float(data_delay)):
            path_metrics.append(f"data delay {float(data_delay):.3f} ns")
        cell_arcs = graph.get("reported_cell_arc_count")
        if isinstance(cell_arcs, int):
            path_metrics.append(f"{cell_arcs} reported cell arcs")
        header = (
            f"Reported path slack {slack_value:+.3f} ns" if slack_value is not None
            else "Reported setup path"
        )
        if path_metrics:
            header += "  ·  " + "  ·  ".join(path_metrics)
        canvas.create_text(
            16, 12,
            text=header,
            anchor="w", fill=path_color, font=("Segoe UI Semibold", 9),
        )

        for node_index, (node, position) in enumerate(zip(nodes, positions)):
            x, box_width = position
            endpoint = node_index in {0, len(nodes) - 1}
            kind = str(node.get("kind") or "Cell")
            fill = path_color if endpoint else "#EEF5F8"
            outline = path_color if endpoint else COLORS["accent"]
            main_color = COLORS["surface"] if endpoint else COLORS["text"]
            if node_index:
                previous_x, previous_width = positions[node_index - 1]
                canvas.create_line(
                    previous_x + previous_width + 4, box_y + box_height / 2,
                    x - 4, box_y + box_height / 2,
                    fill=COLORS["muted"], width=1.5, arrow="last",
                )
            canvas.create_rectangle(
                x, box_y, x + box_width, box_y + box_height,
                fill=fill, outline=outline, width=1.3,
            )
            canvas.create_text(
                x + 9, box_y + 12, text=kind, anchor="w",
                fill=main_color if endpoint else COLORS["muted"],
                font=("Segoe UI Semibold", 8),
            )
            if endpoint:
                label = str(node.get("name") or "Unknown")
                detail = "timing path endpoint metadata"
            else:
                label = str(node.get("id") or "Unknown")
                detail = str(node.get("cell_type") or "cell")
            canvas.create_text(
                x + 9, box_y + 34, text=label, anchor="w",
                fill=main_color, width=box_width - 18,
                font=("Segoe UI", 8),
            )
            if not endpoint:
                delay = node.get("incremental_delay_ns")
                delay_text = (
                    f"TRAVERSES order {node.get('order', node_index - 1)} · {float(delay):+.3f} ns"
                    if isinstance(delay, (int, float)) and math.isfinite(float(delay))
                    else f"TRAVERSES order {node.get('order', node_index - 1)}"
                )
            else:
                delay_text = detail
            canvas.create_text(
                x + 9, box_y + 57, text=delay_text, anchor="w",
                fill=main_color if endpoint else COLORS["muted"],
                font=("Segoe UI", 7),
            )

        full_wns = record.get("wns_ns")
        wns_text = f"Full-design WNS {float(full_wns):+.3f} ns" if isinstance(full_wns, (int, float)) else "Full-design WNS available in run evidence"
        self.seg_graph_caption.configure(
            text=(
                f"{graph.get('scope', 'Detailed setup path from the OpenSTA report')}  |  "
                f"{len(cells)} reported cell instances  |  {wns_text}. "
                "Cells follow SEG TRAVERSES edge order; arrows show reported path order."
            )
        )

    def _draw_ccr_cause_graph(self, record: dict[str, Any]) -> None:
        canvas = getattr(self, "ccr_graph_canvas", None)
        if canvas is None:
            return
        ccr = record.get("ccr")
        ccr = ccr if isinstance(ccr, dict) else {}
        raw_causes = ccr.get("causal_edges")
        pair_edges = [item for item in raw_causes if isinstance(item, dict)] if isinstance(raw_causes, list) else []
        raw_rankings = ccr.get("cause_rankings")
        if isinstance(raw_rankings, list):
            causes = [item for item in raw_rankings if isinstance(item, dict)]
        else:
            causes = pair_edges
        if not causes:
            status = str(ccr.get("analysis_status") or "").strip().lower()
            if record.get("diagnosis_error"):
                message = "CCR analysis failed for this iteration."
                detail = str(record.get("diagnosis_error"))
            elif not ccr and record.get("iteration", 0) not in (0, None):
                message = "CCR comparison is unavailable for this iteration."
                detail = str(record.get("detail") or "The SEG data could not support a run-to-run comparison.")
            elif not ccr:
                message = "No comparison exists for this baseline iteration."
                detail = "CCR needs a prior successful physical run with valid SEG data."
            elif status == "no_degradation" or ccr.get("degraded_paths") == 0:
                message = "No timing degradation detected."
                detail = "CCR completed; no cause ranking was needed."
            elif status == "no_candidate_causes":
                message = "Timing degradation detected; no candidate changes were found."
                detail = "The reports contain no attributable non-timing SEG changes."
            else:
                message = "Timing degradation detected; no cause ranked above threshold."
                detail = "No score is invented when CCR has insufficient supporting evidence."
            self._draw_feedback_empty(canvas, message, detail)
            self.ccr_graph_caption.configure(text=detail)
            return

        width = max(360, canvas.winfo_width())
        height = max(90, canvas.winfo_height())
        row_height = 64
        top = 8
        canvas.delete("all")
        canvas.configure(scrollregion=(0, 0, width, max(height, top + row_height * len(causes) + 4)))
        scores = [
            abs(float(item.get("score")))
            for item in causes
            if isinstance(item.get("score"), (int, float)) and math.isfinite(float(item.get("score")))
        ]
        max_score = max(scores, default=0.0)
        bar_right = width - 18
        score_width = 74
        bar_left = 14
        bar_width = max(40, bar_right - bar_left - score_width)
        for index, cause in enumerate(causes):
            y = top + index * row_height
            rank = cause.get("rank", index + 1)
            cause_text = str(cause.get("cause") or "Unspecified causal event").strip()
            score = cause.get("score")
            valid_score = isinstance(score, (int, float)) and math.isfinite(float(score))
            score_value = float(score) if valid_score else 0.0
            available_chars = max(22, int((width - score_width - 35) / 7))
            if len(cause_text) > available_chars:
                cause_text = cause_text[:available_chars - 1].rstrip() + "…"
            canvas.create_text(
                bar_left, y + 8, text=f"{rank}. {cause_text}", anchor="w",
                fill=COLORS["text"], font=("Segoe UI Semibold", 8),
            )
            score_label = f"{score_value:.3g}" if valid_score else "n/a"
            canvas.create_text(
                bar_right, y + 8, text=f"score {score_label}", anchor="e",
                fill=COLORS["muted"], font=("Segoe UI", 8),
            )
            canvas.create_rectangle(
                bar_left, y + 18, bar_left + bar_width, y + 27,
                fill=COLORS["neutral_bg"], outline="",
            )
            ratio = min(1.0, abs(score_value) / max_score) if valid_score and max_score else 0.0
            if ratio:
                canvas.create_rectangle(
                    bar_left, y + 18, bar_left + bar_width * ratio, y + 27,
                    fill=COLORS["accent"], outline="",
                )
            evidence = cause.get("evidence")
            evidence_items = [str(item).strip() for item in evidence if str(item).strip()] if isinstance(evidence, list) else []
            evidence_text = " · ".join(evidence_items[:2]) or "No supporting evidence text was recorded."
            components = cause.get("component_scores")
            if isinstance(components, dict) and components:
                component_text = "  ".join(
                    f"{name[:1].upper()} {float(value):.2f}"
                    for name, value in components.items()
                    if isinstance(value, (int, float)) and math.isfinite(float(value))
                )
            else:
                component_text = "Component scores not recorded."
            evidence_chars = max(32, int((width - 28) / 6))
            if len(evidence_text) > evidence_chars:
                evidence_text = evidence_text[:evidence_chars - 1].rstrip() + "…"
            canvas.create_text(
                bar_left, y + 39, text=component_text, anchor="w",
                fill=COLORS["muted"], font=("Segoe UI", 7),
            )
            canvas.create_text(
                bar_left, y + 54, text=evidence_text, anchor="w",
                fill=COLORS["muted"], font=("Segoe UI", 7),
            )
        ranking_label = "unique ranked change(s)" if isinstance(raw_rankings, list) else "ranked path-change edge(s)"
        self.ccr_graph_caption.configure(
            text=(
                f"{len(causes)} {ranking_label}. Bar length is relative within this iteration; "
                "scores are heuristic rankings, not probabilities or proof of causation. Scroll to inspect all causes."
            )
        )

    def _configure_metric_title(self, key: str, title: str) -> None:
        self.metric_titles[key].configure(text=title)

    @staticmethod
    def _format_ns(value: float | None) -> str:
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return "—"
        return f"{float(value):+.3f} ns"

    def _to_windows_path(self, linux_path: str) -> str:
        if not self._wsl:
            raise RuntimeError("WSL was not found.")
        return _run_wsl_path(self._wsl, linux_path, "-w")

    def open_output_folder(self) -> None:
        if not self._summary_path:
            return
        try:
            path = self._to_windows_path(str(PurePosixPath(self._summary_path).parent))
            os.startfile(path)  # type: ignore[attr-defined]
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            messagebox.showerror(APP_NAME, f"Could not open the output folder:\n{exc}", parent=self.root)

    def open_selected_artifact(self) -> None:
        selection = self.artifact_list.curselection()
        if not selection:
            return
        index = selection[0]
        if index >= len(self._artifacts):
            return
        try:
            path = self._to_windows_path(self._artifacts[index]["path"])
            os.startfile(path)  # type: ignore[attr-defined]
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            messagebox.showerror(APP_NAME, f"Could not open the selected file:\n{exc}", parent=self.root)


def main() -> None:
    root = tk.Tk()
    GLITimingClosureApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

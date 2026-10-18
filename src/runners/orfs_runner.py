"""
ORFS Runner — drives OpenROAD-flow-scripts with native WSL tools for real
synthesis → floorplan → place → CTS → route → timing analysis.

This is the bridge between GLI-FLOW's optimizer decisions and
real EDA tool execution. Each iteration:
  1. Writes a config override file with GLI-FLOW's parameter changes
  2. Runs ORFS natively (full or incremental)
  3. Captures the timing report from OpenROAD
  4. Parses it back into an SEG for the next closure iteration

Prerequisites:
  - Native OpenROAD, Yosys, and GNU Make installed
  - OpenROAD-flow-scripts cloned (via setup_openroad.sh)
  - PDK files available for the selected platform
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.seg.graph import SEGRun
from src.runners.constraint_writer import ConstraintPatch, ConstraintWriter

logger = logging.getLogger(__name__)


# ── OpenROAD timing report parser ──────────────────────────────────

def parse_openroad_timing(report_text: str) -> dict:
    """
    Parse OpenROAD/OpenSTA timing report into structured data.

    OpenSTA format differs from Vivado — it uses:
      Startpoint: reg/Q (rising edge-triggered flip-flop clocked by clk)
      Endpoint:   reg/D (rising edge-triggered flip-flop clocked by clk)
      Path Group: clk
      Path Type:  max
      Delay    Time   Description
      ...
      slack (MET/VIOLATED) value
    """
    result = {
        "wns_ns": 0.0,
        "tns_ns": 0.0,
        "num_violations": 0,
        "timing_evidence_complete": False,
        "paths": [],
        "reported_corners": [],
        "timing_data_found": False,
        "raw": report_text,
    }

    result["reported_corners"] = list(dict.fromkeys(
        match.group(1).lower()
        for match in re.finditer(
            r"(?im)^\s*Corner:\s*([A-Za-z0-9_-]+)\s*$",
            report_text,
        )
    ))

    # Preserve each path status: rounded zero-slack violations still count.
    # OpenROAD has emitted both `slack (MET) 1.23` and
    # `1.23 slack (MET)` across ORFS releases.  Accept both orders so a
    # successful older physical run cannot be mistaken for missing timing.
    slack_records: list[tuple[str, float]] = []
    for pattern in (
        re.compile(
            r"slack\s+\((?P<status>MET|VIOLATED)\)\s+"
            r"(?P<value>[-+]?\d+(?:\.\d+)?)",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?P<value>[-+]?\d+(?:\.\d+)?)\s+slack\s+"
            r"\((?P<status>MET|VIOLATED)\)",
            re.IGNORECASE,
        ),
    ):
        slack_records.extend(
            (match.group("status").upper(), float(match.group("value")))
            for match in pattern.finditer(report_text)
        )
    slacks = [slack for _, slack in slack_records]

    # Parse summary formats: wns max X.XXX, tns max X.XXX, and
    # worst slack max X.XXX.
    fmax_match = re.search(r"fmax\s*=\s*([\d.]+)", report_text, re.IGNORECASE)

    summary_wns_values = [float(value) for value in re.findall(
        r"\bwns\s+(?:max\s+)?([-]?\d+\.?\d*)", report_text, re.IGNORECASE
    )]
    summary_tns_values = [float(value) for value in re.findall(
        r"\btns\s+(?:max\s+)?([-]?\d+\.?\d*)", report_text, re.IGNORECASE
    )]
    worst_slack_values = [float(value) for value in re.findall(
        r"worst slack(?:\s+max)?\s+([-+]?\d+\.?\d*)", report_text, re.IGNORECASE
    )]
    summary_wns = min(summary_wns_values) if summary_wns_values else None
    summary_tns = min(summary_tns_values) if summary_tns_values else None
    worst_slack = min(worst_slack_values) if worst_slack_values else None

    if worst_slack is not None:
        # report_worst_slack is the full-design worst path metric. A report
        # may list only a limited number of paths, so prefer this summary.
        result["wns_ns"] = worst_slack
    elif slacks:
        result["wns_ns"] = min(slacks)
    elif summary_wns is not None:
        result["wns_ns"] = summary_wns

    if summary_tns is not None:
        # The summary covers all endpoints; listed paths may be only a
        # limited critical-path sample.
        result["tns_ns"] = summary_tns
    elif slacks:
        result["tns_ns"] = sum(slack for slack in slacks if slack < 0)

    path_violations = sum(
        1 for status, slack in slack_records
        if status == "VIOLATED" or slack < 0
    )
    setup_count_values = [int(value) for value in re.findall(
        r"setup violation count\s+(\d+)", report_text, re.IGNORECASE
    )]
    hold_count_values = [int(value) for value in re.findall(
        r"hold violation count\s+(\d+)", report_text, re.IGNORECASE
    )]
    setup_violations = max(setup_count_values) if setup_count_values else None
    hold_violations = max(hold_count_values) if hold_count_values else None
    reported_total = (
        setup_violations + hold_violations
        if setup_violations is not None and hold_violations is not None
        else 0
    )
    result["num_violations"] = max(path_violations, reported_total)
    if setup_violations is not None:
        result["setup_violation_count"] = setup_violations
    if hold_violations is not None:
        result["hold_violation_count"] = hold_violations

    if worst_slack is not None:
        result["worst_slack_ns"] = worst_slack

    # A zero WNS/TNS summary alone does not prove a constrained path was
    # analyzed. Require a path slack, nonzero slack metric, or violation.
    result["timing_data_found"] = bool(
        slack_records
        or (worst_slack is not None and worst_slack != 0.0)
        or (summary_wns is not None and summary_wns != 0.0)
        or (summary_tns is not None and summary_tns != 0.0)
        or result["num_violations"] > 0
    )
    has_wns = worst_slack is not None or summary_wns is not None or bool(slack_records)
    result["timing_evidence_complete"] = bool(
        result["timing_data_found"]
        and has_wns
        and summary_tns is not None
        and setup_violations is not None
        and hold_violations is not None
    )

    if fmax_match:
        result["fmax_mhz"] = float(fmax_match.group(1))

    # Parse path details
    path_blocks = re.split(r"(?=Startpoint:)", report_text)
    for block in path_blocks:
        if "Startpoint:" not in block:
            continue

        path = {}
        sp = re.search(r"Startpoint:\s*(\S+)", block)
        ep = re.search(r"Endpoint:\s*(\S+)", block)
        sl = re.search(
            r"(?:slack\s+\(\w+\)\s+([-+]?\d+(?:\.\d+)?)|"
            r"([-+]?\d+(?:\.\d+)?)\s+slack\s+\(\w+\))",
            block,
            re.IGNORECASE,
        )
        dp = re.search(
            r"(?:data arrival time\s+([-+]?\d+(?:\.\d+)?)|"
            r"([-+]?\d+(?:\.\d+)?)\s+data arrival time)",
            block,
            re.IGNORECASE,
        )

        if sp:
            path["source"] = sp.group(1)
        if ep:
            path["destination"] = ep.group(1)
        if sl:
            path["slack_ns"] = float(sl.group(1) or sl.group(2))
        if dp:
            path["data_arrival_ns"] = float(dp.group(1) or dp.group(2))

        # Count logic levels (cell delay lines)
        cell_lines = re.findall(r"^\s+[\d.]+\s+[\d.]+\s+\S+\s+\(.+\)$", block, re.MULTILINE)
        path["logic_levels"] = len(cell_lines)

        if path.get("slack_ns") is not None:
            result["paths"].append(path)

    return result


def extract_critical_paths(report_text: str, max_paths: int = 3) -> str:
    """Select the first worst-setup paths from a full ORFS timing report."""
    if max_paths <= 0:
        return ""

    blocks = [
        block.strip()
        for block in re.split(r"(?=^\s*Startpoint:)", report_text, flags=re.MULTILINE)
        if re.search(r"(?m)^\s*Startpoint:", block)
    ]
    typed_blocks = [
        (block, re.search(r"(?im)^\s*Path Type:\s*(\w+)", block))
        for block in blocks
    ]
    has_path_types = any(path_type for _, path_type in typed_blocks)
    selected = [
        block
        for block, path_type in typed_blocks
        if not has_path_types or (path_type and path_type.group(1).lower() in {"max", "setup"})
    ][:max_paths]

    trimmed = []
    for block in selected:
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if re.match(
                r"^\s*(?:slack\s+\((?:MET|VIOLATED)\)|"
                r"[-+]?\d+(?:\.\d+)?\s+slack\s+\((?:MET|VIOLATED)\))",
                line,
                re.IGNORECASE,
            ):
                lines = lines[:index + 1]
                break
        trimmed.append("\n".join(lines).strip())
    return "\n\n".join(block for block in trimmed if block)


def validate_sdc_text(sdc_text: str) -> str | None:
    """Return a diagnostic when an SDC cannot support a clocked PnR run."""
    if not sdc_text.strip():
        return "The supplied SDC is empty."

    # SDC uses Tcl syntax; remove whole-line and trailing Tcl comments before
    # looking for the clock command so commented examples cannot pass preflight.
    active_text = re.sub(r"(?m)(?<!\\)#.*$", "", sdc_text)
    if not re.search(r"\bcreate_clock\b", active_text, re.IGNORECASE):
        return "The supplied SDC has no active create_clock command."
    return None


MULTICORNER_CONFIG_MARKER = "# GLI-Timing Closure multi-corner libraries"
INPUT_SDC_CONFIG_MARKER = "# GLI-Timing Closure project SDC"


def make_orfs_design_nickname(
    platform: str,
    design_name: str,
    source_paths: list[str | Path],
) -> str:
    """Create a stable, GLI-owned ORFS namespace for one RTL source set."""
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", design_name).strip("_") or "design"
    identity = "\0".join([
        platform,
        design_name,
        *(str(Path(path).expanduser().resolve()) for path in sorted(source_paths, key=str)),
    ])
    suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]
    return f"gli_{slug[:40]}_{suffix}"


def parse_orfs_design_identity(config_text: str, default_platform: str) -> tuple[str, str]:
    """Return the ORFS output nickname and platform from a design config."""
    assignments = {}
    for name in ("DESIGN_NAME", "DESIGN_NICKNAME", "PLATFORM"):
        match = re.search(
            rf"(?m)^\s*(?:export\s+)?{name}\s*=\s*([^\s#]+)",
            config_text,
        )
        if match:
            assignments[name] = match.group(1)

    design_name = assignments.get("DESIGN_NAME", "unknown")
    nickname = assignments.get("DESIGN_NICKNAME", design_name)
    platform = assignments.get("PLATFORM", default_platform)
    return nickname, platform


def merge_input_sdc_config(config_text: str, sdc_path: str | Path | None) -> str:
    """Make ORFS consume the supplied SDC and remove any prior generated override."""
    if INPUT_SDC_CONFIG_MARKER in config_text:
        config_text = config_text.split(INPUT_SDC_CONFIG_MARKER, 1)[0].rstrip()
    if sdc_path is None:
        return config_text + ("\n" if config_text else "")

    path = Path(sdc_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"Supplied ORFS SDC is not a file: {path}")
    path_text = path.as_posix()
    if not re.fullmatch(r"[A-Za-z0-9_./:+-]+", path_text):
        raise ValueError(f"ORFS SDC paths cannot contain whitespace or Make syntax: {path}")

    prefix = config_text.rstrip()
    assignment = f"{INPUT_SDC_CONFIG_MARKER}\nexport SDC_FILE = {path_text}\n"
    return (prefix + "\n\n" if prefix else "") + assignment


def merge_multicorner_config(
    config_text: str,
    corner_libraries: dict[str, list[str | Path]] | None,
) -> str:
    """Replace the generated ORFS multi-corner block in a design config."""
    if MULTICORNER_CONFIG_MARKER in config_text:
        config_text = config_text.split(MULTICORNER_CONFIG_MARKER, 1)[0].rstrip()

    if not corner_libraries:
        return config_text + ("\n" if config_text else "")
    if len(corner_libraries) < 2:
        raise ValueError("At least two named Liberty corners are required for multi-corner analysis.")

    normalized: dict[str, list[str]] = {}
    for name, library_paths in corner_libraries.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Invalid ORFS timing corner name: {name!r}")
        canonical_name = name.lower()
        if canonical_name in normalized:
            raise ValueError(f"Timing corner name is repeated with different casing: {name!r}")
        resolved_paths = []
        for library in library_paths:
            path = Path(library).expanduser().resolve(strict=True)
            if not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"Timing library is missing or empty: {path}")
            if path.suffix.lower() != ".lib" and not path.name.lower().endswith(".lib.gz"):
                raise ValueError(f"Timing library must end in .lib or .lib.gz: {path}")
            path_text = path.as_posix()
            # ORFS treats corner library variables as whitespace-delimited lists.
            if not re.fullmatch(r"[A-Za-z0-9_./:+-]+", path_text):
                raise ValueError(f"Timing-library paths cannot contain whitespace or Make syntax: {path}")
            resolved_paths.append(path_text)
        if not resolved_paths:
            raise ValueError(f"Timing corner {name!r} has no Liberty libraries.")
        normalized[canonical_name] = sorted(set(resolved_paths))

    corner_names = sorted(normalized)
    lines = [MULTICORNER_CONFIG_MARKER, f"export CORNERS = {' '.join(corner_names)}"]
    for name in corner_names:
        lines.append(f"export {name.upper()}_LIB_FILES = {' '.join(normalized[name])}")

    prefix = config_text.rstrip()
    return (prefix + "\n\n" if prefix else "") + "\n".join(lines) + "\n"


# ── Config file generation ─────────────────────────────────────────

@dataclass
class ORFSConfig:
    """Complete ORFS run configuration."""
    platform: str = "sky130hd"
    design_name: str = "gcd"
    verilog_files: str = ""
    sdc_file: str = ""
    core_utilization: float = 40
    place_density: float = 0.70
    cts_buf_distance: int = 100
    max_fanout: int = 100
    clock_period_ns: float = 10.0
    extra: dict = field(default_factory=dict)

    def to_makefile(self, output_path: Path) -> Path:
        """Write as ORFS Makefile config."""
        lines = [
            f"# GLI-FLOW auto-generated ORFS config",
            f"# Design: {self.design_name} | Platform: {self.platform}",
            f"",
            f"export PLATFORM          = {self.platform}",
            f"export DESIGN_NAME       = {self.design_name}",
        ]
        if self.verilog_files:
            lines.append(f"export VERILOG_FILES     = {self.verilog_files}")
        if self.sdc_file:
            lines.append(f"export SDC_FILE          = {self.sdc_file}")

        lines.extend([
            f"",
            f"export CORE_UTILIZATION  = {int(self.core_utilization)}",
            f"export CORE_ASPECT_RATIO = 1",
            f"export CORE_MARGIN       = 2",
            f"export PLACE_DENSITY     = {self.place_density}",
            f"export CTS_BUF_DISTANCE  = {self.cts_buf_distance}",
        ])

        if self.max_fanout < 500:
            lines.append(f"export MAX_FANOUT        = {self.max_fanout}")

        for k, v in self.extra.items():
            lines.append(f"export {k} = {v}")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return output_path


def generate_override_mk(changes: dict[str, str], output_path: Path, iteration: int = 0) -> Path:
    """Write just the GLI-FLOW parameter overrides as a Makefile include."""
    lines = [
        f"# GLI-FLOW parameter overrides — iteration {iteration}",
        f"# Applied on top of the base design config",
        f"",
    ]

    # Map GLI-FLOW param names to ORFS variables
    param_map = {
        "PLACE_DENSITY": "PLACE_DENSITY",
        "CTS_BUF_DISTANCE": "CTS_BUF_DISTANCE",
        "MAX_FANOUT": "MAX_FANOUT",
        "CORE_UTILIZATION": "CORE_UTILIZATION",
        "SETUP_SLACK_MARGIN": "SETUP_SLACK_MARGIN",
        "HOLD_SLACK_MARGIN": "HOLD_SLACK_MARGIN",
        "CLOCK_PERIOD": "CLOCK_PERIOD",
        "CELL_SIZING": "ABC_AREA",
        "CTS_CLUSTER_SIZE": "CTS_CLUSTER_SIZE",
        "CTS_CLUSTER_DIAMETER": "CTS_CLUSTER_DIAMETER",
        "GRT_LAYER_ADJUSTMENTS": "GRT_LAYER_ADJUSTMENTS",
    }

    for param, value in changes.items():
        orfs_var = param_map.get(param.upper(), param.upper())
        # Special handling
        if param.upper() == "CELL_SIZING":
            value = "0" if value == "aggressive" else "1"
            orfs_var = "ABC_AREA"
        lines.append(f"export {orfs_var} = {value}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path


# ── Native ORFS runner ─────────────────────────────────────────────

@dataclass
class ORFSRunResult:
    """Result of one ORFS run."""
    success: bool
    wns_ns: float = 0.0
    tns_ns: float = 0.0
    num_violations: int = 0
    setup_violation_count: int | None = None
    hold_violation_count: int | None = None
    timing_evidence_complete: bool = False
    reported_corners: list[str] = field(default_factory=list)
    timing_report_path: str = ""
    timing_report_text: str = ""
    design_area_um2: float | None = None
    utilization_percent: float | None = None
    area_report_path: str = ""
    log: str = ""
    runtime_seconds: float = 0.0
    error: str = ""
    stage_reached: str = ""  # synth, floorplan, place, cts, route, finish

    @property
    def timing_met(self) -> bool:
        """Whether the run passed setup and hold with nonnegative slack."""
        return (
            self.success
            and self.wns_ns >= 0
            and self.tns_ns >= 0
            and self.num_violations == 0
            and self.timing_evidence_complete
            and self.setup_violation_count == 0
            and self.hold_violation_count == 0
        )


class ORFSRunner:
    """
    Runs OpenROAD-flow-scripts using native WSL tools.

    Architecture:
      - ORFS is cloned locally
      - GLI-FLOW runs use a dedicated design nickname for their staged files and outputs
      - Runs the flow with native OpenROAD, Yosys, and GNU Make
      - GLI-FLOW reads back the timing report
    """

    def __init__(
        self,
        orfs_dir: str | Path | None = None,
        workspace: str | Path = "./gli_flow_runs",
        platform: str | None = None,
        openroad_exe: str = "",
        yosys_exe: str = "",
        pdk_root: str = "",
    ):
        self.platform = platform or ""
        self._pdk_root_override = bool(pdk_root or os.environ.get("PDK_ROOT"))
        self.openroad_exe = openroad_exe or shutil.which("openroad") or "/usr/local/bin/openroad"
        preferred_yosys = Path("/mnt/d/vlsi_tools/yosys/yosys")
        self.yosys_exe = yosys_exe or (
            str(preferred_yosys) if preferred_yosys.is_file() else shutil.which("yosys") or str(preferred_yosys)
        )
        self.pdk_root = pdk_root or os.environ.get("PDK_ROOT", "")
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)

        # Find ORFS directory and load config
        if orfs_dir:
            self.orfs_dir = Path(orfs_dir).expanduser().resolve()
        else:
            self.orfs_dir = self._find_orfs()

        self.platform = self.platform or "sky130hd"
        if not self.pdk_root and self.platform.startswith("sky130"):
            default_sky130_pdk = Path("/mnt/d/vlsi_tools/open_pdks/sky130")
            if default_sky130_pdk.is_dir():
                self.pdk_root = str(default_sky130_pdk)

        self.writer = ConstraintWriter(tool="orfs")

    def _find_orfs(self) -> Path | None:
        """Auto-discover ORFS and native tool paths from project configuration."""
        config_file = Path(".gli_flow_config")
        if config_file.exists():
            requested_platform = self.platform
            orfs_path = None
            configured_platform = ""
            configured_pdk_root = ""
            for line in config_file.read_text().splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip()
                if key == "ORFS_DIR":
                    p = Path(val)
                    if p.exists():
                        orfs_path = p.expanduser().resolve()
                elif key == "OPENROAD_EXE" and val:
                    self.openroad_exe = val
                elif key == "YOSYS_EXE" and val:
                    self.yosys_exe = val
                elif key == "PDK_ROOT" and val:
                    configured_pdk_root = val
                elif key == "PLATFORM" and val and not self.platform:
                    self.platform = val
                    configured_platform = val
                elif key == "PLATFORM" and val:
                    configured_platform = val
            if not self._pdk_root_override and configured_pdk_root:
                if not requested_platform or requested_platform == configured_platform:
                    self.pdk_root = configured_pdk_root
                else:
                    # Do not silently pair a user-selected ORFS platform with
                    # the PDK_ROOT configured for a different platform.
                    self.pdk_root = ""
            if orfs_path:
                return orfs_path

        # Check common locations
        candidates = [
            Path("/mnt/d/vlsi_tools/OpenROAD-flow-scripts"),
            Path("./OpenROAD-flow-scripts"),
            Path("../OpenROAD-flow-scripts"),
            Path.home() / "OpenROAD-flow-scripts",
            Path("/opt/OpenROAD-flow-scripts"),
        ]
        for c in candidates:
            if c.exists() and (c / "flow").exists():
                return c

        return None

    def is_available(self) -> bool:
        """Return whether ORFS and the native tools required by it are present."""
        status = self.check_status()
        return bool(status["ready"])

    def check_status(self) -> dict:
        """Detailed status check."""
        status = {
            "mode": "native",
            "orfs_cloned": bool(self.orfs_dir and (self.orfs_dir / "flow" / "Makefile").is_file()),
            "openroad_available": False,
            "yosys_available": False,
            "make_available": bool(shutil.which("make")),
            "platform_available": False,
            "pdk_available": False,
            "ready": False,
        }

        status["openroad_available"] = Path(self.openroad_exe).is_file()
        status["yosys_available"] = Path(self.yosys_exe).is_file()
        status["openroad_path"] = self.openroad_exe
        status["yosys_path"] = self.yosys_exe
        status["openroad_version"] = self._tool_version([self.openroad_exe, "-version"])
        status["yosys_version"] = self._tool_version([self.yosys_exe, "-V"])
        status["openroad_runnable"] = bool(status["openroad_version"])
        yosys_version = re.search(r"Yosys\s+(\d+)\.(\d+)", status["yosys_version"])
        status["yosys_version_ok"] = bool(
            yosys_version and tuple(map(int, yosys_version.groups())) >= (0, 67)
        )
        if self.orfs_dir:
            status["orfs_dir"] = str(self.orfs_dir)
            status["platform_available"] = (self.orfs_dir / "flow" / "platforms" / self.platform).is_dir()
        pdk_path = Path(self.pdk_root).expanduser()
        status["pdk_root"] = str(pdk_path)
        if self.platform.startswith("sky130"):
            platform_dir = (
                self.orfs_dir / "flow" / "platforms" / self.platform
                if self.orfs_dir else Path()
            )
            platform_libs = list((platform_dir / "lib").glob("*.lib")) if platform_dir.is_dir() else []
            platform_lefs = (
                list((platform_dir / "lef").glob("*.lef"))
                + list((platform_dir / "lef").glob("*.tlef"))
                if platform_dir.is_dir() else []
            )
            platform_gds = list((platform_dir / "gds").glob("*.gds")) if platform_dir.is_dir() else []
            real_libs = [
                path for path in platform_libs
                if not any(token in path.name.lower() for token in ("dummy", "fakeram", "io"))
            ]
            status["pdk_available"] = bool(
                (platform_dir / "config.mk").is_file()
                and real_libs
                and any(path.suffix.lower() == ".tlef" or "tech" in path.name.lower() for path in platform_lefs)
                and any("merged" in path.name.lower() for path in platform_lefs)
                and platform_gds
            )
        else:
            platform_dir = (
                self.orfs_dir / "flow" / "platforms" / self.platform
                if self.orfs_dir else Path()
            )
            platform_libs = list((platform_dir / "lib").glob("*.lib")) if platform_dir.is_dir() else []
            platform_lefs = list((platform_dir / "lef").glob("*.lef")) if platform_dir.is_dir() else []
            status["pdk_available"] = bool(
                (platform_dir / "config.mk").is_file()
                and any("fakeram" not in path.name.lower() for path in platform_libs)
                and any("tech" in path.name.lower() for path in platform_lefs)
                and any("macro" in path.name.lower() for path in platform_lefs)
            )
        status["ready"] = all(status[key] for key in (
            "orfs_cloned", "openroad_available", "openroad_runnable", "yosys_available", "make_available",
            "yosys_version_ok", "platform_available", "pdk_available",
        ))
        return status

    @staticmethod
    def _tool_version(command: list[str]) -> str:
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=10, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        output = (result.stdout or result.stderr).strip().splitlines()
        return output[0].strip() if result.returncode == 0 and output else ""

    def run_design(
        self,
        design_config: str,
        changes: dict[str, str] | None = None,
        iteration: int = 0,
        clean: bool = False,
        timeout_minutes: int = 120,
    ) -> ORFSRunResult:
        """
        Run the full ORFS flow for a design.

        Args:
            design_config: Path to design config.mk (relative to ORFS/flow)
            changes: GLI-FLOW parameter overrides to apply
            iteration: Closure loop iteration number
            clean: If True, clean previous results first
            timeout_minutes: Max time for the run
        """
        if not self.is_available():
            status = self.check_status()
            missing = [
                name for name, key in (
                    ("ORFS source tree", "orfs_cloned"),
                    ("OpenROAD", "openroad_available"),
                    ("Yosys", "yosys_available"),
                    ("GNU Make", "make_available"),
                    (f"ORFS platform {self.platform}", "platform_available"),
                    ("PDK", "pdk_available"),
                ) if not status[key]
            ]
            return ORFSRunResult(
                success=False,
                error="Native physical-design prerequisites missing: " + ", ".join(missing),
            )

        flow_dir = self.orfs_dir / "flow"
        t0 = time.time()

        config_path = Path(design_config).expanduser()
        if not config_path.is_absolute():
            config_path = flow_dir / config_path
        try:
            config_path = config_path.resolve(strict=True)
            relative_config = config_path.relative_to(flow_dir.resolve()).as_posix()
        except (OSError, ValueError):
            return ORFSRunResult(
                success=False,
                error=f"Design config must be an existing file inside {flow_dir}: {design_config}",
            )
        if not config_path.is_file():
            return ORFSRunResult(success=False, error=f"Design config not found: {config_path}")

        # Pass each Make variable as a distinct argv item. This avoids a shell
        # parsing constraint values or a user-supplied path as a command.
        make_args = [f"DESIGN_CONFIG={relative_config}"]
        if changes:
            param_map = {
                "PLACE_DENSITY": "PLACE_DENSITY",
                "CTS_BUF_DISTANCE": "CTS_BUF_DISTANCE",
                "MAX_FANOUT": "MAX_FANOUT",
                "CORE_UTILIZATION": "CORE_UTILIZATION",
                "SETUP_SLACK_MARGIN": "SETUP_SLACK_MARGIN",
                "HOLD_SLACK_MARGIN": "HOLD_SLACK_MARGIN",
                "CLOCK_PERIOD": "CLOCK_PERIOD",
                "CELL_SIZING": "ABC_AREA",
                "CTS_CLUSTER_SIZE": "CTS_CLUSTER_SIZE",
                "CTS_CLUSTER_DIAMETER": "CTS_CLUSTER_DIAMETER",
            }
            for param, value in changes.items():
                param_name = param.upper()
                orfs_var = param_map.get(param_name, param_name)
                if param.upper() == "CELL_SIZING":
                    value = "0" if value == "aggressive" else "1"
                    orfs_var = "ABC_AREA"
                value = str(value)
                if not re.fullmatch(r"[A-Za-z0-9_./,+%:-]+", value):
                    return ORFSRunResult(
                        success=False,
                        error=f"Unsupported value for ORFS parameter {param_name}: {value!r}",
                    )
                make_args.append(f"{orfs_var}={value}")

        env_script = self.orfs_dir / "env.sh"
        if not env_script.is_file():
            return ORFSRunResult(success=False, error=f"ORFS environment script is missing: {env_script}")

        env = os.environ.copy()
        env["OPENROAD_EXE"] = self.openroad_exe
        env["YOSYS_EXE"] = self.yosys_exe
        if self.pdk_root:
            env["PDK_ROOT"] = self.pdk_root
        else:
            env.pop("PDK_ROOT", None)
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        native_shell = ["bash", "-c", 'source "$1"; shift; exec make "$@"', "gli-orfs"]

        try:
            if clean:
                clean_result = subprocess.run(
                    [*native_shell, str(env_script), f"DESIGN_CONFIG={relative_config}", "clean_all"],
                    capture_output=True,
                    text=True,
                    timeout=timeout_minutes * 60,
                    cwd=str(flow_dir),
                    env=env,
                )
                if clean_result.returncode != 0:
                    return ORFSRunResult(
                        success=False,
                        error=f"ORFS clean failed: {clean_result.stderr[-1000:]}",
                        log=(clean_result.stdout + clean_result.stderr)[-4000:],
                        runtime_seconds=time.time() - t0,
                        stage_reached="clean",
                    )

            result = subprocess.run(
                [*native_shell, str(env_script), *make_args],
                capture_output=True,
                text=True,
                timeout=timeout_minutes * 60,
                cwd=str(flow_dir),
                env=env,
            )

            elapsed = time.time() - t0

            if result.returncode != 0:
                # Try to identify which stage failed
                stage = self._identify_failed_stage(result.stdout + result.stderr)

                return ORFSRunResult(
                    success=False,
                    error=f"ORFS failed at {stage}: {(result.stderr or result.stdout)[-1000:]}",
                    log=(result.stdout + result.stderr)[-4000:],
                    runtime_seconds=elapsed,
                    stage_reached=stage,
                )

            # Find and parse timing report
            timing = self._find_timing_report(flow_dir, relative_config)
            if not timing.get("timing_data_found"):
                return ORFSRunResult(
                    success=False,
                    error="ORFS exited successfully but no parseable timing metrics were found.",
                    timing_report_path=timing.get("path", ""),
                    timing_report_text=timing.get("text", ""),
                    log=(result.stdout + result.stderr)[-4000:],
                    runtime_seconds=elapsed,
                    stage_reached="finish",
                )

            physical_area = self._find_physical_area(flow_dir, relative_config)
            return ORFSRunResult(
                success=True,
                wns_ns=timing.get("wns_ns", 0.0),
                tns_ns=timing.get("tns_ns", 0.0),
                num_violations=timing.get("num_violations", 0),
                setup_violation_count=timing.get("setup_violation_count"),
                hold_violation_count=timing.get("hold_violation_count"),
                timing_evidence_complete=timing.get("timing_evidence_complete", False),
                reported_corners=timing.get("reported_corners", []),
                timing_report_path=timing.get("path", ""),
                timing_report_text=timing.get("text", ""),
                design_area_um2=physical_area.get("design_area_um2"),
                utilization_percent=physical_area.get("utilization_percent"),
                area_report_path=physical_area.get("path", ""),
                log=(result.stdout + result.stderr)[-4000:],
                runtime_seconds=elapsed,
                stage_reached="finish",
            )

        except FileNotFoundError:
            return ORFSRunResult(
                success=False,
                error="A native ORFS prerequisite was not found. Check setup_openroad.sh and WSL PATH.",
            )
        except subprocess.TimeoutExpired:
            return ORFSRunResult(
                success=False,
                error=f"ORFS timed out after {timeout_minutes} minutes",
                runtime_seconds=timeout_minutes * 60,
            )
        except OSError as exc:
            return ORFSRunResult(success=False, error=f"Could not start native ORFS: {exc}")

    def launch_gui(self, design_config: str, stage: str = "auto") -> None:
        """Open OpenROAD GUI with the design database from a given stage."""
        flow_dir = self.orfs_dir / "flow"
        config_path = flow_dir / design_config
        nickname, platform = parse_orfs_design_identity(
            config_path.read_text() if config_path.exists() else "",
            self.platform,
        )

        result_dir = flow_dir / "results" / platform / nickname / "base"

        # Find the best available .odb — prefer final, fall back to routed
        odb_file = None
        if stage != "auto":
            candidate = result_dir / f"{stage}.odb"
            if candidate.exists() and candidate.stat().st_size > 100:
                odb_file = candidate

        if odb_file is None:
            # Try stages in order of preference (latest first)
            for s in ["6_final", "6_1_fill", "5_route", "5_3_fillcell", "5_2_route",
                       "4_cts", "3_place", "2_floorplan", "1_synth"]:
                candidate = result_dir / f"{s}.odb"
                if candidate.exists() and candidate.stat().st_size > 100:
                    odb_file = candidate
                    break

        if odb_file is None:
            # Last resort: any .odb with nonzero size
            candidates = [f for f in sorted(result_dir.glob("*.odb"))
                         if f.stat().st_size > 100] if result_dir.exists() else []
            if candidates:
                odb_file = candidates[-1]
            else:
                print(f"  \033[91m✗\033[0m No .odb file found in {result_dir}")
                return

        openroad_exe = self.openroad_exe or "openroad"
        print(f"  \033[96m⬡\033[0m Launching OpenROAD GUI: {odb_file.name} ({odb_file.stat().st_size // 1024}KB)")
        # Launch GUI as a detached subprocess so it doesn't block the flow
        env = os.environ.copy()
        try:
            subprocess.Popen(
                [openroad_exe, "-gui", str(odb_file)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
                env=env,
            )
        except Exception as e:
            print(f"  \033[91m✗\033[0m GUI launch failed: {e}")

    def _find_timing_report(self, flow_dir: Path, design_config: str) -> dict:
        """Find and parse the timing report from ORFS results."""
        # ORFS puts results in results/<platform>/<design>/base/
        # Parse design_config to find design name
        config_path = flow_dir / design_config
        nickname, platform = parse_orfs_design_identity(
            config_path.read_text() if config_path.exists() else "",
            self.platform,
        )

        # Search for timing reports
        result_dir = flow_dir / "results" / platform / nickname / "base"
        report_patterns = [
            "6_report.rpt",           # Final timing report
            "6_final_report.rpt",
            "*final*.rpt",
            "*timing*.rpt",
            "*.rpt",
        ]

        for pattern in report_patterns:
            rpts = sorted(result_dir.glob(pattern)) if result_dir.exists() else []
            if rpts:
                rpt_path = rpts[-1]  # Latest
                rpt_text = rpt_path.read_text(errors="replace")
                parsed = parse_openroad_timing(rpt_text)
                parsed["path"] = str(rpt_path)
                parsed["text"] = rpt_text
                return parsed

        # Also check reports directory (ORFS puts timing reports here)
        report_dir = flow_dir / "reports" / platform / nickname / "base"
        if report_dir.exists():
            # Prefer later stages (routing > CTS > placement) for timing accuracy
            for pattern in ["6_finish.rpt", "5_global_route.rpt", "4_cts_final.rpt",
                            "*finish*.rpt", "*route*.rpt", "*.rpt"]:
                rpts = sorted(report_dir.glob(pattern))
                for rpt_path in rpts:
                    rpt_text = rpt_path.read_text(errors="replace")
                    if "slack" in rpt_text.lower() or "wns" in rpt_text.lower():
                        parsed = parse_openroad_timing(rpt_text)
                        parsed["path"] = str(rpt_path)
                        parsed["text"] = rpt_text
                        return parsed

        # Also check logs directory
        log_dir = flow_dir / "logs" / platform / nickname / "base"
        if log_dir.exists():
            for rpt in sorted(log_dir.glob("6_*.log")):
                text = rpt.read_text(errors="replace")
                if "slack" in text.lower():
                    parsed = parse_openroad_timing(text)
                    if parsed["wns_ns"] != 0:
                        parsed["path"] = str(rpt)
                        parsed["text"] = text
                        return parsed

        return {"wns_ns": 0.0, "tns_ns": 0.0, "path": "", "text": ""}

    def _find_physical_area(self, flow_dir: Path, design_config: str) -> dict:
        """Read placed standard-cell area and utilization from a physical log."""
        config_path = flow_dir / design_config
        nickname, platform = parse_orfs_design_identity(
            config_path.read_text() if config_path.exists() else "",
            self.platform,
        )
        log_dir = flow_dir / "logs" / platform / nickname / "base"
        if not log_dir.is_dir():
            return {}

        preferred = [
            log_dir / "6_report.log",
            log_dir / "5_2_route.log",
            log_dir / "5_1_grt.log",
            log_dir / "4_1_cts.log",
            log_dir / "3_5_place_dp.log",
        ]
        candidates = [path for path in preferred if path.is_file()]
        candidates.extend(
            path for path in sorted(log_dir.glob("*.log"), reverse=True)
            if path not in candidates
        )
        pattern = re.compile(
            r"design\s+area\s+([0-9.eE+-]+)\s+(?:u|um|µm|μm)\^?2"
            r"(?:\s+([0-9.eE+-]+)%\s+utilization)?",
            re.IGNORECASE,
        )
        for path in candidates:
            text = path.read_text(errors="replace")
            matches = list(pattern.finditer(text))
            if not matches:
                continue
            match = matches[-1]
            return {
                "design_area_um2": float(match.group(1)),
                "utilization_percent": (
                    float(match.group(2)) if match.group(2) is not None else None
                ),
                "path": str(path),
            }
        return {}

    def _identify_failed_stage(self, output: str) -> str:
        """Identify which ORFS stage failed from the log."""
        stages = [
            ("6_report", "finish"),
            ("5_route", "route"),
            ("4_cts", "cts"),
            ("3_place", "place"),
            ("2_floorplan", "floorplan"),
            ("1_synth", "synth"),
        ]
        for marker, name in stages:
            if marker in output:
                return name
        return "unknown"

    def get_available_designs(self) -> list[str]:
        """List designs available in ORFS for this platform."""
        if not self.orfs_dir:
            return []

        design_dir = self.orfs_dir / "flow" / "designs" / self.platform
        if not design_dir.exists():
            return []

        designs = []
        for d in sorted(design_dir.iterdir()):
            if d.is_dir() and (d / "config.mk").exists():
                designs.append(d.name)
        return designs

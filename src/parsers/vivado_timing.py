"""
Vivado Timing Report Parser — extracts structured data from real Vivado reports.

Parses both:
  - report_timing (detailed path reports)
  - report_timing_summary (design-level WNS/TNS/WHS)

Builds a structured representation that the reasoning engine can analyze.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CellOnPath:
    """A single cell/element on a timing path with its physical location."""
    location: str               # SLICE_X54Y24, etc.
    cell_type: str              # FDRE, LUT6, CARRY4, RAMD32, etc.
    prop_type: str              # Prop_fdre_C_Q, Prop_lut6_I5_O, etc.
    incr_ns: float              # Incremental delay (ns)
    path_ns: float              # Cumulative path delay (ns)
    edge: str                   # "r" (rising) or "f" (falling)
    instance: str               # Full hierarchical instance name
    x: int | None = None        # Parsed X coordinate from SLICE_XnYm
    y: int | None = None        # Parsed Y coordinate


@dataclass
class NetOnPath:
    """A net (wire) segment between cells on a timing path."""
    name: str                   # Net name
    fanout: int                 # Fan-out count
    route_type: str             # "routed", "unset", etc.
    delay_ns: float             # Net delay (ns)
    cumulative_ns: float        # Cumulative path delay after this net


@dataclass
class TimingPathDetail:
    """A complete parsed timing path with full structural detail."""
    slack_ns: float
    status: str                 # "MET" or "VIOLATED"
    source: str                 # Source cell/pin
    destination: str            # Destination cell/pin
    path_group: str             # Clock group name
    path_type: str              # "Setup" or "Hold"
    requirement_ns: float       # Clock period requirement
    data_path_delay_ns: float
    logic_delay_ns: float
    route_delay_ns: float
    logic_pct: float            # Logic delay as % of total
    route_pct: float            # Route delay as % of total
    logic_levels: int
    cell_type_counts: dict[str, int] = field(default_factory=dict)  # {LUT6: 11, CARRY4: 6, ...}
    clock_skew_ns: float = 0.0
    clock_uncertainty_ns: float = 0.0

    # Detailed path elements
    cells: list[CellOnPath] = field(default_factory=list)
    nets: list[NetOnPath] = field(default_factory=list)

    # Derived analysis (computed after parsing)
    max_net_delay_ns: float = 0.0
    max_net_fanout: int = 0
    worst_net_name: str = ""
    placement_span_x: int = 0   # Max X distance between cells
    placement_span_y: int = 0   # Max Y distance
    high_fanout_nets: list[NetOnPath] = field(default_factory=list)  # Nets with fanout > 20

    def compute_derived(self):
        """Compute derived analysis metrics from parsed path data."""
        if self.nets:
            worst = max(self.nets, key=lambda n: n.delay_ns)
            self.max_net_delay_ns = worst.delay_ns
            self.worst_net_name = worst.name
            self.max_net_fanout = max(n.fanout for n in self.nets)
            self.high_fanout_nets = [n for n in self.nets if n.fanout > 20]

        xs = [c.x for c in self.cells if c.x is not None]
        ys = [c.y for c in self.cells if c.y is not None]
        if xs:
            self.placement_span_x = max(xs) - min(xs)
        if ys:
            self.placement_span_y = max(ys) - min(ys)


@dataclass
class TimingSummary:
    """Design-level timing summary from report_timing_summary."""
    wns_ns: float = 0.0
    tns_ns: float = 0.0
    tns_failing_endpoints: int = 0
    tns_total_endpoints: int = 0
    whs_ns: float = 0.0
    ths_ns: float = 0.0
    ths_failing_endpoints: int = 0
    wpws_ns: float = 0.0
    clock_name: str = ""
    clock_period_ns: float = 0.0
    clock_frequency_mhz: float = 0.0
    methodology_violations: dict[str, int] = field(default_factory=dict)
    timing_met: bool = False


def parse_timing_summary(text: str) -> TimingSummary:
    """Parse a Vivado report_timing_summary output."""
    summary = TimingSummary()

    # Parse WNS/TNS line
    # WNS(ns)  TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints  WHS(ns)  ...
    wns_pattern = re.compile(
        r'\s+([-\d.]+)\s+([-\d.]+)\s+(\d+)\s+(\d+)\s+'
        r'([-\d.]+)\s+([-\d.]+)\s+(\d+)\s+(\d+)\s+'
        r'([-\d.]+)\s+([-\d.]+)\s+(\d+)\s+(\d+)'
    )
    for line in text.split('\n'):
        m = wns_pattern.match(line)
        if m:
            summary.wns_ns = float(m.group(1))
            summary.tns_ns = float(m.group(2))
            summary.tns_failing_endpoints = int(m.group(3))
            summary.tns_total_endpoints = int(m.group(4))
            summary.whs_ns = float(m.group(5))
            summary.ths_ns = float(m.group(6))
            summary.ths_failing_endpoints = int(m.group(7))
            summary.wpws_ns = float(m.group(9))
            break

    # Parse clock info
    clock_pattern = re.compile(
        r'(\w+)\s+\{[\d.]+ [\d.]+\}\s+([\d.]+)\s+([\d.]+)'
    )
    for line in text.split('\n'):
        m = clock_pattern.search(line)
        if m:
            summary.clock_name = m.group(1)
            summary.clock_period_ns = float(m.group(2))
            summary.clock_frequency_mhz = float(m.group(3))
            break

    # Parse methodology violations
    meth_pattern = re.compile(r'([\w-]+)\s+Warning\s+(.+?)\s{2,}(\d+)')
    for line in text.split('\n'):
        m = meth_pattern.search(line)
        if m:
            summary.methodology_violations[m.group(1)] = int(m.group(3))

    summary.timing_met = summary.wns_ns >= 0 and summary.whs_ns >= 0
    return summary


def parse_timing_path(text: str) -> list[TimingPathDetail]:
    """
    Parse one or more timing paths from a Vivado report_timing output.

    Returns a list of TimingPathDetail objects.
    """
    paths = []

    # Split into individual path blocks
    path_blocks = re.split(r'(?=Slack \((?:MET|VIOLATED)\))', text)

    for block in path_blocks:
        if 'Slack' not in block:
            continue

        path = _parse_single_path(block)
        if path:
            path.compute_derived()
            paths.append(path)

    return paths


def _parse_single_path(block: str) -> TimingPathDetail | None:
    """Parse a single timing path block."""

    # Extract slack
    slack_match = re.search(r'Slack \((MET|VIOLATED)\)\s*:\s+([-\d.]+)ns', block)
    if not slack_match:
        return None

    status = slack_match.group(1)
    slack = float(slack_match.group(2))

    # Extract header fields
    source = _extract_field(block, 'Source:')
    destination = _extract_field(block, 'Destination:')
    path_group = _extract_field(block, 'Path Group:')
    path_type_raw = _extract_field(block, 'Path Type:')
    path_type = "setup" if "Setup" in path_type_raw else "hold"

    # Requirement
    req_match = re.search(r'Requirement:\s+([\d.]+)ns', block)
    requirement = float(req_match.group(1)) if req_match else 0.0

    # Data path delay breakdown
    delay_match = re.search(
        r'Data Path Delay:\s+([\d.]+)ns\s+\(logic ([\d.]+)ns \(([\d.]+)%\)\s+'
        r'route ([\d.]+)ns \(([\d.]+)%\)\)',
        block
    )
    if delay_match:
        data_delay = float(delay_match.group(1))
        logic_delay = float(delay_match.group(2))
        logic_pct = float(delay_match.group(3))
        route_delay = float(delay_match.group(4))
        route_pct = float(delay_match.group(5))
    else:
        data_delay = logic_delay = route_delay = logic_pct = route_pct = 0.0

    # Logic levels
    levels_match = re.search(r'Logic Levels:\s+(\d+)\s+\((.+?)\)', block)
    logic_levels = int(levels_match.group(1)) if levels_match else 0
    cell_counts = {}
    if levels_match:
        for part in levels_match.group(2).split():
            cm = re.match(r'(\w+)=(\d+)', part)
            if cm:
                cell_counts[cm.group(1)] = int(cm.group(2))

    # Clock skew
    skew_match = re.search(r'Clock Path Skew:\s+([-\d.]+)ns', block)
    skew = float(skew_match.group(1)) if skew_match else 0.0

    uncertainty_match = re.search(r'Clock Uncertainty:\s+([-\d.]+)ns', block)
    uncertainty = float(uncertainty_match.group(1)) if uncertainty_match else 0.0

    path = TimingPathDetail(
        slack_ns=slack,
        status=status,
        source=source,
        destination=destination,
        path_group=path_group,
        path_type=path_type,
        requirement_ns=requirement,
        data_path_delay_ns=data_delay,
        logic_delay_ns=logic_delay,
        route_delay_ns=route_delay,
        logic_pct=logic_pct,
        route_pct=route_pct,
        logic_levels=logic_levels,
        cell_type_counts=cell_counts,
        clock_skew_ns=skew,
        clock_uncertainty_ns=uncertainty,
    )

    # Parse the detailed path table
    _parse_path_elements(block, path)

    return path


def _parse_path_elements(block: str, path: TimingPathDetail) -> None:
    """Parse individual cells and nets from the path table."""

    # Match cell lines: SLICE_XnYm  CELLTYPE (Prop_...)  delay  cumulative  edge  instance
    cell_pattern = re.compile(
        r'(SLICE_X\d+Y\d+)\s+(\w+)\s+'
        r'(?:\((\w+)\)\s+)?'
        r'([\d.]+)\s+([\d.]+)\s+([rf])\s+'
        r'(\S+)'
    )

    # Match net lines: net (fo=N, routed)  delay  cumulative  name
    net_pattern = re.compile(
        r'net \(fo=(\d+),\s*(\w+)\)\s+([\d.]+)\s+([\d.]+)\s+(\S+)'
    )

    # Location pattern
    loc_pattern = re.compile(r'SLICE_X(\d+)Y(\d+)')

    for line in block.split('\n'):
        # Try cell match
        cm = cell_pattern.search(line)
        if cm:
            loc = cm.group(1)
            lm = loc_pattern.match(loc)
            x = int(lm.group(1)) if lm else None
            y = int(lm.group(2)) if lm else None

            cell = CellOnPath(
                location=loc,
                cell_type=cm.group(2),
                prop_type=cm.group(3) or "",
                incr_ns=float(cm.group(4)),
                path_ns=float(cm.group(5)),
                edge=cm.group(6),
                instance=cm.group(7),
                x=x, y=y,
            )
            path.cells.append(cell)
            continue

        # Try net match
        nm = net_pattern.search(line)
        if nm:
            net = NetOnPath(
                name=nm.group(5),
                fanout=int(nm.group(1)),
                route_type=nm.group(2),
                delay_ns=float(nm.group(3)),
                cumulative_ns=float(nm.group(4)),
            )
            path.nets.append(net)


def _extract_field(text: str, field_name: str) -> str:
    """Extract a named field value from the report header."""
    pattern = re.compile(rf'{re.escape(field_name)}\s+(.+?)(?:\n|$)')
    m = pattern.search(text)
    return m.group(1).strip() if m else ""


def load_and_parse_report(filepath: str | Path) -> dict:
    """
    Load a Vivado timing report file and return parsed data.

    Auto-detects whether it's a timing_summary or timing path report.
    """
    filepath = Path(filepath)
    text = filepath.read_text(encoding='utf-8', errors='replace')

    result = {"file": str(filepath), "type": "unknown"}

    if "Timing Summary Report" in text or "report_timing_summary" in text:
        result["type"] = "timing_summary"
        result["summary"] = parse_timing_summary(text)

    if "Slack (MET)" in text or "Slack (VIOLATED)" in text:
        result["type"] = "timing_paths" if result["type"] == "unknown" else "combined"
        result["paths"] = parse_timing_path(text)

    return result

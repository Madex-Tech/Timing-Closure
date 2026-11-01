"""Parse timing paths and summary metrics from OpenSTA/OpenROAD reports."""

from __future__ import annotations

import re
from pathlib import Path

from src.parsers.vivado_timing import (
    CellOnPath,
    NetOnPath,
    TimingPathDetail,
    TimingSummary,
)


_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


def parse_opensta_report(text: str) -> dict:
    """Return parsed timing paths and summary metrics found in *text*.

    Supports both OpenSTA's ``8.81 slack (MET)`` path output and reports that
    put the value after the status, such as ``slack (MET) 8.81``. Summary
    metrics are only parsed from anchored WNS/TNS records, so words in section
    headers and horizontal dividers cannot be mistaken for numbers.
    """
    result: dict = {"type": "timing_paths", "paths": []}

    seen_paths: set[tuple] = set()
    for block in re.split(r"(?=^Startpoint:\s*)", text, flags=re.MULTILINE):
        if not re.search(r"(?m)^Startpoint:\s*\S+", block):
            continue
        path_detail = _parse_single_opensta_path(block)
        if path_detail is not None:
            # Endpoints and slack alone do not identify a path: parallel
            # structural paths can share both. Deduplicate only repeated
            # records with the same group, type, ordered cell arcs, and nets.
            key = (
                path_detail.source,
                path_detail.destination,
                path_detail.path_group,
                path_detail.path_type,
                round(path_detail.slack_ns, 9),
                tuple(
                    (cell.instance, cell.cell_type, cell.edge, round(cell.incr_ns, 9))
                    for cell in path_detail.cells
                ),
                tuple(
                    (net.name, net.fanout, round(net.delay_ns, 9))
                    for net in path_detail.nets
                ),
            )
            if key in seen_paths:
                continue
            seen_paths.add(key)
            path_detail.compute_derived()
            result["paths"].append(path_detail)

    summary = _parse_opensta_summary(text)
    worst_slack = re.search(
        rf"(?im)^\s*worst\s+slack\s+max\s+({_NUMBER})(?:\s*(?:ns|ps))?\s*$",
        text,
    )
    if summary is not None and worst_slack:
        summary.wns_ns = float(worst_slack.group(1))
        summary.timing_met = summary.wns_ns >= 0
    if summary is not None:
        result["summary"] = summary
    return result


def _parse_opensta_summary(text: str) -> TimingSummary | None:
    """Extract WNS/TNS only from complete metric lines."""
    summary = TimingSummary()
    found = False
    for metric in ("wns", "tns"):
        match = re.search(
            rf"(?im)^\s*{metric}\s+(?:max|min)\s+({_NUMBER})(?:\s*(?:ns|ps))?\s*$",
            text,
        )
        if not match:
            match = re.search(
                rf"(?im)^\s*{metric}\s*[:=]\s*({_NUMBER})(?:\s*(?:ns|ps))?\s*$",
                text,
            )
        if match:
            value = float(match.group(1))
            if metric == "wns":
                summary.wns_ns = value
            else:
                summary.tns_ns = value
            found = True

    if not found:
        return None
    summary.timing_met = summary.wns_ns >= 0
    return summary


def _parse_single_opensta_path(block: str) -> TimingPathDetail | None:
    """Parse one Startpoint-to-slack block, skipping blocks without slack."""
    source_match = re.search(r"(?m)^Startpoint:\s+(\S+)", block)
    dest_match = re.search(r"(?m)^Endpoint:\s+(\S+)", block)
    if not source_match or not dest_match:
        return None

    slack_match = re.search(
        rf"(?im)^\s*slack\s*\((MET|VIOLATED)\)\s*:?\s*({_NUMBER})\s*(?:ns)?\s*$",
        block,
    )
    if slack_match:
        status, slack = slack_match.group(1).upper(), float(slack_match.group(2))
    else:
        slack_match = re.search(
            rf"(?im)^\s*({_NUMBER})\s+slack\s*\((MET|VIOLATED)\)\s*$",
            block,
        )
        if not slack_match:
            return None
        slack = float(slack_match.group(1))
        status = slack_match.group(2).upper()

    group_match = re.search(r"(?m)^Path Group:\s+(\S+)", block)
    type_match = re.search(r"(?m)^Path Type:\s+(\S+)", block)
    required_match = re.findall(
        rf"(?im)^\s*({_NUMBER})\s+data required time\b", block
    )
    arrival_match = re.findall(
        rf"(?im)^\s*({_NUMBER})\s+data arrival time\b", block
    )
    requirement_ns = float(required_match[-1]) if required_match else 0.0
    data_path_delay_ns = float(arrival_match[0]) if arrival_match else 0.0

    path = TimingPathDetail(
        slack_ns=slack,
        status=status,
        source=source_match.group(1),
        destination=dest_match.group(1),
        path_group=group_match.group(1) if group_match else "default",
        path_type=type_match.group(1).lower() if type_match else "max",
        requirement_ns=requirement_ns,
        data_path_delay_ns=data_path_delay_ns,
        logic_delay_ns=0.0,
        route_delay_ns=0.0,
        logic_pct=0.0,
        route_pct=0.0,
        logic_levels=0,
    )
    _parse_opensta_elements(block, path)
    return path


def _parse_opensta_elements(block: str, path: TimingPathDetail) -> None:
    """Extract cell and net names from the data portion of an OpenSTA path.

    The report contains launch/capture clock rows as well as the data path.
    Restricting extraction to rows between the named startpoint and endpoint
    avoids accidentally including clock-tree cells in the data-path graph.
    Table divider and summary rows are ignored unless they match a real timing
    row, so their dash characters are never sent to numeric conversions.
    """
    data_section = re.split(r"(?im)^\s*data arrival time\b", block, maxsplit=1)[0]
    lines = data_section.splitlines()
    def row_pin(line: str) -> str | None:
        match = re.search(r"\s[<>^v]\s+(\S+)\s+\([^)]+\)\s*$", line)
        return match.group(1) if match else None

    def matches_path_object(pin_name: str | None, object_name: str) -> bool:
        return bool(pin_name and (pin_name == object_name or pin_name.startswith(object_name + "/")))

    start_index = next(
        (i for i, line in enumerate(lines) if matches_path_object(row_pin(line), path.source)),
        None,
    )
    if start_index is None:
        return
    end_index = next(
        (
            i for i in range(start_index + 1, len(lines))
            if matches_path_object(row_pin(lines[i]), path.destination)
        ),
        None,
    )
    if end_index is None:
        return

    previous_fanout = 0
    for line in lines[start_index : end_index + 1]:
        arrow_match = re.search(r"\s([<>^v])\s+(\S+)\s+\(([^()]*)\)\s*$", line)
        if arrow_match:
            edge, pin_name, kind = arrow_match.groups()
            numeric_columns = re.findall(_NUMBER, line[: arrow_match.start()])
            if numeric_columns:
                try:
                    fanout_candidate = float(numeric_columns[0])
                    if fanout_candidate.is_integer() and fanout_candidate >= 0:
                        previous_fanout = int(fanout_candidate)
                except (ValueError, OverflowError):
                    previous_fanout = 0

            kind_lower = kind.strip().lower()
            if kind_lower == "net":
                path.nets.append(
                    NetOnPath(
                        name=pin_name,
                        fanout=previous_fanout,
                        route_type="reported",
                        delay_ns=0.0,
                        cumulative_ns=0.0,
                    )
                )
                continue
            if kind_lower in {"in", "out", "input", "output"} or pin_name.lower() == "clock":
                continue

            instance = pin_name.rsplit("/", 1)[0] if "/" in pin_name else pin_name
            path.cells.append(
                CellOnPath(
                    location="UNPLACED",
                    cell_type=kind.strip(),
                    prop_type="timing_arc",
                    incr_ns=float(numeric_columns[-2]) if len(numeric_columns) >= 2 else 0.0,
                    path_ns=float(numeric_columns[-1]) if numeric_columns else 0.0,
                    edge="r" if edge in {"^", ">"} else "f",
                    instance=instance,
                )
            )
            path.logic_levels += 1
            continue

        # Net names appear on their own indented line in the same report table.
        net_match = re.match(r"^\s*(\S+)\s+\(net\)\s*$", line)
        if net_match:
            path.nets.append(
                NetOnPath(
                    name=net_match.group(1),
                    fanout=previous_fanout,
                    route_type="reported",
                    delay_ns=0.0,
                    cumulative_ns=0.0,
                )
            )

    # OpenSTA prints separate input-pin and output-pin rows for a traversed
    # standard cell. They share the instance name; only the output row usually
    # carries the cell arc delay. Collapse adjacent rows into one physical cell
    # so SEG paths and logic-level counts reflect cells, not timing-table rows.
    collapsed_cells: list[CellOnPath] = []
    for cell in path.cells:
        if (
            collapsed_cells
            and collapsed_cells[-1].instance == cell.instance
            and collapsed_cells[-1].cell_type == cell.cell_type
        ):
            previous = collapsed_cells[-1]
            previous.incr_ns += cell.incr_ns
            previous.path_ns = cell.path_ns
            previous.edge = cell.edge
        else:
            collapsed_cells.append(cell)
    path.cells = collapsed_cells
    path.logic_levels = len(collapsed_cells)
    path.cell_type_counts = {}
    for cell in collapsed_cells:
        path.cell_type_counts[cell.cell_type] = path.cell_type_counts.get(cell.cell_type, 0) + 1


def load_and_parse_opensta(filepath: str | Path) -> dict:
    filepath = Path(filepath)
    text = filepath.read_text(encoding="utf-8", errors="replace")
    result = parse_opensta_report(text)
    result["file"] = str(filepath)
    return result

"""
RTL Analyzer — Runs individual parameter analysis on RTL (.sv/.v) files.

Uses Yosys for synthesis and stat extraction, then analyzes:
  1. Fanout distribution
  2. Logic depth profiling
  3. Resource utilization estimation
  4. Critical path identification

Each test runs independently so results can be combined by the AI inference engine.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# ── Data classes for analysis results ──────────────────────────────

@dataclass
class FanoutEntry:
    net_name: str
    fanout: int
    driver_cell: str = ""
    module: str = ""


@dataclass
class FanoutAnalysis:
    """Fanout distribution across the design."""
    total_nets: int = 0
    max_fanout: int = 0
    avg_fanout: float = 0.0
    high_fanout_nets: list[FanoutEntry] = field(default_factory=list)  # fanout > threshold
    distribution: dict[str, int] = field(default_factory=dict)  # bucket → count
    threshold: int = 16

    def summary(self) -> str:
        hf = len(self.high_fanout_nets)
        return (
            f"Nets: {self.total_nets} | Max fanout: {self.max_fanout} | "
            f"Avg: {self.avg_fanout:.1f} | High-fanout (>{self.threshold}): {hf}"
        )


@dataclass
class LogicDepthAnalysis:
    """Logic depth profiling — longest combinational paths."""
    max_depth: int = 0
    avg_depth: float = 0.0
    deep_paths: list[dict] = field(default_factory=list)  # {from, to, depth, delay_ns}
    depth_histogram: dict[int, int] = field(default_factory=dict)

    def summary(self) -> str:
        return f"Max depth: {self.max_depth} levels | Avg: {self.avg_depth:.1f}"


@dataclass
class ResourceEstimate:
    """Resource utilization from synthesis."""
    num_cells: int = 0
    num_wires: int = 0
    num_flops: int = 0
    num_luts: int = 0
    num_muxes: int = 0
    num_memories: int = 0
    memory_bits: int = 0
    num_dsps: int = 0
    area_um2: float = 0.0
    cell_breakdown: dict[str, int] = field(default_factory=dict)
    module_breakdown: dict[str, dict] = field(default_factory=dict)

    def summary(self) -> str:
        return (
            f"Cells: {self.num_cells} | FFs: {self.num_flops} | "
            f"Wires: {self.num_wires} | Memories: {self.num_memories} ({self.memory_bits} bits)"
        )


@dataclass
class CriticalPathInfo:
    """Single critical path from STA."""
    startpoint: str = ""
    endpoint: str = ""
    delay_ns: float = 0.0
    slack_ns: float = 0.0
    depth: int = 0
    path_type: str = ""  # setup/hold
    cells: list[str] = field(default_factory=list)


@dataclass
class CriticalPathAnalysis:
    """Critical path identification from OpenSTA."""
    clock_period_ns: float = 0.0
    wns_ns: float = 0.0
    tns_ns: float = 0.0
    num_violations: int = 0
    paths: list[CriticalPathInfo] = field(default_factory=list)
    timing_met: bool = False

    def summary(self) -> str:
        status = "MET" if self.timing_met else "VIOLATED"
        return (
            f"WNS: {self.wns_ns:+.3f}ns | TNS: {self.tns_ns:+.3f}ns | "
            f"Violations: {self.num_violations} | Status: {status}"
        )


@dataclass
class RTLAnalysisResult:
    """Combined results from all parameter analyses."""
    design_name: str = ""
    top_module: str = ""
    rtl_files: list[str] = field(default_factory=list)
    fanout: Optional[FanoutAnalysis] = None
    logic_depth: Optional[LogicDepthAnalysis] = None
    resources: Optional[ResourceEstimate] = None
    critical_paths: Optional[CriticalPathAnalysis] = None
    synthesis_log: str = ""
    errors: list[str] = field(default_factory=list)
    netlist_path: str = ""

    def to_dict(self) -> dict:
        """Serialize for AI inference input."""
        d = {
            "design_name": self.design_name,
            "top_module": self.top_module,
            "rtl_files": self.rtl_files,
            "errors": self.errors,
        }
        if self.fanout:
            d["fanout"] = {
                "total_nets": self.fanout.total_nets,
                "max_fanout": self.fanout.max_fanout,
                "avg_fanout": self.fanout.avg_fanout,
                "high_fanout_count": len(self.fanout.high_fanout_nets),
                "high_fanout_nets": [
                    {"net": e.net_name, "fanout": e.fanout, "driver": e.driver_cell}
                    for e in self.fanout.high_fanout_nets[:20]
                ],
                "distribution": self.fanout.distribution,
            }
        if self.logic_depth:
            d["logic_depth"] = {
                "max_depth": self.logic_depth.max_depth,
                "avg_depth": self.logic_depth.avg_depth,
                "deep_paths": self.logic_depth.deep_paths[:10],
                "histogram": self.logic_depth.depth_histogram,
            }
        if self.resources:
            r = self.resources
            d["resources"] = {
                "num_cells": r.num_cells,
                "num_wires": r.num_wires,
                "num_flops": r.num_flops,
                "num_luts": r.num_luts,
                "num_muxes": r.num_muxes,
                "num_memories": r.num_memories,
                "memory_bits": r.memory_bits,
                "area_um2": r.area_um2,
                "cell_breakdown": r.cell_breakdown,
                "module_breakdown": r.module_breakdown,
            }
        if self.critical_paths:
            cp = self.critical_paths
            d["critical_paths"] = {
                "clock_period_ns": cp.clock_period_ns,
                "wns_ns": cp.wns_ns,
                "tns_ns": cp.tns_ns,
                "num_violations": cp.num_violations,
                "timing_met": cp.timing_met,
                "paths": [
                    {
                        "start": p.startpoint,
                        "end": p.endpoint,
                        "delay_ns": p.delay_ns,
                        "slack_ns": p.slack_ns,
                        "depth": p.depth,
                    }
                    for p in cp.paths[:10]
                ],
            }
        return d


# ── Yosys compatibility preprocessing ─────────────────────────────

def fix_sv_function_return(source: str) -> str:
    """
    Replace `return expr;` in functions with `func_name = expr;`
    Yosys doesn't support the SystemVerilog `return` statement.
    """
    lines = source.splitlines()
    result = []
    current_func = None  # Track the current function name

    func_re = re.compile(r'^\s*function\s+(?:automatic\s+)?(?:\w+\s+)?(?:\[[^\]]*\]\s+)?(\w+)\s*\(')
    return_re = re.compile(r'^(\s*)return\s+(.+?)\s*;\s*$')

    for line in lines:
        fm = func_re.match(line)
        if fm:
            current_func = fm.group(1)

        if current_func and 'endfunction' in line:
            current_func = None

        if current_func:
            rm = return_re.match(line)
            if rm:
                indent, expr = rm.groups()
                result.append(f"{indent}{current_func} = {expr};")
                continue

        result.append(line)

    return "\n".join(result)


def strip_sv_break(source: str) -> str:
    """
    Remove `break` statements from for loops — Yosys doesn't support them.

    Declares break-flag at MODULE SCOPE and initializes it at the TOP of the
    enclosing always_comb/always block (not just before the for loop).
    This ensures every path through the always block assigns the flag,
    preventing Yosys from inferring a latch.
    """
    lines = source.splitlines()

    break_indices = [i for i, l in enumerate(lines) if re.match(r'\s*break\s*;', l)]
    if not break_indices:
        return source

    # Find enclosing for-loop for each break
    for_to_breaks = {}
    for bi in break_indices:
        depth = 0
        for i in range(bi - 1, -1, -1):
            line = lines[i]
            depth += len(re.findall(r'\bend\b', line)) - len(re.findall(r'\bbegin\b', line))
            if re.search(r'\bfor\s*\(', line) and depth <= 0:
                for_to_breaks.setdefault(i, set()).add(bi)
                break

    if not for_to_breaks:
        return source

    result_lines = list(lines)
    brk_counter = 0
    module_scope_decls = []  # var_name list
    always_inits = []  # (always_begin_idx, var_name, indent) — init at always block top

    for for_idx in sorted(for_to_breaks.keys(), reverse=True):
        brk_var = f"_gli_brk_{brk_counter}"
        brk_counter += 1
        break_set = for_to_breaks[for_idx]
        module_scope_decls.append(brk_var)

        # Replace break; with flag assignment
        for bi in break_set:
            indent = re.match(r'(\s*)', result_lines[bi]).group(1)
            result_lines[bi] = f"{indent}{brk_var} = 1'b1;  // GLI-FLOW: was break"

        for_line = result_lines[for_idx]
        for_indent = re.match(r'(\s*)', for_line).group(1)
        body_indent = for_indent + "  "

        if 'begin' in for_line:
            begin_line_idx = for_idx
        else:
            begin_line_idx = for_idx + 1
            while begin_line_idx < len(result_lines) and not result_lines[begin_line_idx].strip():
                begin_line_idx += 1

        depth = 0
        end_line_idx = None
        for i in range(begin_line_idx, len(result_lines)):
            depth += len(re.findall(r'\bbegin\b', result_lines[i]))
            depth -= len(re.findall(r'\bend\b', result_lines[i]))
            if depth == 0:
                end_line_idx = i
                break

        if end_line_idx is None:
            continue

        # Insert guard end before the for's end
        result_lines.insert(end_line_idx, f"{body_indent}end  // GLI-FLOW: guard end")
        # Insert guard if after the for's begin
        result_lines.insert(begin_line_idx + 1, f"{body_indent}if (!{brk_var}) begin  // GLI-FLOW: break guard")

        # Find the enclosing always_comb/always block to insert init at its top.
        # Walk up from the for loop to find `always_comb begin` or `always @* begin`.
        always_begin_idx = None
        for i in range(for_idx - 1, -1, -1):
            l = result_lines[i].strip()
            if re.match(r'always_comb\b|always\s+@\s*\*|always\s+@\s*\(', l):
                # Find the 'begin' for this always — on same line or next
                if 'begin' in result_lines[i]:
                    always_begin_idx = i
                else:
                    for j in range(i + 1, min(i + 5, len(result_lines))):
                        if 'begin' in result_lines[j]:
                            always_begin_idx = j
                            break
                break

        if always_begin_idx is not None:
            always_indent = re.match(r'(\s*)', result_lines[always_begin_idx]).group(1)
            always_inits.append((always_begin_idx, brk_var, always_indent + "  "))
        else:
            # Fallback: init before the for loop
            result_lines.insert(for_idx, f"{for_indent}{brk_var} = 1'b0;")

    # Insert always-block-top initializations (in reverse order to preserve indices)
    for always_idx, var, indent in sorted(always_inits, reverse=True):
        result_lines.insert(always_idx + 1, f"{indent}{var} = 1'b0;  // GLI-FLOW: break flag init")

    # Insert module-scope declarations after the port list closing ");".
    if module_scope_decls:
        result = "\n".join(result_lines)
        decl_lines = []
        for var in module_scope_decls:
            decl_lines.append(f"  logic {var};  // GLI-FLOW: break replacement flag")
        decl_block = "\n" + "\n".join(decl_lines)

        close_idx = result.find(");")
        if close_idx >= 0:
            insert_pos = close_idx + 2
            result = result[:insert_pos] + decl_block + result[insert_pos:]
        return result

    return "\n".join(result_lines)


def fix_sv_type_casts(source: str) -> str:
    """
    Convert SystemVerilog type casts that Yosys may not support.

    - int'(expr)  →  $signed(expr)  (or just expr for unsigned context)
    - 12'(expr)   →  12'(expr) is actually supported in recent Yosys,
                     but convert to explicit bit-select as fallback
    - N'(expr)    →  N bits of expr

    Also converts `int unsigned` variable declarations inside always blocks
    to `integer` which Yosys handles better.
    """
    # int'(expr) → just remove the cast — Yosys does implicit widening
    # The pattern: int'( ... ) — be careful with nested parens
    source = re.sub(r"\bint'\(", "(", source)

    # N'(expr) where N is a number — convert to explicit assignment
    # 12'(off[5:0]) → off[5:0]  (Yosys widens automatically)
    # 32'(x) → {32{1'b0}} | x  — but simpler: just remove the cast
    source = re.sub(r"\b\d+'\(", "(", source)

    # `int unsigned` inside begin blocks → `integer`
    # Yosys handles `integer` better in procedural contexts
    source = re.sub(r'\bint\s+unsigned\b', 'integer', source)

    return source


def preprocess_for_yosys(source: str) -> tuple[str, dict[str, list[tuple[str, str, int]]]]:
    """
    Preprocess SystemVerilog source for Yosys compatibility.

    Yosys doesn't support unpacked array PORTS like:
      input logic [31:0] name [4]

    Internal unpacked arrays (logic [31:0] foo [4]) are fine in Yosys
    and are left untouched — important for variable indexing like foo[ch].

    Strategy:
      1. Expand unpacked array ports to individual scalar ports
      2. Add internal array reconstruction so the module body still works
         with array syntax (variable indexing via reconstructed array)

    Returns:
      (processed_source, module_port_arrays)
      where module_port_arrays = {module_name: [(port_name, packed_dim, count), ...]}
      This info is needed by rewrite_instantiations() for cross-file fixups.
    """
    lines = source.splitlines()
    new_lines = []
    port_arrays = []  # (name, packed_dim, count, direction)
    module_name = None

    # Pattern: (input|output) logic [W:0] name [N]
    port_array_re = re.compile(
        r'^(\s*)(input|output)\s+(logic\s+)'
        r'(?:(\[[^\]]+\])\s+)?'
        r'(\w+)\s*'
        r'\[(\d+)\]'
        r'\s*(,?)\s*$'
    )

    # Module declaration
    module_re = re.compile(r'^\s*module\s+(\w+)')

    for line in lines:
        # Detect module name
        mm = module_re.match(line)
        if mm:
            module_name = mm.group(1)

        # Port array declaration
        m = port_array_re.match(line)
        if m:
            indent, direction, logic, packed_dim, name, count_str, comma = m.groups()
            count = int(count_str)
            packed_dim = packed_dim or ""
            dim_str = f"{packed_dim} " if packed_dim else ""

            port_lines = []
            for j in range(count):
                trail = "," if (j < count - 1 or comma) else ""
                port_lines.append(f"{indent}{direction} {logic}{dim_str}{name}_{j}{trail}")
            if not comma and port_lines:
                port_lines[-1] = port_lines[-1].rstrip(",")

            new_lines.extend(port_lines)
            port_arrays.append((name, packed_dim, count, direction))
            continue

        new_lines.append(line)

    # Build port arrays info for cross-file instantiation rewriting
    module_port_info = {}
    if module_name and port_arrays:
        module_port_info[module_name] = [
            (name, dim, count) for name, dim, count, _ in port_arrays
        ]

    # Add internal array reconstruction after port list so the module body
    # can still use array syntax (e.g., name[i] in for loops)
    if port_arrays:
        result = "\n".join(new_lines)
        pack_lines = []
        for name, packed_dim, count, direction in port_arrays:
            dim_str = f"{packed_dim} " if packed_dim else ""
            pack_lines.append(f"  // GLI-FLOW: reconstructed array for {name}")
            pack_lines.append(f"  logic {dim_str}{name} [{count}];")
            for j in range(count):
                if direction == "input":
                    pack_lines.append(f"  assign {name}[{j}] = {name}_{j};")
                else:
                    pack_lines.append(f"  assign {name}_{j} = {name}[{j}];")

        pack_block = "\n" + "\n".join(pack_lines) + "\n"
        close_idx = result.find(");")
        if close_idx >= 0:
            insert_pos = close_idx + 2
            result = result[:insert_pos] + pack_block + result[insert_pos:]
        return result, module_port_info

    return "\n".join(new_lines), module_port_info


def rewrite_instantiations(source: str, all_module_ports: dict[str, list[tuple[str, str, int]]]) -> str:
    """
    Second pass: rewrite module instantiation connections for expanded array ports.

    When module M had port `ch_src_i [4]` expanded to `ch_src_i_0..3`,
    any instantiation of M in another file like:
      M u_inst (.ch_src_i(local_signal), ...)
    must become:
      M u_inst (.ch_src_i_0(local_signal[0]), .ch_src_i_1(local_signal[1]), ...)

    Internal arrays are NOT flattened, so we always use signal[idx] form.

    Args:
        source: already preprocessed source (from preprocess_for_yosys)
        all_module_ports: combined dict from all files' preprocess_for_yosys calls
    """
    if not all_module_ports:
        return source

    # Build a flat lookup: port_name → count
    port_to_count = {}
    for mod_name, ports in all_module_ports.items():
        for port_name, packed_dim, count in ports:
            port_to_count[port_name] = count

    lines = source.splitlines()
    new_lines = []
    # Pattern: .port_name(signal_name) — single-identifier connections.
    # Permit alignment whitespace inside the parentheses; curated RTL such as
    # Ibex commonly formats named connections as `.port ( signal )`.
    inst_conn_re = re.compile(r'\.(\w+)\s*\(\s*(\w+)\s*\)')

    for line in lines:
        if inst_conn_re.search(line):
            # Use regex sub to handle variable whitespace in .port(signal)
            def _expand_conn(match):
                port_name = match.group(1)
                signal_name = match.group(2)
                if port_name in port_to_count:
                    count = port_to_count[port_name]
                    return ", ".join(
                        f".{port_name}_{j}({signal_name}[{j}])" for j in range(count)
                    )
                return match.group(0)  # no change

            modified = inst_conn_re.sub(_expand_conn, line)
            new_lines.append(modified)
        else:
            new_lines.append(line)

    return "\n".join(new_lines)


# ── RTL Analyzer Engine ───────────────────────────────────────────

class RTLAnalyzer:
    """
    Analyzes RTL files through Yosys synthesis and OpenSTA.

    Flow:
      1. Yosys: read_verilog → synth (generic or sky130) → stat → write_json
      2. Parse stat output for resources, fanout, depth
      3. If OpenSTA is available: run STA for critical paths
    """

    def __init__(
        self,
        yosys_exe: str = "yosys",
        openroad_exe: str = "openroad",
        platform: str | None = None,
        liberty_file: str = "",
    ):
        self.yosys_exe = yosys_exe
        self.openroad_exe = openroad_exe
        self.sta_exe = shutil.which("sta") or "sta"
        self._platform_override = platform is not None
        self.platform = platform or "sky130hd"
        self.liberty_file = liberty_file
        self._detect_tools()

    def _detect_tools(self):
        """Detect available tools from .gli_flow_config."""
        config_path = Path(__file__).resolve().parents[2] / ".gli_flow_config"
        if config_path.exists():
            settings = {}
            for line in config_path.read_text().splitlines():
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, _, v = line.partition("=")
                    settings[k.strip()] = v.strip()

            self.yosys_exe = settings.get("YOSYS_EXE", self.yosys_exe)
            self.openroad_exe = settings.get("OPENROAD_EXE", self.openroad_exe)
            self.sta_exe = settings.get("STA_EXE", self.sta_exe)
            if not self._platform_override:
                self.platform = settings.get("PLATFORM", self.platform)
            self._orfs_dir = settings.get("ORFS_DIR", "")
            if not self.liberty_file:
                self.liberty_file = self._find_real_liberty()

    def _find_real_liberty(self) -> str:
        """Find a real sky130 liberty file (not dummy_io) for tech mapping."""
        config_path = Path(__file__).resolve().parents[2] / ".gli_flow_config"
        orfs_dir = ""
        if config_path.exists():
            for line in config_path.read_text().splitlines():
                if line.strip().startswith("ORFS_DIR="):
                    orfs_dir = line.strip().split("=", 1)[1].strip()

        if not orfs_dir:
            return ""

        lib_dir = Path(orfs_dir) / "flow" / "platforms" / self.platform / "lib"
        if not lib_dir.exists():
            return ""

        # Prefer the full standard cell lib, skip dummy_io
        for lib in sorted(lib_dir.glob("*.lib")):
            name = lib.name.lower()
            if "dummy" in name or "fakeram" in name or "io" in name:
                continue
            try:
                if lib.stat().st_size > 1024:
                    return str(lib)
            except Exception:
                continue

        # Fallback: any lib file
        libs = sorted(lib_dir.glob("*.lib"))
        for lib in libs:
            if not any(token in lib.name.lower() for token in ("dummy", "fakeram", "io")):
                return str(lib)

        return ""

    def _yosys_available(self) -> bool:
        try:
            r = subprocess.run([self.yosys_exe, "-V"], capture_output=True, text=True, timeout=5)
            return r.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False

    def _openroad_available(self) -> bool:
        try:
            r = subprocess.run([self.openroad_exe, "-version"], capture_output=True, text=True, timeout=5)
            return r.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False

    def _sta_available(self) -> bool:
        try:
            r = subprocess.run([self.sta_exe, "-version"], capture_output=True, text=True, timeout=5)
            return r.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False

    def analyze(
        self,
        rtl_files: list[str | Path],
        top_module: str = "",
        clock_period_ns: float = 20.0,
        clock_port: str = "clk",
        fanout_threshold: int = 16,
        input_sdc_path: str | Path | None = None,
    ) -> RTLAnalysisResult:
        """
        Run full analysis pipeline on RTL files.

        Args:
            rtl_files: List of .sv or .v files
            top_module: Top-level module name (auto-detected if empty)
            clock_period_ns: Target clock period for STA
            clock_port: Clock port name
            fanout_threshold: Nets above this fanout are flagged
        """
        result = RTLAnalysisResult(
            rtl_files=[str(f) for f in rtl_files],
        )

        # Validate inputs
        rtl_paths = []
        for f in rtl_files:
            p = Path(f)
            if not p.exists():
                result.errors.append(f"File not found: {f}")
                continue
            rtl_paths.append(p)

        if not rtl_paths:
            result.errors.append("No valid RTL files provided")
            return result

        # Auto-detect top module from filenames if not specified
        if not top_module:
            top_module = self._detect_top_module(rtl_paths)
        result.top_module = top_module
        result.design_name = top_module

        if not self._yosys_available():
            result.errors.append(f"Yosys not found at {self.yosys_exe}")
            return result

        # Step 1: Yosys synthesis + stat extraction
        logger.info(f"Synthesizing {top_module} with Yosys...")
        synth_result = self._run_yosys_synthesis(rtl_paths, top_module)

        if synth_result.get("error"):
            result.errors.append(f"Synthesis failed: {synth_result['error']}")
            result.synthesis_log = synth_result.get("log", "")
            return result

        result.synthesis_log = synth_result.get("log", "")
        result.netlist_path = synth_result.get("netlist_path", "")

        # Step 2: Parse resource stats
        result.resources = self._parse_resources(synth_result)

        # Step 3: Fanout analysis from JSON netlist
        result.fanout = self._analyze_fanout(synth_result, fanout_threshold)

        # Step 4: Logic depth analysis
        result.logic_depth = self._analyze_logic_depth(synth_result)

        # Step 5: Critical path analysis (if OpenSTA and a timing library are available)
        real_lib = self._find_real_liberty()
        if self._sta_available() and (real_lib or self.liberty_file):
            result.critical_paths = self._analyze_critical_paths(
                synth_result, top_module, clock_period_ns, clock_port, input_sdc_path
            )
        else:
            logger.info("Skipping STA — OpenSTA or liberty file not available")

        return result

    def _detect_top_module(self, rtl_paths: list[Path]) -> str:
        """Guess top module from file names."""
        # Prefer *_top.sv, then the file that matches the directory name
        for p in rtl_paths:
            stem = p.stem
            if stem.endswith("_top"):
                return stem
        # Try directory name
        if rtl_paths:
            parent = rtl_paths[0].parent.name
            for p in rtl_paths:
                if p.stem == parent:
                    return p.stem
        # Fallback: first file
        return rtl_paths[0].stem if rtl_paths else "unknown"

    def _run_yosys_synthesis(
        self, rtl_paths: list[Path], top_module: str
    ) -> dict:
        """Run Yosys synthesis and extract statistics."""
        with tempfile.TemporaryDirectory(prefix="gli_yosys_") as tmpdir:
            tmpdir = Path(tmpdir)
            stat_file = tmpdir / "stat.txt"
            json_netlist = tmpdir / "netlist.json"
            verilog_netlist = tmpdir / "netlist.v"
            depth_file = tmpdir / "depth.txt"

            # Preprocess RTL files for Yosys compatibility:
            # - Remove verilator pragmas and timescale
            # - Convert unpacked array ports (not supported by Yosys)
            # Two-pass approach:
            #   Pass 1: Expand array ports, collect per-module port info
            #   Pass 2: Rewrite instantiation connections using cross-module info

            # Pass 1: preprocess each file, collect expanded port info
            preprocessed = {}  # filename → preprocessed source
            all_module_ports = {}  # module_name → [(port_name, dim, count)]
            for p in rtl_paths:
                text = p.read_text(errors="replace")
                text = re.sub(r'/\*\s*verilator\s+lint_\w+\s+\w+\s*\*/', '', text)
                text = re.sub(r'`timescale\s+\S+\s*/\s*\S+', '', text)
                text = strip_sv_break(text.strip())
                text = fix_sv_function_return(text)
                text = fix_sv_type_casts(text)
                processed, port_info = preprocess_for_yosys(text)
                preprocessed[p.name] = processed
                all_module_ports.update(port_info)

            # Pass 2: rewrite instantiation connections using cross-module port info.
            # Include files are written beside the sources but are not compiled as
            # standalone units.
            source_files = []
            for p in rtl_paths:
                text = rewrite_instantiations(preprocessed[p.name], all_module_ports)
                pp_file = tmpdir / p.name
                pp_file.write_text(text + "\n")
                ext = p.suffix.lower()
                if ext in {".sv", ".v"}:
                    source_files.append(pp_file)

            # SystemVerilog packages/imports need the built-in Slang frontend
            # available in Yosys >= 0.67. Slang also resolves all compilation
            # units and `include files in one invocation.
            use_slang = any(
                p.suffix.lower() in {".svh", ".vh"}
                or re.search(
                    r"(?m)^\s*(?:package\b|import\s+\w+::)",
                    preprocessed[p.name],
                )
                for p in rtl_paths
            )
            if use_slang:
                joined_sources = " ".join(str(path) for path in source_files)
                read_cmds = [
                    f"read_slang -D SYNTHESIS --ignore-assertions "
                    f"--top {top_module} -I{tmpdir} {joined_sources}"
                ]
            else:
                read_cmds = []
                for pp_file in source_files:
                    if pp_file.suffix.lower() == ".sv":
                        read_cmds.append(
                            f"read_verilog -sv -DSYNTHESIS -I{tmpdir} {pp_file}"
                        )
                    else:
                        read_cmds.append(
                            f"read_verilog -DSYNTHESIS -I{tmpdir} {pp_file}"
                        )

            # Use generic synthesis for analysis (no liberty mapping).
            # Liberty-mapped synthesis fails on designs with async reset FFs
            # when the liberty file lacks those cells (e.g. sky130_dummy_io.lib).
            # Generic synthesis gives us all the data we need: cell counts,
            # fanout, logic depth, and a netlist for JSON export.
            # Full tech-mapped synthesis happens later in the ORFS PnR flow.
            synth_cmd = f"synth -top {top_module}"

            # For STA, we need a tech-mapped netlist — try with the real
            # sky130 liberty (not dummy_io). Find it from ORFS platforms.
            sta_liberty = self._find_real_liberty()
            if sta_liberty:
                map_cmd = f"dfflibmap -liberty {sta_liberty}\nabc -liberty {sta_liberty}"
                sta_netlist = tmpdir / "netlist_mapped.v"
                sta_section = (
                    f"\n# Tech-mapped netlist for STA (separate from generic analysis)\n"
                    f"{map_cmd}\n"
                    f"write_verilog {sta_netlist}\n"
                )
            else:
                sta_section = ""
                sta_netlist = None

            yosys_script = "\n".join([
                *read_cmds,
                f"hierarchy -check -top {top_module}",
                synth_cmd,
                # Stats and analysis on generic netlist (before tech mapping)
                f"tee -o {stat_file} stat -top {top_module}",
                f"tee -o {depth_file} ltp -noff",
                f"write_json {json_netlist}",
                f"write_verilog {verilog_netlist}",
                sta_section,
            ])

            script_path = tmpdir / "synth.ys"
            script_path.write_text(yosys_script)

            try:
                proc = subprocess.run(
                    [self.yosys_exe, "-s", str(script_path)],
                    capture_output=True, text=True,
                    timeout=120,
                    cwd=str(tmpdir),
                )
            except subprocess.TimeoutExpired:
                return {"error": "Yosys timed out after 120s", "log": ""}
            except FileNotFoundError:
                return {"error": f"Yosys not found: {self.yosys_exe}", "log": ""}

            log_text = proc.stdout + proc.stderr

            if proc.returncode != 0:
                # Check if the generic analysis succeeded but tech mapping failed
                # (stat file exists = generic synth worked, error is in mapping)
                if stat_file.exists() and stat_file.stat().st_size > 0:
                    logger.warning("Tech mapping failed but generic synthesis succeeded — continuing with generic netlist")
                else:
                    err_lines = [l for l in log_text.splitlines() if "ERROR" in l]
                    err_msg = err_lines[-1] if err_lines else proc.stderr[-500:]
                    return {"error": err_msg, "log": log_text[-3000:]}

            # Read outputs
            result = {
                "log": log_text[-5000:],
                "stat_text": stat_file.read_text() if stat_file.exists() else "",
                "depth_text": depth_file.read_text() if depth_file.exists() else "",
                "netlist_json": json.loads(json_netlist.read_text()) if json_netlist.exists() else {},
                "netlist_path": str(verilog_netlist) if verilog_netlist.exists() else "",
            }
            persist_dir = Path(__file__).resolve().parents[2] / "gli_flow_runs" / top_module
            persist_dir.mkdir(parents=True, exist_ok=True)

            # Use tech-mapped netlist for STA if available
            if sta_netlist and sta_netlist.exists():
                # The Yosys working directory is a TemporaryDirectory and is
                # removed as soon as this method returns. Persist the mapped
                # netlist alongside the generic analysis artifacts so the
                # caller can safely run OpenSTA after synthesis completes.
                persist_sta_netlist = persist_dir / "sta_netlist.v"
                persist_sta_netlist.write_text(sta_netlist.read_text())
                result["sta_netlist_path"] = str(persist_sta_netlist)

            # Copy netlist to a persistent location
            persist_netlist = persist_dir / "synth_netlist.v"
            if verilog_netlist.exists():
                persist_netlist.write_text(verilog_netlist.read_text())
                result["netlist_path"] = str(persist_netlist)

            # Also persist the JSON netlist
            persist_json = persist_dir / "synth_netlist.json"
            if json_netlist.exists():
                persist_json.write_text(json_netlist.read_text())

            # Persist stat and depth text for debugging
            if stat_file.exists():
                (persist_dir / "stat.txt").write_text(stat_file.read_text())
            if depth_file.exists():
                (persist_dir / "depth.txt").write_text(depth_file.read_text())
            # Save last 10K of log
            (persist_dir / "yosys_log.txt").write_text(log_text[-10000:])

            return result

    def _parse_resources(self, synth_result: dict) -> ResourceEstimate:
        """Parse Yosys stat output into ResourceEstimate."""
        res = ResourceEstimate()
        stat = synth_result.get("stat_text", "")
        log = synth_result.get("log", "")

        # Parse from stat output
        full_text = stat + "\n" + log

        # Look for stat block in log
        stat_block = ""
        in_stat = False
        for line in full_text.splitlines():
            if "=== " in line and "===" in line[line.index("=== ") + 4:]:
                in_stat = True
                stat_block = line + "\n"
                continue
            if in_stat:
                stat_block += line + "\n"
                if line.strip() == "" and stat_block.count("\n") > 3:
                    in_stat = False

        # Parse stat entries — handle leading whitespace
        # We want the "design hierarchy" totals (including submodules), not per-module locals.
        # Look for the section after "=== design hierarchy ===" and "+----------Count including submodules."
        in_hierarchy_totals = False
        for line in full_text.splitlines():
            stripped = line.strip()
            if "design hierarchy" in stripped:
                in_hierarchy_totals = True
            # Reset on next module section
            if in_hierarchy_totals and stripped.startswith("===") and "design hierarchy" not in stripped:
                in_hierarchy_totals = False

            # Format A: "Number of cells:           1007"
            m = re.match(r"Number of cells:\s+(\d+)", stripped)
            if m:
                res.num_cells = int(m.group(1))

            # Format B (Yosys 0.67+): "     8126 cells"  (count first, in hierarchy totals)
            if in_hierarchy_totals:
                m = re.match(r"(\d+)\s+cells$", stripped)
                if m:
                    res.num_cells = int(m.group(1))
                m_w = re.match(r"(\d+)\s+wires$", stripped)
                if m_w:
                    res.num_wires = int(m_w.group(1))

            m = re.match(r"Number of wires:\s+(\d+)", stripped)
            if m:
                res.num_wires = int(m.group(1))

            m = re.match(r"Number of wire bits:\s+(\d+)", stripped)
            if m:
                pass  # informational

            # Cell type lines come in TWO formats:
            # Format A (Yosys stat):  "      194   $_DFFE_PN0P_"  (count first)
            # Format B:               "$_DFF_P_   42"             (name first)
            # Try format A first (count + cell_type)
            m = re.match(r"\s*(\d+)\s+(\$\S+|sky130\S+)", stripped)
            if m:
                count = int(m.group(1))
                cell_type = m.group(2)
                res.cell_breakdown[cell_type] = count
                if "DFF" in cell_type or "dff" in cell_type:
                    res.num_flops += count
                elif "MUX" in cell_type or "mux" in cell_type:
                    res.num_muxes += count
                continue

            # Format B (name + count)
            m = re.match(r"(\$\S+|sky130\S+)\s+(\d+)", stripped)
            if m:
                cell_type = m.group(1)
                count = int(m.group(2))
                if cell_type not in res.cell_breakdown:  # don't double-count
                    res.cell_breakdown[cell_type] = count
                    if "DFF" in cell_type or "dff" in cell_type:
                        res.num_flops += count
                    elif "MUX" in cell_type or "mux" in cell_type:
                        res.num_muxes += count

        # Parse memory bits from log
        for line in full_text.splitlines():
            m = re.search(r"(\d+)\s+memory bits", line)
            if m:
                res.memory_bits = int(m.group(1))
            m = re.search(r"(\d+)\s+memories", line)
            if m:
                res.num_memories = int(m.group(1))

        # Fallback: if num_cells is still 0 but we parsed cell_breakdown, sum it
        if res.num_cells == 0 and res.cell_breakdown:
            res.num_cells = sum(res.cell_breakdown.values())

        # Estimate area from cell count (rough: 1 cell ≈ 5 um² for sky130)
        res.area_um2 = res.num_cells * 5.0

        return res

    def _analyze_fanout(self, synth_result: dict, threshold: int) -> FanoutAnalysis:
        """Analyze fanout distribution from the JSON netlist."""
        fa = FanoutAnalysis(threshold=threshold)
        netlist = synth_result.get("netlist_json", {})

        if not netlist:
            return fa

        modules = netlist.get("modules", {})
        if not modules:
            return fa

        # Take the first module (top-level)
        top_mod = list(modules.values())[0]
        netnames = top_mod.get("netnames", {})
        cells = top_mod.get("cells", {})

        # Count how many cells each net drives (fanout)
        net_fanout: dict[int, int] = {}  # net_bit_id → fanout_count
        net_names: dict[int, str] = {}   # net_bit_id → name

        # Build net name map
        for name, info in netnames.items():
            for bit in info.get("bits", []):
                if isinstance(bit, int):
                    net_names[bit] = name

        # Count connections per net
        for cell_name, cell_info in cells.items():
            for port_name, conn in cell_info.get("connections", {}).items():
                port_dir = cell_info.get("port_directions", {}).get(port_name, "input")
                if port_dir == "input":
                    for bit in conn:
                        if isinstance(bit, int):
                            net_fanout[bit] = net_fanout.get(bit, 0) + 1

        # Build analysis
        fanouts = list(net_fanout.values())
        fa.total_nets = len(fanouts)
        if fanouts:
            fa.max_fanout = max(fanouts)
            fa.avg_fanout = sum(fanouts) / len(fanouts)

        # Distribution buckets
        buckets = {"1": 0, "2-4": 0, "5-8": 0, "9-16": 0, "17-32": 0, "33-64": 0, "65+": 0}
        for fo in fanouts:
            if fo <= 1:
                buckets["1"] += 1
            elif fo <= 4:
                buckets["2-4"] += 1
            elif fo <= 8:
                buckets["5-8"] += 1
            elif fo <= 16:
                buckets["9-16"] += 1
            elif fo <= 32:
                buckets["17-32"] += 1
            elif fo <= 64:
                buckets["33-64"] += 1
            else:
                buckets["65+"] += 1
        fa.distribution = buckets

        # High fanout nets
        for net_id, fo in sorted(net_fanout.items(), key=lambda x: -x[1]):
            if fo >= threshold:
                name = net_names.get(net_id, f"net_{net_id}")
                fa.high_fanout_nets.append(FanoutEntry(
                    net_name=name,
                    fanout=fo,
                ))

        return fa

    def _analyze_logic_depth(self, synth_result: dict) -> LogicDepthAnalysis:
        """Analyze logic depth from Yosys ltp output."""
        ld = LogicDepthAnalysis()
        depth_text = synth_result.get("depth_text", "")
        log = synth_result.get("log", "")

        # Parse ltp (longest topological path) output
        # Format varies, but typically shows path length info
        depths = []
        for line in (depth_text + "\n" + log).splitlines():
            # "Longest topological path in ... (X cells)."
            m = re.search(r"Longest topological path.*\((\d+)\s*cells?\)", line)
            if m:
                d = int(m.group(1))
                depths.append(d)
                ld.deep_paths.append({"depth": d, "description": line.strip()})

            # Yosys 0.67+: "Longest topological path in dma_fsm (length=71):"
            m = re.search(r"Longest topological path.*\(length=(\d+)\)", line)
            if m:
                d = int(m.group(1))
                depths.append(d)
                ld.deep_paths.append({"depth": d, "description": line.strip()})

            # Also try: "path of length N"
            m = re.search(r"path of length\s+(\d+)", line)
            if m:
                d = int(m.group(1))
                depths.append(d)

        if depths:
            ld.max_depth = max(depths)
            ld.avg_depth = sum(depths) / len(depths)

        # Build histogram
        for d in depths:
            ld.depth_histogram[d] = ld.depth_histogram.get(d, 0) + 1

        return ld

    def _analyze_critical_paths(
        self,
        synth_result: dict,
        top_module: str,
        clock_period_ns: float,
        clock_port: str,
        input_sdc_path: str | Path | None = None,
    ) -> Optional[CriticalPathAnalysis]:
        """Run OpenSTA on the synthesized netlist."""
        # Prefer tech-mapped netlist for STA (has real cell delays)
        netlist_path = synth_result.get("sta_netlist_path", synth_result.get("netlist_path", ""))
        if not netlist_path or not Path(netlist_path).exists():
            return None

        # Find the real liberty (not dummy_io)
        sta_lib = self._find_real_liberty() or self.liberty_file
        if not sta_lib or not Path(sta_lib).exists():
            return None

        with tempfile.TemporaryDirectory(prefix="gli_sta_") as tmpdir:
            tmpdir = Path(tmpdir)
            sdc_file = tmpdir / "constraint.sdc"
            report_file = tmpdir / "timing.rpt"
            sta_cwd = tmpdir

            if input_sdc_path is not None:
                source_sdc = Path(input_sdc_path).expanduser().resolve(strict=True)
                shutil.copy2(source_sdc, sdc_file)
                # Preserve relative references made by project SDC files.
                sta_cwd = source_sdc.parent
            else:
                # Generate conservative default I/O constraints only when the
                # project did not provide its own SDC. Exclude the clock port.
                sdc_file.write_text(
                    f"create_clock -name clk -period {clock_period_ns} [get_ports {clock_port}]\n"
                    f"set_input_delay [expr {clock_period_ns} * 0.2] -clock clk [all_inputs -no_clocks]\n"
                    f"set_output_delay [expr {clock_period_ns} * 0.2] -clock clk [all_outputs]\n"
                )

            # Write OpenROAD TCL script
            tcl_file = tmpdir / "sta.tcl"
            tcl_file.write_text(
                f"read_liberty {sta_lib}\n"
                f"read_verilog {netlist_path}\n"
                f"link_design {top_module}\n"
                f"read_sdc {sdc_file}\n"
                f"report_checks -path_delay max -format full_clock_expanded "
                f"-fields {{input_pins fanout capacitance}} "
                f"-endpoint_path_count 10 > {report_file}\n"
                f"report_tns > {tmpdir}/tns.txt\n"
                f"report_wns > {tmpdir}/wns.txt\n"
                f"exit\n"
            )

            try:
                proc = subprocess.run(
                    [self.sta_exe, "-exit", str(tcl_file)],
                    capture_output=True, text=True,
                    timeout=60,
                    cwd=str(sta_cwd),
                )
            except (subprocess.TimeoutExpired, FileNotFoundError):
                return None

            if proc.returncode != 0:
                diagnostic = (proc.stdout + "\n" + proc.stderr).strip()
                logger.warning(
                    "OpenSTA failed with exit code %s: %s",
                    proc.returncode,
                    diagnostic[-1000:] or "no diagnostic output",
                )
                return None

            # Parse results
            cpa = CriticalPathAnalysis(clock_period_ns=clock_period_ns)

            # Parse WNS
            wns_file = tmpdir / "wns.txt"
            wns_found = False
            if wns_file.exists():
                for line in wns_file.read_text().splitlines():
                    m = re.search(
                        r"\bwns(?:\s+\w+)?\s+([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)",
                        line,
                        re.IGNORECASE,
                    )
                    if m:
                        cpa.wns_ns = float(m.group(1))
                        wns_found = True

            # Parse TNS
            tns_file = tmpdir / "tns.txt"
            if tns_file.exists():
                for line in tns_file.read_text().splitlines():
                    m = re.search(
                        r"\btns(?:\s+\w+)?\s+([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)",
                        line,
                        re.IGNORECASE,
                    )
                    if m:
                        cpa.tns_ns = float(m.group(1))

            # Parse timing report for paths
            if report_file.exists():
                cpa.paths = self._parse_timing_report(report_file.read_text())

            # An empty report is not evidence that a design meets timing.
            cpa.timing_met = wns_found and bool(cpa.paths) and cpa.wns_ns >= 0
            cpa.num_violations = sum(1 for p in cpa.paths if p.slack_ns < 0)

            return cpa

    def _parse_timing_report(self, text: str) -> list[CriticalPathInfo]:
        """Parse OpenSTA/OpenROAD timing report into paths with slack evidence."""
        paths = []
        current = None
        current_slack_found = False

        for line in text.splitlines():
            # Startpoint
            m = re.match(r"Startpoint:\s+(\S+)", line)
            if m:
                if current and current_slack_found:
                    paths.append(current)
                current = CriticalPathInfo(startpoint=m.group(1))
                current_slack_found = False
                continue

            # Endpoint
            if current:
                m = re.match(r"Endpoint:\s+(\S+)", line)
                if m:
                    current.endpoint = m.group(1)

                # Path type
                m = re.match(r"Path Type:\s+(\S+)", line)
                if m:
                    current.path_type = m.group(1)

                # Slack
                m = re.search(
                    r"slack\s*\((?:VIOLATED|MET)\)\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))",
                    line,
                    re.IGNORECASE,
                )
                if not m:
                    m = re.search(
                        r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s+slack\s*\((?:VIOLATED|MET)\)",
                        line,
                        re.IGNORECASE,
                    )
                if m:
                    current.slack_ns = float(m.group(1))
                    current_slack_found = True

                # Data arrival time
                m = re.search(r"data arrival time\s+([-+\d.]+)", line)
                if not m:
                    m = re.search(r"([-+\d.]+)\s+data arrival time", line)
                if m:
                    current.delay_ns = float(m.group(1))

        if current and current_slack_found:
            paths.append(current)

        return paths


# ── Convenience function ──────────────────────────────────────────

def analyze_rtl(
    rtl_files: list[str | Path],
    top_module: str = "",
    clock_period_ns: float = 20.0,
    clock_port: str = "clk",
    input_sdc_path: str | Path | None = None,
) -> RTLAnalysisResult:
    """One-shot RTL analysis. Creates an analyzer with auto-detected tools."""
    analyzer = RTLAnalyzer()
    return analyzer.analyze(
        rtl_files=rtl_files,
        top_module=top_module,
        clock_period_ns=clock_period_ns,
        clock_port=clock_port,
        input_sdc_path=input_sdc_path,
    )

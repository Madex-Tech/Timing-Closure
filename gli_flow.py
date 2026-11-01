#!/usr/bin/env python3
"""
GLI-FLOW v2 — Autonomous VLSI Timing Closure.

Accepts TWO input types:
  python3 gli_flow.py report.rpt          # Vivado timing report (v1 mode)
  python3 gli_flow.py uart_top.sv         # Single RTL file
  python3 gli_flow.py ./rtl_dir/          # Directory of RTL files

RTL mode pipeline:
  1. Read RTL (.sv/.v) files
  2. Yosys synthesis → netlist
  3. Individual parameter analysis:
     a) Fanout distribution
     b) Logic depth profiling
     c) Resource utilization
     d) Pre-PnR critical path estimation (via OpenSTA)
  4. AI inference → optimization proposals
  5. Apply proposals → re-synthesize → OpenROAD PnR loop
  6. Iterate until timing closes (WNS ≥ 0)

Report mode pipeline (legacy v1):
  1. Parse Vivado timing report
  2. Build SEG
  3. LLM-powered optimization
  4. OpenROAD iteration loop
  5. Generate constraint files
"""

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.parsers.vivado_timing import load_and_parse_report
from src.seg.builder import build_from_report_file
from src.seg.graph import NodeType
from src.core.llm_client import (
    AICREDITS_OPTIMIZER, AICREDITS_RTL, GEMINI_FLASH,
    create_llm_caller, strip_markdown_fences,
)
from src.runners.closure_loop import ClosureLoop
from src.runners.physical_feedback import PhysicalFeedbackTracker
from src.runners.gds_artifact import archive_gds

# ML pipeline imports (optional — gracefully degrade if deps missing)
try:
    from src.ml.rag import VLSIKnowledgeBase
    from src.ml.classifier import PathClassifier, extract_path_features
    from src.ml.rl_tracker import RLTracker
    ML_AVAILABLE = True
except ImportError as _ml_err:
    ML_AVAILABLE = False
from src.runners.orfs_runner import (
    ORFSRunner,
    extract_critical_paths,
    generate_override_mk,
    merge_input_sdc_config,
    merge_multicorner_config,
    make_orfs_design_nickname,
    validate_sdc_text,
)
from src.analyzers.rtl_analyzer import RTLAnalyzer, RTLAnalysisResult
from src.analyzers.ai_inference import AIInferenceEngine, OptimizationPlan


# ── Colors ──────────────────────────────────────────────────────────
class C:
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    MAGENTA = "\033[95m"
    RESET = "\033[0m"
    WHITE = "\033[97m"


# ── Display helpers ─────────────────────────────────────────────────

def banner():
    print(f"""
{C.CYAN}╔══════════════════════════════════════════════════════════════════════╗
║                                                                      ║
║   ██████╗ ██╗     ██╗      ███████╗██╗      ██████╗ ██╗    ██╗       ║
║  ██╔════╝ ██║     ██║      ██╔════╝██║     ██╔═══██╗██║    ██║       ║
║  ██║  ███╗██║     ██║█████╗█████╗  ██║     ██║   ██║██║ █╗ ██║       ║
║  ██║   ██║██║     ██║╚════╝██╔══╝  ██║     ██║   ██║██║███╗██║       ║
║  ╚██████╔╝███████╗██║      ██║     ███████╗╚██████╔╝╚███╔███╔╝       ║
║   ╚═════╝ ╚══════╝╚═╝      ╚═╝     ╚══════╝ ╚═════╝  ╚══╝╚══╝       ║
║                                                                      ║
║          Autonomous VLSI Timing Closure Engine  v2                   ║
╚══════════════════════════════════════════════════════════════════════╝{C.RESET}
""")


def section(num, title):
    print(f"\n{C.CYAN}{'━' * 72}")
    print(f"  {C.BOLD}{C.WHITE}STEP {num}{C.RESET}{C.CYAN} │ {title}")
    print(f"{'━' * 72}{C.RESET}")


def apply_exact_rtl_proposals(original_text: str, changes: list) -> str | None:
    """Apply proposal before/after snippets only when every match is unique."""
    candidate = original_text
    for change in changes:
        before = (getattr(change, "code_before", "") or "").strip("\n")
        after = (getattr(change, "code_after", "") or "").strip("\n")
        if not before or not after or candidate.count(before) != 1:
            return None
        candidate = candidate.replace(before, after, 1)
    return candidate if candidate != original_text else None


def ok(text):
    print(f"  {C.GREEN}✓{C.RESET} {text}")


def warn(text):
    print(f"  {C.YELLOW}⚠{C.RESET} {text}")


def fail(text):
    print(f"  {C.RED}✗{C.RESET} {text}")


def info(text):
    print(f"  {C.DIM}{text}{C.RESET}")


def kv(key, value, color=""):
    print(f"  {C.BOLD}{key}:{C.RESET}  {color}{value}{C.RESET}")


# ── LLM wrapper ────────────────────────────────────────────────────

def make_smart_caller(endpoint, label):
    """Wrap LLM caller to display its reasoning inline."""
    # Prefer the configured AICredits endpoint when available; otherwise use
    # the native Gemini key so the CLI also works with GEMINI_API_KEY alone.
    # A GUI-selected provider takes precedence so stale keys cannot silently
    # route a request through a different service.
    provider_preference = os.environ.get("GLI_LLM_PROVIDER", "auto").strip().lower()
    if provider_preference in {"gemini", "google", "native_gemini"}:
        endpoint = GEMINI_FLASH
    elif provider_preference not in {"aicredits", "aicredits.in"} and not endpoint.available and GEMINI_FLASH.available:
        endpoint = GEMINI_FLASH

    base_caller = create_llm_caller(endpoint)
    if not base_caller:
        return None

    call_count = [0]

    def smart_caller(system_prompt, user_prompt):
        call_count[0] += 1

        print(f"\n  {C.MAGENTA}🤖 {label}{C.RESET} thinking...", end="", flush=True)

        t0 = time.time()
        response = base_caller(system_prompt, user_prompt)
        elapsed = time.time() - t0

        print(f" {C.DIM}({elapsed:.1f}s){C.RESET}")

        # Parse and display the LLM's reasoning
        try:
            cleaned = strip_markdown_fences(response)
            parsed = json.loads(cleaned)
            _display_llm_response(parsed)
        except (json.JSONDecodeError, Exception):
            lines = response.strip().split("\n")
            for line in lines[:10]:
                print(f"  {C.DIM}│{C.RESET} {line}")

        return response

    smart_caller.endpoint = endpoint
    return smart_caller


def _resolve_inference_caller(no_ai, make_rtl_caller, make_optimizer_caller):
    """Build an LLM caller only when LLM inference is enabled for this run."""
    if no_ai:
        return None
    return make_rtl_caller() or make_optimizer_caller()


def _physical_iteration_strategy(
    iteration,
    previous_timing_met,
    llm_available,
    initial_plan_applied=False,
):
    """Choose the intervention for a physical iteration after the true baseline."""
    if iteration == 1:
        return "AI" if initial_plan_applied else "PnR"
    if iteration % 2 == 1 and not previous_timing_met and llm_available:
        return "AI"
    return "PnR"


def _caller_endpoint(caller, fallback):
    """Return the endpoint selected by make_smart_caller for display/metadata."""
    return getattr(caller, "endpoint", fallback) if caller else fallback


def _display_llm_response(parsed):
    """Pretty-print an LLM JSON response."""
    p = f"  {C.DIM}│{C.RESET}"

    if "assessment" in parsed:
        print(f"{p} {C.BOLD}Assessment:{C.RESET} {parsed['assessment'][:300]}")

    if "summary" in parsed:
        print(f"{p} {C.BOLD}Summary:{C.RESET} {parsed['summary'][:300]}")

    if "fixes" in parsed:
        fixes = parsed["fixes"]
        print(f"{p} {C.BOLD}Proposed Fixes ({len(fixes)}):{C.RESET}")
        for fix in fixes[:6]:
            param = fix.get("parameter", "?")
            val = fix.get("proposed_value", "?")
            conf = fix.get("confidence", "?")
            rat = fix.get("rationale", "")[:100]
            conf_color = C.GREEN if conf in ("high", "very_high") else C.YELLOW
            print(f"{p}   {C.YELLOW}{param}{C.RESET} → {C.BOLD}{val}{C.RESET}  {conf_color}[{conf}]{C.RESET}")
            if rat:
                print(f"{p}   {C.DIM}{rat}{C.RESET}")

    if "rtl_changes" in parsed:
        changes = parsed["rtl_changes"]
        print(f"{p} {C.BOLD}RTL Changes ({len(changes)}):{C.RESET}")
        for ch in changes[:6]:
            mod = ch.get("module", "?")
            ctype = ch.get("change_type", ch.get("type", "?"))
            desc = ch.get("description", "")[:120]
            conf = ch.get("confidence", "?")
            conf_color = C.GREEN if conf == "high" else C.YELLOW if conf == "medium" else C.RED
            print(f"{p}   {C.CYAN}#{ch.get('priority','?')}{C.RESET} {conf_color}[{conf}]{C.RESET} {C.BOLD}{ctype}{C.RESET} → {mod}")
            print(f"{p}     {desc}")

    if "constraint_changes" in parsed:
        cchanges = parsed["constraint_changes"]
        print(f"{p} {C.BOLD}Constraint Changes ({len(cchanges)}):{C.RESET}")
        for cc in cchanges[:6]:
            param = cc.get("parameter", "?")
            val = cc.get("proposed_value", cc.get("proposed", "?"))
            cat = cc.get("category", "?")
            print(f"{p}   {C.YELLOW}{param}{C.RESET} → {C.BOLD}{val}{C.RESET}  {C.DIM}[{cat}]{C.RESET}")

    if "prediction" in parsed:
        pred = parsed["prediction"]
        print(f"{p} {C.BOLD}Prediction:{C.RESET} WNS → {C.CYAN}{pred.get('expected_wns_ns', '?')}ns{C.RESET}")

    if "diagnosis" in parsed:
        print(f"{p} {C.BOLD}Diagnosis:{C.RESET} {parsed['diagnosis'][:300]}")

    if "rtl_suggestions" in parsed:
        sug = parsed["rtl_suggestions"]
        print(f"{p} {C.BOLD}RTL Suggestions ({len(sug)}):{C.RESET}")
        for s in sug[:5]:
            cmplx = s.get("complexity", "?")
            cmplx_color = {"low": C.GREEN, "medium": C.YELLOW, "high": C.RED}.get(cmplx, C.DIM)
            print(f"{p}   {C.CYAN}#{s.get('priority','?')}{C.RESET} {cmplx_color}[{cmplx}]{C.RESET} {C.BOLD}{s.get('transformation','?')}{C.RESET} → {s.get('module','?')}")
            print(f"{p}     {s.get('description', '')[:120]}")


# ── Input detection ───────────────────────────────────────────────

def detect_input_type(path: Path) -> str:
    """Detect whether input is RTL files/dir or timing report."""
    if path.is_dir():
        if collect_rtl_files(path):
            return "rtl_dir"
        rpt_files = list(path.glob("*.rpt")) + list(path.glob("*.txt"))
        if rpt_files:
            return "report_dir"
        return "unknown"

    ext = path.suffix.lower()
    if ext in (".sv", ".v", ".svh", ".vh"):
        return "rtl_file"
    if ext in (".rpt", ".txt", ".log"):
        # Check if it looks like a timing report
        try:
            head = path.read_text(errors="replace")[:2000]
            if any(kw in head for kw in ["Slack", "slack", "WNS", "Timing Report", "report_timing"]):
                return "report"
        except Exception:
            pass
        return "report"

    return "unknown"


def collect_rtl_files(path: Path) -> list[Path]:
    """Collect RTL files recursively, matching the desktop explorer's scan policy."""
    if path.is_file():
        return [path] if path.suffix.lower() in {".sv", ".v"} else []
    if path.is_dir():
        ignored_directories = {
            ".git", ".venv", "venv", "node_modules", "build", "dist",
            "runs", ".cache", "gli_flow_runs",
        }
        files: list[Path] = []
        for current_text, directories, filenames in os.walk(path, followlinks=False):
            current = Path(current_text)
            directories[:] = sorted(
                (
                    name for name in directories
                    if name.lower() not in ignored_directories
                    and not (current / name).is_symlink()
                ),
                key=str.casefold,
            )
            files.extend(
                current / name
                for name in filenames
                if Path(name).suffix.lower() in {".sv", ".v"}
            )
        return sorted(files, key=lambda item: item.as_posix().casefold())
    return []


# ── Intelligence helpers ──────────────────────────────────────────

def auto_detect_design(report_path):
    text = report_path.read_text(errors="replace")[:3000]
    m = re.search(r"\| Design\s*:\s*(\S+)", text)
    if m:
        return m.group(1)
    m = re.search(r"Design\s*:\s*(\S+)", text)
    if m:
        return m.group(1)
    return report_path.stem.replace("_timing", "").replace("_report", "")


def auto_detect_clock(paths):
    for path in paths or []:
        if path.requirement_ns > 0:
            return path.requirement_ns
    return 10.0


def compute_smart_max_iter(wns, logic_depth):
    if abs(wns) > 5.0 or logic_depth > 40:
        return 25
    if abs(wns) > 2.0 or logic_depth > 25:
        return 20
    return 15


# ══════════════════════════════════════════════════════════════════
# RTL MODE PIPELINE (NEW in v2)
# ══════════════════════════════════════════════════════════════════


def run_rtl_mode(
    rtl_files: list[Path],
    top_module: str = "",
    clock_period_ns: float = 20.0,
    clock_port: str = "clk",
    max_iterations: int = 10,
    save_only: bool = False,
    no_ai: bool = False,
    input_sdc_path: Path | None = None,
    platform: str | None = None,
    pdk_root: Path | None = None,
    corner_libraries: dict[str, list[Path]] | None = None,
    fixed_iterations: bool = False,
    require_llm: bool = False,
):
    """
    Full RTL-aware timing closure pipeline.

    Steps:
      1. Read RTL files
      2. Yosys synthesis → parameter analysis
      3. AI inference → optimization proposals
      4. OpenROAD PnR iteration loop
      5. Generate results
    """
    banner()
    t_start = time.time()
    ai_timing_actions: list[dict[str, object]] = []

    rtl_input_manifest = []
    resolved_rtl_files = []
    try:
        for source in rtl_files:
            source_path = Path(source).expanduser().resolve(strict=True)
            source_bytes = source_path.read_bytes()
            resolved_rtl_files.append(source_path)
            rtl_input_manifest.append({
                "path": str(source_path),
                "size_bytes": len(source_bytes),
                "sha256": hashlib.sha256(source_bytes).hexdigest(),
            })
    except OSError as exc:
        fail(f"Cannot read RTL input {source}: {exc}")
        raise SystemExit(2)
    rtl_files = resolved_rtl_files
    source_rtl_files = list(rtl_files)
    unsafe_source_names = sorted(
        {
            source_path.name
            for source_path in rtl_files
            if not re.fullmatch(r"[A-Za-z0-9_.+-]+", source_path.name)
        }
    )
    if unsafe_source_names:
        fail(
            "RTL filenames may contain only letters, numbers, dot, underscore, plus, and hyphen: "
            + ", ".join(unsafe_source_names[:10])
        )
        raise SystemExit(2)
    source_name_counts: dict[str, int] = {}
    for source_path in rtl_files:
        source_name_counts[source_path.name] = source_name_counts.get(source_path.name, 0) + 1
    duplicate_source_names = sorted(
        name for name, count in source_name_counts.items() if count > 1
    )
    if duplicate_source_names:
        fail(
            "RTL sources with duplicate basenames cannot be staged safely: "
            + ", ".join(duplicate_source_names[:10])
        )
        raise SystemExit(2)

    source_sdc_path = None
    source_sdc_bytes = None
    source_sdc_text = None
    source_sdc_sha256 = None
    normalized_corner_libraries = None
    corner_library_manifest = []
    pdk_root_path = None
    try:
        if pdk_root is not None:
            pdk_root_path = Path(pdk_root).expanduser().resolve(strict=True)
            if not pdk_root_path.is_dir():
                raise ValueError(f"PDK root is not a directory: {pdk_root_path}")
        # Validation also checks the ORFS variable names and Make-safe paths.
        merge_multicorner_config("", corner_libraries)
        if corner_libraries:
            normalized_corner_libraries = {
                name.lower(): [Path(path).expanduser().resolve(strict=True) for path in paths]
                for name, paths in corner_libraries.items()
            }
            for name in sorted(normalized_corner_libraries):
                for library in normalized_corner_libraries[name]:
                    library_bytes = library.read_bytes()
                    corner_library_manifest.append({
                        "corner": name,
                        "path": str(library),
                        "size_bytes": len(library_bytes),
                        "sha256": hashlib.sha256(library_bytes).hexdigest(),
                    })
    except (OSError, ValueError) as exc:
        fail(f"Invalid multi-corner Liberty configuration: {exc}")
        raise SystemExit(2)
    if input_sdc_path is not None:
        try:
            source_sdc_path = Path(input_sdc_path).expanduser().resolve(strict=True)
            source_sdc_bytes = source_sdc_path.read_bytes()
            source_sdc_text = source_sdc_bytes.decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            fail(f"Cannot read supplied SDC {input_sdc_path}: {exc}")
            raise SystemExit(2)
        sdc_error = validate_sdc_text(source_sdc_text)
        if sdc_error:
            fail(f"Invalid supplied SDC {source_sdc_path}: {sdc_error}")
            raise SystemExit(2)
        source_sdc_sha256 = hashlib.sha256(source_sdc_bytes).hexdigest()
        ok(f"Supplied SDC: {source_sdc_path}")

    kv("Mode", f"{C.CYAN}RTL Analysis{C.RESET}")
    kv("Files", f"{len(rtl_files)} RTL files")
    for f in rtl_files:
        info(f"  {f.name}")

    # ════════════════════════════════════════════════════════════════
    # STEP 1: READ & VALIDATE RTL
    # ════════════════════════════════════════════════════════════════
    section(1, "Read & Validate RTL")

    # Read all source files
    rtl_sources = {}
    for f in rtl_files:
        try:
            text = f.read_text(errors="replace")
            # Clean up verilator pragmas and timescale (Yosys doesn't need them)
            text = re.sub(r'/\*\s*verilator\s+lint_\w+\s+\w+\s*\*/', '', text)
            text = re.sub(r'`timescale\s+\S+\s*/\s*\S+', '', text)
            rtl_sources[f.name] = text.strip()
            ok(f"{f.name} — {len(text)} chars")
        except Exception as e:
            fail(f"{f.name} — {e}")

    if not rtl_sources:
        fail("No valid RTL files to analyze")
        return

    if not math.isfinite(float(clock_period_ns)) or float(clock_period_ns) <= 0:
        fail("Clock period must be a finite number greater than zero")
        raise SystemExit(2)
    if not isinstance(max_iterations, int) or not 1 <= max_iterations <= 100:
        fail("Maximum iterations must be an integer from 1 to 100")
        raise SystemExit(2)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", str(clock_port)):
        fail("Clock port must be a simple Verilog identifier")
        raise SystemExit(2)

    # Auto-detect top module
    modules_by_source: dict[str, list[str]] = {}
    for source_name, source_text in rtl_sources.items():
        uncommented = re.sub(r"/\*.*?\*/", "", source_text, flags=re.DOTALL)
        uncommented = re.sub(r"(?m)//.*$", "", uncommented)
        modules_by_source[source_name] = re.findall(
            r"\bmodule\s+(?:automatic\s+)?([A-Za-z_][A-Za-z0-9_$]*)",
            uncommented,
        )
    declared_modules = {
        module_name
        for source_modules in modules_by_source.values()
        for module_name in source_modules
    }
    if top_module and top_module not in declared_modules:
        fail(f"Top module {top_module!r} was not declared in the selected RTL sources")
        raise SystemExit(2)
    if not top_module:
        top_file_candidates = [
            module_name
            for source_name, source_modules in modules_by_source.items()
            if Path(source_name).stem.endswith("_top")
            for module_name in source_modules
        ]
        if len(set(top_file_candidates)) == 1:
            top_module = top_file_candidates[0]
        elif len(declared_modules) == 1:
            top_module = next(iter(declared_modules))
        else:
            filename_matches = {
                module_name
                for source_name, source_modules in modules_by_source.items()
                for module_name in source_modules
                if Path(source_name).stem == module_name
            }
            if len(filename_matches) == 1:
                top_module = next(iter(filename_matches))
            else:
                fail("Could not infer one RTL top module unambiguously; enter it in the Top module field or use --top")
                raise SystemExit(2)

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", str(top_module)):
        fail(f"Top module must be a simple Verilog identifier: {top_module!r}")
        raise SystemExit(2)

    from src.analyzers.sv2v_support import convert_wildcard_package_rtl

    try:
        physical_rtl_files, rtl_conversion = convert_wildcard_package_rtl(
            source_rtl_files,
            top_module,
            Path("gli_flow_runs") / top_module / "rtl_conversion",
        )
    except RuntimeError as exc:
        fail(str(exc))
        raise SystemExit(2)
    if rtl_conversion:
        ok(
            f"SystemVerilog package imports converted with sv2v "
            f"({len(physical_rtl_files)} Verilog modules)"
        )
    else:
        physical_rtl_files = source_rtl_files

    kv("Top module", top_module, C.BOLD)
    kv("Clock", f"{clock_period_ns}ns ({1000/clock_period_ns:.0f}MHz)")

    # ════════════════════════════════════════════════════════════════
    # STEP 2: YOSYS SYNTHESIS + PARAMETER ANALYSIS
    # ════════════════════════════════════════════════════════════════
    section(2, "Synthesis & Parameter Analysis")

    analyzer = RTLAnalyzer(platform=platform)
    info(f"Yosys: {analyzer.yosys_exe}")
    info(f"OpenROAD: {analyzer.openroad_exe}")
    info(f"Platform: {analyzer.platform}")
    if analyzer.liberty_file:
        info(f"Liberty: {Path(analyzer.liberty_file).name}")

    t0 = time.time()
    analysis = analyzer.analyze(
        rtl_files=physical_rtl_files,
        top_module=top_module,
        clock_period_ns=clock_period_ns,
        clock_port=clock_port,
        input_sdc_path=source_sdc_path,
    )
    synth_time = time.time() - t0

    if analysis.errors:
        for err in analysis.errors:
            fail(err)
        if not analysis.resources:
            fail("Synthesis failed — cannot continue")
            # Show log
            if analysis.synthesis_log:
                print(f"\n{C.DIM}--- Synthesis Log (last 2000 chars) ---{C.RESET}")
                print(analysis.synthesis_log[-2000:])
            return

    ok(f"Synthesis completed in {synth_time:.1f}s")
    if analysis.netlist_path:
        ok(f"Netlist: {analysis.netlist_path}")

    # Display individual parameter results
    print(f"\n  {C.BOLD}═══ Parameter Analysis Results ═══{C.RESET}")

    # 2a. Resource Utilization
    print(f"\n  {C.BOLD}[A] Resource Utilization{C.RESET}")
    if analysis.resources:
        r = analysis.resources
        kv("  Cells", str(r.num_cells))
        kv("  Flip-flops", str(r.num_flops))
        kv("  Wires", str(r.num_wires))
        kv("  Memories", f"{r.num_memories} ({r.memory_bits} bits)")
        kv("  MUXes", str(r.num_muxes))
        kv("  Est. area", f"{r.area_um2:.0f} um²")
        if r.cell_breakdown:
            print(f"  {C.DIM}Cell breakdown:{C.RESET}")
            for cell, count in sorted(r.cell_breakdown.items(), key=lambda x: -x[1])[:10]:
                print(f"    {C.DIM}{cell}: {count}{C.RESET}")

    # 2b. Fanout Analysis
    print(f"\n  {C.BOLD}[B] Fanout Analysis{C.RESET}")
    if analysis.fanout:
        fa = analysis.fanout
        kv("  Total nets", str(fa.total_nets))
        kv("  Max fanout", str(fa.max_fanout), C.RED if fa.max_fanout > 64 else C.YELLOW if fa.max_fanout > 16 else C.GREEN)
        kv("  Avg fanout", f"{fa.avg_fanout:.1f}")
        kv("  High-fanout", f"{len(fa.high_fanout_nets)} nets (>{fa.threshold})", C.RED if fa.high_fanout_nets else C.GREEN)

        if fa.distribution:
            print(f"  {C.DIM}Distribution:{C.RESET}")
            for bucket, count in fa.distribution.items():
                bar = "█" * min(count // max(1, fa.total_nets // 50), 40)
                print(f"    {bucket:>6}: {count:>5}  {C.CYAN}{bar}{C.RESET}")

        if fa.high_fanout_nets:
            print(f"  {C.BOLD}Top high-fanout nets:{C.RESET}")
            for net in fa.high_fanout_nets[:8]:
                color = C.RED if net.fanout > 64 else C.YELLOW
                print(f"    {color}fo={net.fanout:>4}{C.RESET}  {net.net_name}")

    # 2c. Logic Depth
    print(f"\n  {C.BOLD}[C] Logic Depth{C.RESET}")
    if analysis.logic_depth:
        ld = analysis.logic_depth
        kv("  Max depth", str(ld.max_depth), C.RED if ld.max_depth > 20 else C.YELLOW if ld.max_depth > 10 else C.GREEN)
        kv("  Avg depth", f"{ld.avg_depth:.1f}")
        if ld.deep_paths:
            print(f"  {C.DIM}Deep paths:{C.RESET}")
            for dp in ld.deep_paths[:5]:
                print(f"    {C.DIM}{dp}{C.RESET}")

    # 2d. Critical Paths (STA)
    print(f"\n  {C.BOLD}[D] Pre-PnR STA Estimate (not routed timing closure){C.RESET}")
    if analysis.critical_paths:
        cp = analysis.critical_paths
        status_color = C.GREEN if cp.timing_met else C.RED
        status = "TIMING MET" if cp.timing_met else "TIMING VIOLATED"
        kv("  Status", status, status_color)
        kv("  WNS", f"{cp.wns_ns:+.3f}ns", status_color)
        kv("  TNS", f"{cp.tns_ns:+.3f}ns")
        kv("  Violations", str(cp.num_violations))

        if cp.paths:
            print(f"  {C.BOLD}Critical paths:{C.RESET}")
            for i, p in enumerate(cp.paths[:5], 1):
                color = C.RED if p.slack_ns < 0 else C.GREEN
                print(f"    #{i} slack={color}{p.slack_ns:+.3f}ns{C.RESET}  {p.startpoint} → {p.endpoint}")
    else:
        info("  STA timing evidence unavailable (mapped netlist, OpenSTA, or Liberty missing)")

    # ════════════════════════════════════════════════════════════════
    # STEP 3: OPTIMIZATION PLAN — LLM OR DETERMINISTIC
    # ════════════════════════════════════════════════════════════════
    section(3, "Optimization Plan" if no_ai else "AI Intelligence — Analyze & Propose")

    inference_caller = _resolve_inference_caller(
        no_ai,
        lambda: make_smart_caller(AICREDITS_RTL, "RTL Analyzer"),
        lambda: make_smart_caller(AICREDITS_OPTIMIZER, "Optimizer"),
    )

    endpoint = None
    if no_ai:
        info("--no-ai: deterministic planning; external LLM requests disabled")
    elif inference_caller:
        endpoint = _caller_endpoint(inference_caller, AICREDITS_RTL)
        ok(f"AI Intelligence: connected ({endpoint.provider}/{endpoint.model})")
    else:
        warn("No API key — using deterministic inference (set AICREDITS_API_KEY or GEMINI_API_KEY)")

    endpoint_name = f"{endpoint.provider}/{endpoint.model}" if endpoint else ""
    engine = AIInferenceEngine(llm_caller=inference_caller, llm_provider=endpoint_name)

    t0 = time.time()
    plan = engine.infer(
        analysis=analysis,
        rtl_sources=rtl_sources,
        target_platform=analyzer.platform,
        clock_period_ns=clock_period_ns,
    )
    infer_time = time.time() - t0

    if require_llm and plan.inference_source != "llm":
        fail(
            "A live LLM response was required, but inference used "
            f"{plan.inference_source!r}; stopping before physical runs."
        )
        raise SystemExit(3)

    ok(f"Inference completed in {infer_time:.1f}s")

    # Display the optimization plan
    print(f"\n  {C.BOLD}═══ Optimization Plan ═══{C.RESET}")
    if plan.summary:
        print(f"  {plan.summary[:500]}")

    if plan.rtl_changes:
        print(f"\n  {C.BOLD}RTL Changes ({len(plan.rtl_changes)}):{C.RESET}")
        for ch in plan.rtl_changes:
            conf_color = {"high": C.GREEN, "medium": C.YELLOW, "low": C.RED}.get(ch.confidence, C.DIM)
            print(f"\n    {C.CYAN}#{ch.priority}{C.RESET} {conf_color}[{ch.confidence}]{C.RESET} {C.BOLD}{ch.change_type}{C.RESET}")
            print(f"      Module: {ch.module}")
            print(f"      {ch.description}")
            if ch.expected_improvement:
                print(f"      {C.GREEN}Expected: {ch.expected_improvement}{C.RESET}")
            if ch.code_before:
                print(f"      {C.DIM}Before:{C.RESET}")
                for line in ch.code_before.splitlines()[:5]:
                    print(f"        {C.RED}- {line}{C.RESET}")
            if ch.code_after:
                print(f"      {C.DIM}After:{C.RESET}")
                for line in ch.code_after.splitlines()[:5]:
                    print(f"        {C.GREEN}+ {line}{C.RESET}")

    if plan.constraint_changes:
        print(f"\n  {C.BOLD}Constraint Changes ({len(plan.constraint_changes)}):{C.RESET}")
        for cc in plan.constraint_changes:
            conf_color = {"high": C.GREEN, "medium": C.YELLOW, "low": C.RED}.get(cc.confidence, C.DIM)
            print(
                f"    {C.YELLOW}{cc.parameter}{C.RESET} → {C.BOLD}{cc.proposed_value}{C.RESET}  "
                f"{conf_color}[{cc.confidence}]{C.RESET}  {C.DIM}[{cc.category}]{C.RESET}"
            )
            if cc.rationale:
                print(f"      {C.DIM}{cc.rationale[:120]}{C.RESET}")

    if plan.estimated_wns_improvement_ns:
        kv("\n  Est. WNS improvement", f"{plan.estimated_wns_improvement_ns:+.3f}ns", C.GREEN)
    if plan.estimated_area_reduction_pct:
        kv("  Est. area reduction", f"{plan.estimated_area_reduction_pct:.1f}%", C.GREEN)
    if plan.risk_assessment:
        print(f"  {C.BOLD}Risk:{C.RESET} {plan.risk_assessment[:200]}")

    # ── Output parser/sanitizer (shared by apply_ai_changes + _ai_fix_critical_path)
    def _sanitize_rtl_output_shared(raw: str, mode: str) -> str:
        """Parse and clean raw LLM output before using it as RTL.
        mode: 'patch' or 'rewrite'
        """
        import re as _r
        text = raw

        # 1. Strip markdown code fences
        fence_pat = r'```(?:verilog|systemverilog|sv|system_verilog|hdl)?\s*\n(.*?)```'
        fence_m = _r.search(fence_pat, text, _r.DOTALL | _r.IGNORECASE)
        if fence_m:
            text = fence_m.group(1)
        elif text.startswith('```'):
            lines = text.split('\n')
            if lines[0].startswith('```'):
                lines = lines[1:]
            if lines and lines[-1].strip() == '```':
                lines = lines[:-1]
            text = '\n'.join(lines)

        # 2. Strip LLM preamble/commentary
        if mode == 'rewrite':
            m_start = _r.search(r'^(\s*(?:module\s|`timescale|package\s|//|/\*))', text, _r.MULTILINE)
            if m_start and m_start.start() > 0:
                preamble = text[:m_start.start()]
                if not any(kw in preamble for kw in ['module ', 'always', 'assign ', 'wire ', 'reg ', 'logic ']):
                    text = text[m_start.start():]
        elif mode == 'patch':
            patch_start = text.find('<<<FIND')
            if patch_start > 0:
                text = text[patch_start:]

        # 3. Strip trailing commentary
        if mode == 'rewrite':
            last_end = text.rfind('endmodule')
            if last_end >= 0:
                end_pos = last_end + len('endmodule')
                remainder = text[end_pos:].strip()
                if remainder and not remainder.startswith('//') and any(c.isalpha() for c in remainder[:50]):
                    text = text[:end_pos] + '\n'
        elif mode == 'patch':
            last_close = text.rfind('>>>')
            if last_close >= 0:
                text = text[:last_close + 3]

        # 4. Remove technology-specific cells
        tech_cells = ['BUFG', 'IBUF', 'OBUF', 'BUFGCE', 'MMCM', 'PLL',
                      'sky130_fd_sc_hd__buf', 'sky130_fd_sc_hd__inv']
        for cell in tech_cells:
            text = _r.sub(rf'^\s*{_r.escape(cell)}\b.*?;\s*\n', '', text, flags=_r.MULTILINE)

        # 5. Fix Yosys-incompatible constructs
        text = _r.sub(r'^\s*break\s*;\s*$', '', text, flags=_r.MULTILINE)
        text = _r.sub(r"\b\w+'(\()", r'\1', text)
        text = _r.sub(r'\b(unique|priority)\s+case\b', 'case', text)

        # 6. Clean up excessive blank lines
        text = _r.sub(r'\n{4,}', '\n\n\n', text)

        return text.strip()

    # ── Helper: apply ALL AI changes to RTL + constraints ─────────
    def apply_ai_changes_to_files(
        plan,
        src_dir: Path,
        config_mk_path: Path,
        sdc_path: Path,
        rtl_files_map: dict,       # {filename: current_text}
        llm_caller,
        clock_period_ns: float,
    ) -> dict:
        """Apply AI-proposed RTL changes + constraint changes to actual files.
        Returns dict of {filename: modified_text} for RTL files."""
        modified = dict(rtl_files_map)  # start with current versions

        def _yosys_check(files_map: dict) -> tuple[bool, str]:
            """Quick Yosys syntax/elaboration check on a set of RTL files.
            Returns (ok, error_message)."""
            import tempfile, subprocess, shutil as _sh
            yosys = _sh.which("yosys") or "/opt/homebrew/bin/yosys"
            with tempfile.TemporaryDirectory(prefix="gli_check_") as tmpd:
                tmpd = Path(tmpd)
                for fn, txt in files_map.items():
                    (tmpd / fn).write_text(txt)
                # Build read commands for all files
                reads = "; ".join(
                    f"read_verilog -sv {tmpd / fn}"
                    for fn in sorted(files_map)
                )
                cmd = [yosys, "-p", f"{reads}; hierarchy -auto-top; proc"]
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                    if r.returncode != 0:
                        # Extract the ERROR line
                        for line in r.stderr.split('\n') + r.stdout.split('\n'):
                            if 'ERROR' in line:
                                return False, line.strip()
                        return False, r.stderr[-200:] if r.stderr else "unknown error"
                    return True, ""
                except Exception as e:
                    return False, str(e)

        # ── 0. Output parsers/sanitizers ─────────────────────────────
        def _sanitize_rtl_output(raw: str, mode: str) -> str:
            """Delegate to shared sanitizer."""
            return _sanitize_rtl_output_shared(raw, mode)

        def _sanitize_constraint_value(param: str, value: str) -> str:
            """Parse and clean a constraint value from AI output before writing."""
            import re as _r
            val = value.strip()

            # Strip unit suffixes universally
            val = _r.sub(r'\s*(ns|ps|us|ms|MHz|GHz|KHz|um|nm|mm)\b', '', val).strip()

            # Strip trailing punctuation the AI might add
            val = val.rstrip('.,;:')

            # Remove quotes
            val = val.strip('"').strip("'")

            param_lower = param.lower()

            # Validate numeric constraints have numeric values
            numeric_params = {
                'place_density', 'core_utilization', 'tns_end_percent',
                'setup_slack_margin', 'hold_slack_margin', 'cts_buf_distance',
                'max_fanout', 'clock_period', 'clock_uncertainty',
                'place_density_lb_addon',
            }
            if any(np in param_lower for np in numeric_params):
                # Extract just the number
                m = _r.match(r'^([+-]?[\d.]+)', val)
                if m:
                    val = m.group(1)
                else:
                    # Non-numeric garbage — return original stripped value as fallback
                    warn(f"  Non-numeric value '{value}' for {param} — using as-is")

            # Clamp known ranges
            try:
                num = float(val)
                if 'place_density' in param_lower and not 'addon' in param_lower:
                    num = max(0.10, min(0.99, num))
                    val = f"{num:.2f}"
                elif 'core_utilization' in param_lower:
                    num = max(10, min(90, num))
                    val = str(int(num))
                elif 'max_fanout' in param_lower:
                    num = max(4, min(256, num))
                    val = str(int(num))
                elif 'clock_period' in param_lower:
                    num = max(0.5, min(1000, num))
                    val = f"{num:.1f}" if num != int(num) else str(int(num))
                elif 'clock_uncertainty' in param_lower:
                    num = max(0.0, min(5.0, num))
                    val = f"{num:.2f}"
            except ValueError:
                pass

            return val

        # ── 1. Apply RTL changes via LLM ─────────────────────────────
        if plan.rtl_changes and llm_caller:
            # Group RTL changes by module/file
            changes_by_file = {}
            for ch in plan.rtl_changes:
                # Determine target file
                target = ch.file or ""
                if not target:
                    # Match module name to filename
                    for fname in modified:
                        if ch.module and ch.module in fname:
                            target = fname
                            break
                    if not target:
                        # Default to first file containing the module name
                        for fname, text in modified.items():
                            if ch.module and f"module {ch.module}" in text:
                                target = fname
                                break
                if target:
                    changes_by_file.setdefault(target, []).append(ch)

            for fname, changes in changes_by_file.items():
                if fname not in modified:
                    warn(f"RTL target file '{fname}' not found — skipping")
                    continue

                original = modified[fname]
                change_descriptions = []
                for ch in changes:
                    desc = f"  - [{ch.change_type}] {ch.description}"
                    if ch.code_before:
                        desc += f"\n    BEFORE:\n{ch.code_before}"
                    if ch.code_after:
                        desc += f"\n    AFTER:\n{ch.code_after}"
                    change_descriptions.append(desc)

                exact_candidate = apply_exact_rtl_proposals(original, changes)
                if exact_candidate is not None:
                    test_files = dict(modified)
                    test_files[fname] = exact_candidate
                    yosys_ok, yosys_err = _yosys_check(test_files)
                    if yosys_ok:
                        modified[fname] = exact_candidate
                        ok(
                            f"Applied {len(changes)} exact AI RTL proposal(s) to {fname} "
                            "(Yosys ✓); no rewrite request needed"
                        )
                    else:
                        warn(
                            f"AI RTL proposal for {fname} failed Yosys validation: {yosys_err}; "
                            "keeping the original RTL"
                        )
                    continue

                # For large files (>8K chars), use surgical patch approach
                # to avoid LLM output truncation
                is_large = len(original) > 8000

                if is_large:
                    prompt = (
                        "You are an expert RTL engineer. I need you to generate ONLY the "
                        "specific code patches for the changes below. Do NOT output the "
                        "entire file.\n\n"
                        "Output format — one or more patch blocks like this:\n"
                        "<<<FIND\n"
                        "exact lines to find in the original file\n"
                        ">>>\n"
                        "<<<REPLACE\n"
                        "replacement lines\n"
                        ">>>\n\n"
                        "RULES:\n"
                        "- FIND blocks must match EXACTLY (same whitespace, same text)\n"
                        "- Include enough context lines (3-5 surrounding lines) to make "
                        "each FIND block unique\n"
                        "- Keep Yosys-compatible (no unpacked arrays in ports, no 'break', "
                        "no type casts like type'(expr))\n"
                        "- Do NOT add BUFG or technology-specific cells\n"
                        "- CRITICAL: In always_comb blocks, ALL signals on the LHS must "
                        "be assigned in EVERY branch, otherwise Yosys infers latches "
                        "and errors out. If adding new pipeline stage signals, initialize "
                        "them at the top of the always_comb block with default values.\n"
                        "- For pipelining: add pipeline registers (always_ff @(posedge clk)) "
                        "to break long combinational paths. Separate the combinational "
                        "next-state logic (always_comb) from the register update (always_ff).\n"
                        "- For register replication: duplicate high-fanout registers and "
                        "split their load\n"
                        "- Preserve module interfaces exactly (same ports)\n"
                        f"- Target clock period: {clock_period_ns}ns\n\n"
                        f"CHANGES TO APPLY:\n" + "\n".join(change_descriptions) + "\n\n"
                        f"ORIGINAL FILE ({fname}):\n{original}"
                    )
                else:
                    prompt = (
                        "You are an expert RTL engineer. Apply the following changes to "
                        "this Verilog/SystemVerilog file. Output ONLY the complete "
                        "modified file — no explanations, no markdown fences.\n\n"
                        "IMPORTANT RULES:\n"
                        "- Keep Yosys-compatible (no unpacked arrays in ports, no 'break', "
                        "no type casts like type'(expr))\n"
                        "- Do NOT add BUFG or technology-specific cells\n"
                        "- For pipelining: add pipeline registers (always @(posedge clk)) "
                        "to break long combinational paths\n"
                        "- For register replication: duplicate high-fanout registers and "
                        "split their load\n"
                        "- Preserve module interfaces exactly (same ports)\n"
                        f"- Target clock period: {clock_period_ns}ns\n\n"
                        f"CHANGES TO APPLY:\n" + "\n".join(change_descriptions) + "\n\n"
                        f"ORIGINAL FILE ({fname}):\n{original}"
                    )

                try:
                    info(f"  Applying {len(changes)} RTL change(s) to {fname} "
                         f"({'patch' if is_large else 'rewrite'} mode, {len(original)} chars)...")
                    result = llm_caller(
                        "You are an expert ASIC RTL engineer. Output only what is requested.",
                        prompt,
                    )
                    result = strip_markdown_fences(result).strip()
                    result = _sanitize_rtl_output(result, 'patch' if is_large else 'rewrite')

                    if is_large:
                        # Parse and apply patches
                        import re as _re
                        patches = _re.findall(
                            r'<<<FIND\n(.*?)\n>>>\s*\n<<<REPLACE\n(.*?)\n>>>',
                            result, _re.DOTALL,
                        )
                        if patches:
                            patched = original
                            applied = 0
                            for find_text, replace_text in patches:
                                find_text = find_text.strip('\n')
                                replace_text = replace_text.strip('\n')
                                if find_text in patched:
                                    patched = patched.replace(find_text, replace_text, 1)
                                    applied += 1
                                else:
                                    # Try with relaxed whitespace
                                    find_normalized = ' '.join(find_text.split())
                                    lines = patched.split('\n')
                                    for li in range(len(lines)):
                                        window = '\n'.join(lines[li:li+find_text.count('\n')+1])
                                        if ' '.join(window.split()) == find_normalized:
                                            patched = patched.replace(window, replace_text, 1)
                                            applied += 1
                                            break
                            if applied > 0:
                                # Verify with Yosys before accepting
                                test_files = dict(modified)
                                test_files[fname] = patched
                                yosys_ok, yosys_err = _yosys_check(test_files)
                                if yosys_ok:
                                    modified[fname] = patched
                                    ok(f"  Applied {applied}/{len(patches)} patches to {fname} (Yosys ✓)")
                                elif "endmodule" in patched:
                                    warn(f"  Yosys check failed: {yosys_err}")
                                    warn(f"  Keeping original {fname} (patches caused synthesis errors)")
                                else:
                                    warn(f"  Patched {fname} missing endmodule — keeping original")
                            else:
                                warn(f"  No patches matched in {fname} — keeping original")
                        else:
                            warn(f"  No valid patches found in LLM output for {fname}")
                    else:
                        # Full rewrite mode for small files
                        if "module " in result and "endmodule" in result:
                            test_files = dict(modified)
                            test_files[fname] = result
                            yosys_ok, yosys_err = _yosys_check(test_files)
                            if yosys_ok:
                                modified[fname] = result
                                ok(f"  Applied RTL changes to {fname} ({len(original)}→{len(result)} chars) (Yosys ✓)")
                            else:
                                warn(f"  Yosys check failed: {yosys_err}")
                                warn(f"  Keeping original {fname}")
                        else:
                            warn(f"  LLM output for {fname} looks invalid — keeping original")
                except Exception as e:
                    warn(f"  Failed to apply RTL changes to {fname}: {e}")

        # ── 2. Apply constraint changes to config.mk ─────────────────
        if plan.constraint_changes and config_mk_path.exists():
            config_text = config_mk_path.read_text()
            added_lines = []
            for cc in plan.constraint_changes:
                if cc.category in ("pnr", "synthesis"):
                    param = cc.parameter.upper()
                    # Map to ORFS variable names
                    orfs_name = {
                        "MAX_FANOUT_CONSTRAINT": "MAX_FANOUT",
                        "SET_MAX_FANOUT": "MAX_FANOUT",
                        "MAX_FANOUT": "MAX_FANOUT",
                        "CORE_UTILIZATION": "CORE_UTILIZATION",
                        "PLACE_DENSITY": "PLACE_DENSITY",
                        "CTS_BUF_DISTANCE": "CTS_BUF_DISTANCE",
                        "SETUP_SLACK_MARGIN": "SETUP_SLACK_MARGIN",
                        "HOLD_SLACK_MARGIN": "HOLD_SLACK_MARGIN",
                    }.get(param, param)
                    # Skip non-ORFS params
                    if orfs_name in ("SET_DONT_TOUCH",):
                        continue
                    # Sanitize the value before writing
                    clean_val = _sanitize_constraint_value(orfs_name, cc.proposed_value)
                    # Update or add
                    pattern = rf'^export\s+{re.escape(orfs_name)}\s*=.*$'
                    replacement = f"export {orfs_name} = {clean_val}"
                    if re.search(pattern, config_text, re.MULTILINE):
                        config_text = re.sub(pattern, replacement, config_text, flags=re.MULTILINE)
                    else:
                        added_lines.append(replacement)
            if added_lines:
                config_text = config_text.rstrip() + "\n" + "\n".join(added_lines) + "\n"
            config_mk_path.write_text(config_text)

        # ── 3. Apply SDC changes ─────────────────────────────────────
        if plan.constraint_changes and sdc_path.exists():
            sdc_text = sdc_path.read_text()
            for cc in plan.constraint_changes:
                if cc.category == "sdc":
                    param = cc.parameter.lower()
                    val = _sanitize_constraint_value(cc.parameter, cc.proposed_value)
                    if "clock_uncertainty" in param:
                        if "set_clock_uncertainty" not in sdc_text:
                            sdc_text += f"\nset_clock_uncertainty {val} [get_clocks core_clock]\n"
                    elif "clock_period" in param:
                        sdc_text = re.sub(
                            r'set clk_period\s+[\d.]+',
                            f'set clk_period {val}',
                            sdc_text,
                        )
                    # Skip non-SDC params like max_fanout_constraint, max_logic_depth
            sdc_path.write_text(sdc_text)

        # ── 4. Write modified RTL to ORFS src dir ────────────────────
        for fname, text in modified.items():
            (src_dir / fname).write_text(text + "\n")

        return modified

    # ════════════════════════════════════════════════════════════════
    # STEP 4: OPENROAD PnR ITERATION LOOP
    # ════════════════════════════════════════════════════════════════
    section(4, "OpenROAD PnR Iteration Loop")

    orfs = ORFSRunner(
        platform=platform,
        pdk_root=str(pdk_root_path) if pdk_root_path is not None else "",
    )
    orfs_status = orfs.check_status()
    orfs_ready = orfs_status["ready"]
    gds_staging = None
    staged_best_gds: Path | None = None
    physical_baseline_evidence = {}

    if not orfs_ready:
        missing = [k for k, v in orfs_status.items() if not v and k != "ready"]
        warn(f"OpenROAD not available ({', '.join(missing)})")
        info("Run ./setup_openroad.sh to enable real PnR validation")
        info("Skipping to constraint file generation...")
    else:
        ok(f"OpenROAD: ready")

        # Keep GLI inputs and outputs out of ORFS example and user design names.
        target_design = make_orfs_design_nickname(orfs.platform, top_module, physical_rtl_files)
        src_dir = orfs.orfs_dir / "flow" / "designs" / "src" / target_design
        src_dir.mkdir(parents=True, exist_ok=True)

        from src.analyzers.rtl_analyzer import (
            preprocess_for_yosys, rewrite_instantiations,
            strip_sv_break, fix_sv_function_return, fix_sv_type_casts,
        )
        preprocessed_srcs = {}
        all_mod_ports = {}
        for f in physical_rtl_files:
            text = f.read_text(errors="replace")
            text = re.sub(r'/\*\s*verilator\s+lint_\w+\s+\w+\s*\*/', '', text)
            text = re.sub(r'`timescale\s+\S+\s*/\s*\S+', '', text)
            text = strip_sv_break(text.strip())
            text = fix_sv_function_return(text)
            text = fix_sv_type_casts(text)
            processed, port_info = preprocess_for_yosys(text)
            preprocessed_srcs[f.name] = processed
            all_mod_ports.update(port_info)
        for f in physical_rtl_files:
            final = rewrite_instantiations(preprocessed_srcs[f.name], all_mod_ports)
            (src_dir / f.name).write_text(final + "\n")

        # Each source set gets a GLI-owned ORFS nickname. DESIGN_NAME remains
        # the real RTL top; DESIGN_NICKNAME isolates source, config, and results.
        info(f"Creating isolated ORFS design for {top_module} ({target_design})...")
        design_dir = orfs.orfs_dir / "flow" / "designs" / orfs.platform / target_design
        design_dir.mkdir(parents=True, exist_ok=True)
        estimated_cells = analysis.resources.num_cells if analysis.resources else 0
        default_core_utilization = 5 if 0 < estimated_cells <= 100 else 40
        config_mk = design_dir / "config.mk"
        config_mk.write_text(
            f"export DESIGN_NAME = {top_module}\n"
            f"export DESIGN_NICKNAME = {target_design}\n"
            f"export PLATFORM    = {orfs.platform}\n"
            f"export VERILOG_FILES = $(sort $(wildcard $(DESIGN_HOME)/src/$(DESIGN_NICKNAME)/*.sv)) "
            f"$(sort $(wildcard $(DESIGN_HOME)/src/$(DESIGN_NICKNAME)/*.v))\n"
            f"export SDC_FILE      = $(DESIGN_HOME)/$(PLATFORM)/$(DESIGN_NICKNAME)/constraint.sdc\n"
            f"\n"
            f"export CORE_UTILIZATION = {default_core_utilization}\n"
            f"export TNS_END_PERCENT  = 100\n"
            f"export PLACE_DENSITY_LB_ADDON = 0.2\n"
        )

        sdc_file = design_dir / "constraint.sdc"
        sdc_file.write_text(
            f"current_design {top_module}\n"
            f"set clk_name  core_clock\n"
            f"set clk_port_name {clock_port}\n"
            f"set clk_period {clock_period_ns}\n"
            f"set clk_io_pct 0.2\n"
            f"\n"
            f"set clk_port [get_ports $clk_port_name]\n"
            f"create_clock -name $clk_name -period $clk_period $clk_port\n"
            f"\n"
            f"set non_clock_inputs [all_inputs -no_clocks]\n"
            f"set_input_delay  [expr $clk_period * $clk_io_pct] -clock $clk_name $non_clock_inputs\n"
            f"set_output_delay [expr $clk_period * $clk_io_pct] -clock $clk_name [all_outputs]\n"
        )

        design_config = f"designs/{orfs.platform}/{target_design}/config.mk"
        ok(f"Created isolated ORFS design: {design_config}")

        # Keep the true baseline settings separate from the LLM treatment.
        estimated_cells = analysis.resources.num_cells if analysis.resources else 0
        baseline_config = {
            "PLACE_DENSITY": "0.70",
            "CORE_UTILIZATION": "5" if 0 < estimated_cells <= 100 else "40",
        }
        initial_config = dict(baseline_config)
        for cc in plan.constraint_changes:
            if cc.category == "pnr":
                if source_sdc_text is not None and cc.parameter.upper() in {
                    "CLOCK_PERIOD", "CLOCK_PERIOD_NS"
                }:
                    warn("Ignoring AI clock-period override; supplied SDC clocks are authoritative.")
                    continue
                initial_config[cc.parameter] = cc.proposed_value

        # Clean stale ORFS build artifacts so fresh preprocessed RTL is used
        orfs_results = orfs.orfs_dir / "flow" / "results" / orfs.platform / target_design
        if orfs_results.exists():
            import shutil
            shutil.rmtree(orfs_results)
        orfs_logs = orfs.orfs_dir / "flow" / "logs" / orfs.platform / target_design
        if orfs_logs.exists():
            import shutil
            shutil.rmtree(orfs_logs)
        orfs_objects = orfs.orfs_dir / "flow" / "objects" / orfs.platform / target_design
        if orfs_objects.exists():
            import shutil
            shutil.rmtree(orfs_objects)

        info(f"Target design: {target_design}")
        info(f"Config: {design_config}")
        info(f"Initial PnR params: {initial_config}")
        info(f"Max iterations: {max_iterations}")
        print()

        # Output directory for iteration snapshots
        run_dir = Path(f"gli_flow_runs/{top_module}")
        run_dir.mkdir(parents=True, exist_ok=True)
        gds_staging = tempfile.TemporaryDirectory(prefix=".gds-staging-", dir=run_dir)

        def stage_best_gds(iteration: int) -> None:
            """Keep only the current best successful iteration's final GDS."""
            nonlocal staged_best_gds
            source_gds = (
                orfs.orfs_dir / "flow" / "results" / orfs.platform
                / target_design / "base" / "6_final.gds"
            )
            staged = archive_gds(
                source_gds,
                Path(gds_staging.name),
                f"best_iter_{iteration}_6_final",
            )
            if not staged:
                return
            previous = staged_best_gds
            staged_best_gds = Path(str(staged["path"]))
            if previous is not None:
                try:
                    previous.unlink(missing_ok=True)
                except OSError:
                    pass

        # ── Helper: save iteration snapshot ──────────────────────────
        def save_iteration_snapshot(
            iteration: int,
            changes: dict,
            wns=None,
            tns=None,
            timing_report_path: str = "",
        ):
            """Save preprocessed RTL, config.mk, constraint.sdc, and a
            summary into gli_flow_runs/<top>/iter_<N>/ so the user can
            manually run each version in OpenROAD."""
            import shutil as _shutil
            iter_dir = run_dir / f"iter_{iteration}"
            iter_dir.mkdir(parents=True, exist_ok=True)
            rtl_dir = iter_dir / "src"
            rtl_dir.mkdir(exist_ok=True)

            # Copy preprocessed RTL from ORFS src
            orfs_src = src_dir
            if orfs_src.exists():
                for sv in orfs_src.glob("*.sv"):
                    _shutil.copy2(sv, rtl_dir / sv.name)
                for v in orfs_src.glob("*.v"):
                    _shutil.copy2(v, rtl_dir / v.name)

            # Copy config.mk
            cfg_src = config_mk_path
            if cfg_src.exists():
                _shutil.copy2(cfg_src, iter_dir / "config.mk")

            # Copy constraint.sdc
            sdc_src = sdc_file_path
            if sdc_src.exists():
                _shutil.copy2(sdc_src, iter_dir / "constraint.sdc")

            # Copy routed .odb if available
            result_base = orfs.orfs_dir / "flow" / "results" / orfs.platform / target_design / "base"
            if result_base.exists():
                for stage in ["5_route.odb", "5_2_route.odb", "4_cts.odb", "3_place.odb"]:
                    odb = result_base / stage
                    if odb.exists() and odb.stat().st_size > 100:
                        _shutil.copy2(odb, iter_dir / stage)
                        break

            timing_report_evidence = None
            if timing_report_path:
                report_source = Path(timing_report_path)
                if report_source.is_file():
                    report_snapshot = iter_dir / "physical_timing.rpt"
                    _shutil.copy2(report_source, report_snapshot)
                    report_bytes = report_snapshot.read_bytes()
                    timing_report_evidence = {
                        "source_path": str(report_source.resolve()),
                        "snapshot_path": str(report_snapshot.resolve()),
                        "size_bytes": len(report_bytes),
                        "sha256": hashlib.sha256(report_bytes).hexdigest(),
                    }

            # Write iteration summary
            summary = {
                "iteration": iteration,
                "changes": changes,
                "clock_period_ns": clock_period_ns,
                "wns_ns": wns,
                "tns_ns": tns,
                "timing_report": timing_report_evidence,
            }
            # Include full AI plan details for iter_1
            if iteration == 1 and plan.rtl_changes:
                summary["ai_rtl_changes"] = [
                    {"type": ch.change_type, "module": ch.module,
                     "description": ch.description, "priority": ch.priority}
                    for ch in plan.rtl_changes
                ]
            if iteration == 1 and plan.constraint_changes:
                summary["ai_constraint_changes"] = [
                    {"param": cc.parameter, "value": cc.proposed_value,
                     "category": cc.category, "rationale": cc.rationale[:200]}
                    for cc in plan.constraint_changes
                ]
            (iter_dir / "summary.json").write_text(json.dumps(summary, indent=2))

            # Write a run script for manual ORFS execution
            run_script = (
                "#!/bin/bash\n"
                "# GLI-FLOW v2 — Manual run for iteration {iter}\n"
                "set -e\n"
                "\n"
                "# Tool paths\n"
                "export YOSYS_EXE={yosys}\n"
                "export OPENROAD_EXE={openroad}\n"
                "export QT_QPA_PLATFORM=offscreen\n"
                "\n"
                "# Copy modified files to ORFS\n"
                "SCRIPT_DIR=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
                "mkdir -p {orfs}/flow/designs/src/{top} {orfs}/flow/designs/{plat}/{top}\n"
                "for source in \"$SCRIPT_DIR\"/src/*.sv \"$SCRIPT_DIR\"/src/*.v; do\n"
                "  [ -f \"$source\" ] || continue\n"
                "  cp \"$source\" {orfs}/flow/designs/src/{top}/\n"
                "done\n"
                "cp \"$SCRIPT_DIR\"/config.mk {orfs}/flow/designs/{plat}/{top}/\n"
                "cp \"$SCRIPT_DIR\"/constraint.sdc {orfs}/flow/designs/{plat}/{top}/\n"
                "\n"
                "cd {orfs}/flow\n"
                "make DESIGN_CONFIG=designs/{plat}/{top}/config.mk clean_all\n"
                "make DESIGN_CONFIG=designs/{plat}/{top}/config.mk\n"
                "\n"
                "REPORT=reports/{plat}/{top}/base/6_finish.rpt\n"
                "if [ -f \"$REPORT\" ]; then cat \"$REPORT\"; else echo \"Final timing report not found: $REPORT\"; fi\n"
                "echo 'Final GDS: {orfs}/flow/results/{plat}/{top}/base/6_final.gds'\n"
                "echo 'Routed ODB: {orfs}/flow/results/{plat}/{top}/base/5_route.odb'\n"
            ).format(
                iter=iteration, top=target_design, plat=orfs.platform,
                orfs=orfs.orfs_dir,
                yosys=orfs.yosys_exe,
                openroad=orfs.openroad_exe,
            )
            script_path = iter_dir / "run_orfs.sh"
            script_path.write_text(run_script)
            script_path.chmod(0o755)

            ok(f"Saved iteration {iteration} → {iter_dir}")
            return timing_report_evidence

        # ── Apply AI changes & save (before any PnR) ───────────────
        # Read current preprocessed RTL from ORFS src (this is the ORIGINAL preprocessed version)
        import shutil as _sh2
        original_rtl = {}
        for sv in src_dir.glob("*.sv"):
            original_rtl[sv.name] = sv.read_text()
        for v in src_dir.glob("*.v"):
            original_rtl[v.name] = v.read_text()

        config_mk_path = orfs.orfs_dir / "flow" / "designs" / orfs.platform / target_design / "config.mk"
        sdc_file_path = orfs.orfs_dir / "flow" / "designs" / orfs.platform / target_design / "constraint.sdc"
        original_config_mk = config_mk_path.read_text() if config_mk_path.exists() else ""
        original_config_mk = merge_multicorner_config(
            original_config_mk,
            normalized_corner_libraries,
        )
        if source_sdc_text is not None:
            sdc_file_path.parent.mkdir(parents=True, exist_ok=True)
            sdc_file_path.write_bytes(source_sdc_text.encode("utf-8"))
            info(f"Using supplied timing constraints from {source_sdc_path}")
        original_config_mk = merge_input_sdc_config(
            original_config_mk,
            sdc_file_path if source_sdc_text is not None else None,
        )
        config_mk_path.write_text(original_config_mk, encoding="utf-8")
        original_sdc = sdc_file_path.read_text() if sdc_file_path.exists() else ""

        # Determine save directory name based on mode
        iter_label = "iter_1_baseline" if no_ai else "iter_1_ai"

        def _save_to_dir(target_dir: Path, rtl_map: dict, config_text: str, sdc_text: str, summary: dict):
            """Save RTL, config.mk, constraint.sdc, run_orfs.sh, and summary to a directory."""
            if target_dir.exists():
                _sh2.rmtree(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            rtl_dir = target_dir / "src"
            rtl_dir.mkdir(exist_ok=True)

            # Write RTL files
            for fname, text in rtl_map.items():
                (rtl_dir / fname).write_text(text + "\n")

            # Write config.mk and constraint.sdc
            (target_dir / "config.mk").write_text(config_text)
            (target_dir / "constraint.sdc").write_text(sdc_text)

            # Write summary
            (target_dir / "summary.json").write_text(json.dumps(summary, indent=2))

            # Write run_orfs.sh
            run_script = (
                "#!/bin/bash\n"
                "# GLI-FLOW v2 — Manual run ({label})\n"
                "set -e\n"
                "\n"
                "# Tool paths\n"
                "export YOSYS_EXE={yosys}\n"
                "export OPENROAD_EXE={openroad}\n"
                "export QT_QPA_PLATFORM=offscreen\n"
                "\n"
                "# Copy files to ORFS\n"
                "SCRIPT_DIR=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
                "mkdir -p {orfs}/flow/designs/src/{top} {orfs}/flow/designs/{plat}/{top}\n"
                "for source in \"$SCRIPT_DIR\"/src/*.sv \"$SCRIPT_DIR\"/src/*.v; do\n"
                "  [ -f \"$source\" ] || continue\n"
                "  cp \"$source\" {orfs}/flow/designs/src/{top}/\n"
                "done\n"
                "cp \"$SCRIPT_DIR\"/config.mk {orfs}/flow/designs/{plat}/{top}/\n"
                "cp \"$SCRIPT_DIR\"/constraint.sdc {orfs}/flow/designs/{plat}/{top}/\n"
                "\n"
                "cd {orfs}/flow\n"
                "make DESIGN_CONFIG=designs/{plat}/{top}/config.mk clean_all\n"
                "make DESIGN_CONFIG=designs/{plat}/{top}/config.mk\n"
                "\n"
                "REPORT=reports/{plat}/{top}/base/6_finish.rpt\n"
                "if [ -f \"$REPORT\" ]; then cat \"$REPORT\"; else echo \"Final timing report not found: $REPORT\"; fi\n"
                "echo 'Final GDS: {orfs}/flow/results/{plat}/{top}/base/6_final.gds'\n"
                "echo 'Routed ODB: {orfs}/flow/results/{plat}/{top}/base/5_route.odb'\n"
            ).format(
                label=target_dir.name, top=target_design, plat=orfs.platform,
                orfs=orfs.orfs_dir, yosys=orfs.yosys_exe, openroad=orfs.openroad_exe,
            )
            script_path = target_dir / "run_orfs.sh"
            script_path.write_text(run_script)
            script_path.chmod(0o755)

        # ── Helper: Yosys check (shared — accessible from checker too) ──
        def _yosys_check_shared(files_map: dict) -> tuple[bool, str]:
            """Quick Yosys check on a set of files. Returns (ok, error)."""
            import tempfile as _tf
            with _tf.TemporaryDirectory(prefix="gli_check_") as tmpd:
                tmpd = Path(tmpd)
                for fn, txt in files_map.items():
                    (tmpd / fn).write_text(txt)

                # Build Yosys script
                read_cmds = []
                for fn in files_map:
                    ext = Path(fn).suffix
                    if ext == '.sv':
                        read_cmds.append(f"read_verilog -sv {fn}")
                    else:
                        read_cmds.append(f"read_verilog {fn}")
                read_cmds.append("hierarchy -auto-top")
                read_cmds.append("proc")
                script = '\n'.join(read_cmds)

                try:
                    r = subprocess.run(
                        [str(orfs.yosys_exe), "-q", "-p", script],
                        cwd=tmpd,
                        capture_output=True, text=True, timeout=30,
                    )
                    if r.returncode == 0:
                        return True, ""
                    return False, r.stderr[-500:] if r.stderr else "Unknown error"
                except Exception as e:
                    return False, str(e)

        # ── Helper: Checker Agent — validates AI-generated changes ────
        MAX_REFRAME_ATTEMPTS = 2  # How many times the LLM can retry a rejected file

        def _checker_validate_file(fname: str, orig: str, mod: str) -> tuple[bool, str, list[str]]:
            """
            Validate a single file's changes.
            Returns (passed, error_reason, report_lines).
            error_reason is "" on success, or a description the LLM can act on.
            """
            lines = []
            import re as _re

            # 1. Diff summary
            orig_lines_list = orig.splitlines()
            mod_lines_list = mod.splitlines()
            added = len(mod_lines_list) - len(orig_lines_list)
            lines.append(f"  Lines: {len(orig_lines_list)} → {len(mod_lines_list)} ({added:+d})")

            # 2. Port preservation
            def _extract_ports(text):
                m = _re.search(r'module\s+\w+\s*\((.*?)\)\s*;', text, _re.DOTALL)
                if m:
                    ports = [p.strip().split()[-1].rstrip(',') for p in m.group(1).split('\n') if p.strip()]
                    return set(p.split('[')[0] for p in ports if p)
                return set()

            orig_ports = _extract_ports(orig)
            mod_ports = _extract_ports(mod)
            if orig_ports and mod_ports:
                removed_ports = orig_ports - mod_ports
                if removed_ports:
                    reason = f"Module ports were REMOVED: {removed_ports}. You must preserve ALL original ports."
                    lines.append(f"  ✗ PORTS REMOVED: {removed_ports}")
                    return False, reason, lines
                added_ports = mod_ports - orig_ports
                if added_ports:
                    lines.append(f"  ⚠ Ports added: {added_ports}")
                else:
                    lines.append(f"  ✓ Module interface preserved")

            # 3. Yosys syntax check
            yosys_ok, yosys_err = _yosys_check_shared({fname: mod})
            if not yosys_ok:
                reason = f"Yosys elaboration FAILED with: {yosys_err[:400]}"
                lines.append(f"  ✗ YOSYS FAILED: {yosys_err[:200]}")
                return False, reason, lines
            else:
                lines.append(f"  ✓ Yosys syntax + elaboration passed")

            # 4. endmodule sanity
            if 'endmodule' not in mod:
                reason = "Missing 'endmodule' keyword — the module definition is incomplete."
                lines.append(f"  ✗ Missing endmodule")
                return False, reason, lines

            return True, "", lines

        def _reframe_with_llm(fname: str, orig: str, mod: str, error_reason: str, attempt: int) -> str | None:
            """
            Ask the LLM to fix a rejected file, given the checker's error feedback.
            Returns corrected RTL text, or None if LLM unavailable.
            """
            if not inference_caller:
                return None

            prompt = (
                "You are an expert VLSI RTL engineer. The Checker Agent REJECTED your "
                "previous modification because of the following error:\n\n"
                f"ERROR: {error_reason}\n\n"
                f"File: {fname}\n"
                f"Reframe attempt: {attempt}/{MAX_REFRAME_ATTEMPTS}\n\n"
                "ORIGINAL RTL (must preserve this module interface exactly):\n"
                f"```\n{orig[:10000]}\n```\n\n"
                "YOUR REJECTED MODIFICATION:\n"
                f"```\n{mod[:10000]}\n```\n\n"
                "TASK: Output the COMPLETE corrected file that:\n"
                "1. Fixes the error described above\n"
                "2. Preserves ALL original module ports exactly\n"
                "3. Is valid SystemVerilog that Yosys can elaborate\n"
                "4. Still achieves the timing optimization intent of the original change\n\n"
                "Output ONLY the complete corrected RTL file contents, nothing else.\n"
                "Do NOT wrap in markdown fences. Do NOT include explanations.\n"
            )

            try:
                result = inference_caller(
                    "You are an expert ASIC RTL engineer. Output ONLY corrected RTL, no explanations.",
                    prompt,
                )
                result = strip_markdown_fences(result).strip()
                result = _sanitize_rtl_output_shared(result, 'rewrite')
                return result if result and 'module' in result else None
            except Exception as e:
                warn(f"  Reframe LLM call failed: {e}")
                return None

        def _checker_validate(
            original_rtl: dict,
            modified_rtl: dict,
            iteration: int,
        ) -> tuple[dict, str]:
            """
            Checker agent: validates AI changes before saving.
            Rejected files are sent back to the LLM for reframing (up to MAX_REFRAME_ATTEMPTS).
            Returns (validated_rtl, report_text).
            """
            report_lines = [
                f"═══ CHECKER AGENT — Iteration {iteration} ═══",
                f"Files examined: {len(modified_rtl)}",
                "",
            ]
            validated = dict(original_rtl)
            changes_accepted = 0
            changes_rejected = 0

            for fname in modified_rtl:
                orig = original_rtl.get(fname, "")
                candidate = modified_rtl[fname]

                if candidate == orig:
                    continue  # No change to this file

                report_lines.append(f"── {fname} ──")

                # Validate → reframe loop
                accepted = False
                for attempt in range(1, MAX_REFRAME_ATTEMPTS + 2):  # attempt 1 = original, 2..N+1 = reframes
                    if attempt == 1:
                        report_lines.append(f"  [attempt {attempt}] Checking original AI change...")
                    else:
                        report_lines.append(f"  [attempt {attempt}] Checking reframed version...")

                    passed, error_reason, check_lines = _checker_validate_file(fname, orig, candidate)
                    report_lines.extend(check_lines)

                    if passed:
                        validated[fname] = candidate
                        changes_accepted += 1
                        report_lines.append(f"  ✓ ACCEPTED (attempt {attempt})")
                        report_lines.append("")
                        accepted = True
                        break

                    # Failed — can we retry?
                    if attempt <= MAX_REFRAME_ATTEMPTS:
                        report_lines.append(f"  ↻ Sending back to LLM for reframe (attempt {attempt+1})...")
                        info(f"  Checker: {fname} rejected — reframing (attempt {attempt+1}/{MAX_REFRAME_ATTEMPTS+1})...")
                        reframed = _reframe_with_llm(fname, orig, candidate, error_reason, attempt)
                        if reframed:
                            candidate = reframed
                        else:
                            report_lines.append(f"  ✗ LLM reframe returned nothing — giving up")
                            break
                    else:
                        report_lines.append(f"  ✗ All {MAX_REFRAME_ATTEMPTS} reframe attempts exhausted")

                if not accepted:
                    changes_rejected += 1
                    report_lines.append(f"  → REVERTED to original {fname}")
                    report_lines.append("")

            # ── Final combined Yosys check (catches cross-module issues) ──
            if changes_accepted > 0:
                report_lines.append("")
                report_lines.append("── Combined Yosys elaboration (all files together) ──")
                combo_ok, combo_err = _yosys_check_shared(validated)
                if combo_ok:
                    report_lines.append("  ✓ Combined elaboration passed")
                else:
                    report_lines.append(f"  ✗ COMBINED YOSYS FAILED: {combo_err[:300]}")
                    report_lines.append("  → Reverting ALL changes (cross-module incompatibility)")
                    validated = dict(original_rtl)
                    changes_rejected += changes_accepted
                    changes_accepted = 0

            # Summary
            report_lines.append("")
            report_lines.append(f"═══ VERDICT: {changes_accepted} accepted, {changes_rejected} rejected ═══")

            if changes_accepted == 0 and changes_rejected > 0:
                report_lines.append("All changes rejected after reframe attempts — keeping original RTL")
            elif changes_rejected > 0:
                report_lines.append(f"Partial accept — {changes_rejected} file(s) reverted after failed reframes")

            report = '\n'.join(report_lines)
            return validated, report

        initial_ai_plan_applied = False
        if no_ai:
            info("--no-ai: Skipping AI changes (baseline run)")
            # Save baseline: original preprocessed RTL, original config/SDC
            baseline_dir = run_dir / "iter_1_baseline"
            _save_to_dir(
                baseline_dir, original_rtl, original_config_mk, original_sdc,
                {"mode": "baseline", "clock_period_ns": clock_period_ns},
            )
            ok(f"Saved baseline → {baseline_dir}")
            current_rtl = original_rtl
        elif plan.rtl_changes or plan.constraint_changes:
            info(f"Applying AI proposals: {len(plan.rtl_changes)} RTL + {len(plan.constraint_changes)} constraints")

            # Work on copies — don't modify ORFS src dir directly
            # Write original config/SDC to temp copies for apply_ai_changes to modify
            with tempfile.TemporaryDirectory(prefix="gli_ai_") as tmpd:
                tmpd = Path(tmpd)
                tmp_src = tmpd / "src"
                tmp_src.mkdir()
                tmp_config = tmpd / "config.mk"
                tmp_sdc = tmpd / "constraint.sdc"
                tmp_config.write_text(original_config_mk)
                tmp_sdc.write_text(original_sdc)
                for fn, txt in original_rtl.items():
                    (tmp_src / fn).write_text(txt)

                application_plan = plan
                ignored_sdc_changes = 0
                if source_sdc_text is not None:
                    import copy
                    application_plan = copy.copy(plan)
                    application_plan.constraint_changes = [
                        change for change in plan.constraint_changes
                        if change.category != "sdc"
                    ]
                    ignored_sdc_changes = (
                        len(plan.constraint_changes) - len(application_plan.constraint_changes)
                    )
                    if ignored_sdc_changes:
                        warn(
                            f"Ignoring {ignored_sdc_changes} AI SDC change(s); "
                            "the supplied design constraints are authoritative."
                        )

                # Apply AI changes to temp copies
                modified_rtl = apply_ai_changes_to_files(
                    plan=application_plan,
                    src_dir=tmp_src,
                    config_mk_path=tmp_config,
                    sdc_path=tmp_sdc,
                    rtl_files_map=dict(original_rtl),
                    llm_caller=inference_caller,
                    clock_period_ns=clock_period_ns,
                )
                modified_config = tmp_config.read_text()
                modified_sdc = tmp_sdc.read_text()

            applied_rtl_files = sorted(
                fn for fn, original_text in original_rtl.items()
                if modified_rtl.get(fn) != original_text
            )
            config_changed = modified_config != original_config_mk
            sdc_changed = modified_sdc != original_sdc
            initial_ai_plan_applied = bool(applied_rtl_files or config_changed or sdc_changed)
            if applied_rtl_files:
                ok(f"AI RTL changes applied to: {', '.join(applied_rtl_files)}")
            elif plan.rtl_changes:
                warn("No AI RTL changes were applied; the original RTL is retained.")
            if config_changed:
                ok("AI synthesis/PnR configuration changes applied")
            if sdc_changed:
                ok("AI SDC changes applied")
            if not applied_rtl_files and not config_changed and not sdc_changed:
                info("No AI proposals changed the run inputs; original RTL and constraints are retained.")

            # Save AI-modified version
            ai_dir = run_dir / "iter_1_ai"
            all_ai_changes = {
                "mode": "ai",
                "clock_period_ns": clock_period_ns,
                "rtl_changes": [ch.change_type for ch in plan.rtl_changes],
                "constraint_changes": {cc.parameter: cc.proposed_value for cc in plan.constraint_changes},
                "applied_rtl_files": applied_rtl_files,
                "config_changed": config_changed,
                "sdc_changed": sdc_changed,
                "ignored_sdc_change_count": ignored_sdc_changes,
            }
            _save_to_dir(ai_dir, modified_rtl, modified_config, modified_sdc, all_ai_changes)
            ok(f"Saved AI proposal snapshot → {ai_dir}")

            # Also copy AI-modified files to ORFS src for PnR runs
            for fn, txt in modified_rtl.items():
                (src_dir / fn).write_text(txt + "\n")
            config_mk_path.write_text(modified_config)
            sdc_file_path.write_text(modified_sdc)

            current_rtl = modified_rtl

        if save_only:
            save_dir = run_dir / iter_label

            # Run checker agent on AI changes before saving
            if not no_ai and 'modified_rtl' in dir() and modified_rtl:
                print(f"\n  {C.BOLD}Checker Agent: validating AI changes...{C.RESET}")
                validated_rtl, checker_report = _checker_validate(original_rtl, modified_rtl, 1)

                for rline in checker_report.split('\n'):
                    if '✗' in rline:
                        warn(f"  {rline.strip()}")
                    elif '✓' in rline and 'ACCEPTED' in rline:
                        ok(f"  {rline.strip()}")
                    elif 'VERDICT' in rline:
                        print(f"  {C.BOLD}{rline.strip()}{C.RESET}")

                # Save checker report
                (save_dir / "checker_report.txt").write_text(checker_report)

                # Generate change report for the user
                change_report = ["═══ CHANGE REPORT ═══", ""]
                for fname in validated_rtl:
                    orig = original_rtl.get(fname, "")
                    mod = validated_rtl[fname]
                    if mod != orig:
                        change_report.append(f"── {fname} ──")
                        # Show diff-like summary
                        orig_lines = orig.splitlines()
                        mod_lines = mod.splitlines()
                        import difflib
                        diff = list(difflib.unified_diff(
                            orig_lines, mod_lines,
                            fromfile=f"original/{fname}", tofile=f"modified/{fname}",
                            lineterm="", n=2
                        ))
                        if diff:
                            change_report.extend(diff[:80])
                            if len(diff) > 80:
                                change_report.append(f"  ... ({len(diff)-80} more diff lines)")
                        change_report.append("")
                change_report.append("═══ END ═══")
                (save_dir / "change_report.txt").write_text('\n'.join(change_report))

                # Re-save with validated RTL (bad patches reverted)
                actually_changed = [f for f in validated_rtl if validated_rtl[f] != original_rtl.get(f, '')]
                if actually_changed:
                    _save_to_dir(save_dir, validated_rtl,
                                 modified_config if 'modified_config' in dir() else original_config_mk,
                                 modified_sdc if 'modified_sdc' in dir() else original_sdc,
                                 {"mode": "ai_validated", "accepted_files": actually_changed})
                    ok(f"  Re-saved validated RTL → {save_dir}")

            print(f"\n  {C.GREEN}{C.BOLD}✓ --save-only: Files saved to {save_dir}/{C.RESET}")
            print(f"  To run manually:")
            print(f"    cd {save_dir} && ./run_orfs.sh")
            if not no_ai:
                print(f"\n  Review changes:")
                print(f"    cat {save_dir}/change_report.txt")
                print(f"    cat {save_dir}/checker_report.txt")
                print(f"\n  For baseline comparison:")
                print(f"    python3 gli_flow.py {' '.join(str(f.parent) for f in rtl_files[:1])} --save-only --no-ai --clock {clock_period_ns}")
                print(f"    cd {run_dir}/iter_1_baseline && ./run_orfs.sh")
            return

        # ── Initialize ML pipeline ─────────────────────────────────────
        ml_rag = None
        ml_classifier = None
        ml_rl = None
        if ML_AVAILABLE:
            try:
                cache_dir = Path(f"gli_flow_runs/.knowledge_cache")
                cache_dir.mkdir(parents=True, exist_ok=True)
                ml_rag = VLSIKnowledgeBase(cache_dir)
                ml_rag.ensure_loaded()
                ml_classifier = PathClassifier(cache_dir)
                ml_rl = RLTracker(cache_dir)
                info("ML pipeline loaded: RAG + Classifier + RL Tracker")
            except Exception as e:
                warn(f"ML pipeline init failed (continuing without): {e}")
                ml_rag = ml_classifier = ml_rl = None

        # ── Helper: extract critical path from OpenROAD ──────────────
        latest_physical_timing_report = ""

        def _extract_critical_path(num_paths: int = 3) -> str:
            """Return timing evidence captured by the latest native ORFS run."""
            return extract_critical_paths(latest_physical_timing_report, num_paths)

        # ── Helper: AI-targeted RTL fix based on critical path ──────
        def _ai_fix_critical_path(
            timing_report: str,
            rtl_map: dict,
            iteration: int,
        ) -> dict:
            """Have AI analyze the critical path and propose targeted RTL fixes."""
            if not inference_caller or not timing_report.strip():
                return rtl_map
            action: dict[str, object] = {
                "iteration": iteration,
                "source": "llm",
                "provider": f"{endpoint.provider}/{endpoint.model}" if endpoint else "",
                "result": "request_started",
                "patch_count": 0,
                "accepted": False,
            }
            path_slack = re.search(
                r"slack\s*\((?:MET|VIOLATED)\)\s*:?\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))",
                timing_report,
                re.IGNORECASE,
            )
            if not path_slack:
                path_slack = re.search(
                    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s+slack\s*\((?:MET|VIOLATED)\)",
                    timing_report,
                    re.IGNORECASE,
                )
            if path_slack:
                try:
                    action["critical_path_slack_ns"] = float(path_slack.group(1))
                except ValueError:
                    pass
            ai_timing_actions.append(action)

            # Identify which module the critical path goes through
            critical_modules = set()
            for line in timing_report.split('\n'):
                for mod_name in rtl_map:
                    base = mod_name.replace('.sv', '').replace('.v', '')
                    if base in line:
                        critical_modules.add(mod_name)

            if not critical_modules:
                # Fall back to all RTL files
                critical_modules = set(rtl_map.keys())

            # ── Build ML context ──────────────────────────────────────
            ml_context = ""
            if ml_rag:
                try:
                    ml_context += ml_rag.format_for_llm(timing_report) + "\n\n"
                except Exception:
                    pass
            if ml_classifier:
                try:
                    pf = extract_path_features(timing_report, clock_period_ns)
                    ml_context += ml_classifier.format_for_llm(pf) + "\n\n"
                except Exception:
                    pass
            if ml_rl:
                try:
                    rl_ctx = ml_rl.format_for_llm(top_module)
                    if rl_ctx:
                        ml_context += rl_ctx + "\n\n"
                except Exception:
                    pass
            if physical_feedback_tracker and physical_feedback_tracker.history:
                latest_feedback = physical_feedback_tracker.history[-1]
                ccr_data = latest_feedback.get("ccr", {})
                diagnosis = ccr_data.get("diagnosis", "") if isinstance(ccr_data, dict) else ""
                if diagnosis:
                    ml_context += (
                        "=== SEG / CCR PHYSICAL-RUN DIAGNOSIS ===\n"
                        "This diagnosis compares consecutive real OpenROAD timing runs. "
                        "Use its ranked physical evidence to focus the proposed RTL change.\n"
                        f"{diagnosis}\n\n"
                    )

            prompt = (
                "You are an expert VLSI timing closure engineer. I have a design that "
                "FAILS timing after place-and-route. Below is the ACTUAL post-PnR "
                "critical path report from OpenROAD.\n\n"
                "YOUR TASK: Modify the RTL to shorten this specific critical path. "
                "Focus ONLY on the logic that appears in this timing path.\n\n"
                "CRITICAL PATH REPORT:\n"
                f"```\n{timing_report}\n```\n\n"
                f"Clock period target: {clock_period_ns}ns\n"
                f"Iteration: {iteration}\n\n"
            )

            # Inject ML context if available
            if ml_context:
                prompt += (
                    "═══ ML PIPELINE INSIGHTS ═══\n"
                    f"{ml_context}"
                    "Use these insights to pick the BEST strategy. Prefer strategies with "
                    "high success rates from RL history. Avoid strategies that regressed.\n\n"
                )

            prompt += (
                "STRATEGIES (pick the most effective for this path):\n"
                "1. Pipeline insertion: Add a register stage to break the path into 2 cycles\n"
                "2. Logic restructuring: Rewrite combinational logic to reduce depth\n"
                "3. Carry-chain optimization: For adder-heavy paths, use carry-select or carry-lookahead\n"
                "4. Mux flattening: Replace priority-encoded chains with parallel decode\n"
                "5. Pre-computation: Move invariant calculations to earlier cycles\n\n"
                "RULES:\n"
                "- Output ONLY <<<FIND\\n...\\n>>>\\n<<<REPLACE\\n...\\n>>> patch blocks\n"
                "- FIND blocks must match EXACTLY (same whitespace, same text)\n"
                "- Include 3-5 lines of context in FIND blocks for uniqueness\n"
                "- Keep Yosys-compatible: no unpacked arrays in ports, no 'break', no type casts\n"
                "- In always_comb: ALL LHS signals must be assigned in EVERY branch\n"
                "- Preserve module interfaces exactly (same ports)\n"
                "- Do NOT add technology-specific cells (BUFG, sky130_*)\n"
                "- If adding pipeline registers, add the always_ff block AND update the "
                "combinational logic to use the registered version\n\n"
            )

            # Add RTL source for critical modules
            for fname in sorted(critical_modules):
                if fname in rtl_map:
                    code = rtl_map[fname]
                    if len(code) > 12000:
                        code = code[:12000] + f"\n// ... truncated ({len(code)} chars total)"
                    prompt += f"RTL SOURCE ({fname}):\n```\n{code}\n```\n\n"

            try:
                info(f"  AI analyzing critical path for targeted fix (iter {iteration})...")
                result = inference_caller(
                    "You are an expert ASIC RTL engineer specializing in timing closure. "
                    "Output ONLY patch blocks, no explanations.",
                    prompt,
                )
                result = strip_markdown_fences(result).strip()
                result = _sanitize_rtl_output_shared(result, 'patch')

                # Apply patches
                import re as _re
                patches = _re.findall(
                    r'<<<FIND\n(.*?)\n>>>\s*\n<<<REPLACE\n(.*?)\n>>>',
                    result, _re.DOTALL,
                )
                action["patch_count"] = len(patches)
                if not patches:
                    action["result"] = "no_patch_returned"
                    warn(f"  No valid patches in AI response")
                    return rtl_map

                modified = dict(rtl_map)
                for find_text, replace_text in patches:
                    find_text = find_text.strip('\n')
                    replace_text = replace_text.strip('\n')
                    applied = False
                    for fname in modified:
                        if find_text in modified[fname]:
                            modified[fname] = modified[fname].replace(find_text, replace_text, 1)
                            applied = True
                            info(f"  Patch applied to {fname}")
                            break
                    if not applied:
                        # Try relaxed whitespace match
                        find_norm = ' '.join(find_text.split())
                        for fname in modified:
                            lines = modified[fname].split('\n')
                            for li in range(len(lines)):
                                window = '\n'.join(lines[li:li+find_text.count('\n')+1])
                                if ' '.join(window.split()) == find_norm:
                                    modified[fname] = modified[fname].replace(window, replace_text, 1)
                                    applied = True
                                    info(f"  Patch applied to {fname} (relaxed match)")
                                    break
                            if applied:
                                break

                # Validate with Yosys
                yosys_ok, yosys_err = _yosys_check_shared(modified)
                action["rtl_check"] = "passed" if yosys_ok else "failed"
                if yosys_ok:
                    applied_count = sum(1 for f in modified if modified[f] != rtl_map.get(f, ''))
                    action["accepted"] = bool(applied_count)
                    action["result"] = "patch_ready_for_checker" if applied_count else "patch_not_applied"
                    ok(f"  {applied_count} file(s) modified, Yosys ✓")
                    return modified
                else:
                    action["result"] = "rtl_check_failed"
                    warn(f"  Yosys validation failed: {yosys_err}")
                    warn(f"  Keeping original RTL")
                    return rtl_map

            except Exception as e:
                action["result"] = "request_or_patch_failed"
                warn(f"  AI critical path fix failed: {e}")
                return rtl_map

        # ── CLOSED-LOOP ITERATION: PnR → AI → PnR → AI → ... ──────
        requested_clock_period_ns = float(clock_period_ns)
        physical_feedback_tracker = PhysicalFeedbackTracker(
            design_name=top_module,
            llm_call_fn=inference_caller if not no_ai else None,
        )
        real_trajectory = []
        best_real_wns = -999.0
        best_real_config = dict(baseline_config)
        best_real_iter = 0
        best_real_clock_period_ns = requested_clock_period_ns
        real_closed = False
        current_config = dict(baseline_config)
        pnr_tuning_count = 0

        # Save the LLM treatment in memory, then restore the untouched source,
        # config, and SDC for iteration 0. The treatment is restored only after
        # the baseline PnR and its snapshot have completed.
        treatment_rtl = dict(current_rtl) if "current_rtl" in dir() else dict(original_rtl)
        treatment_config_mk = config_mk_path.read_text(encoding="utf-8")
        treatment_sdc = sdc_file_path.read_text(encoding="utf-8")
        for filename, text in original_rtl.items():
            (src_dir / filename).write_text(text + "\n", encoding="utf-8")
        config_mk_path.write_text(original_config_mk, encoding="utf-8")
        sdc_file_path.write_text(original_sdc, encoding="utf-8")
        baseline_source_hashes = {
            filename: hashlib.sha256((text + "\n").encode("utf-8")).hexdigest()
            for filename, text in original_rtl.items()
        }
        baseline_config_hash = hashlib.sha256(config_mk_path.read_bytes()).hexdigest()
        baseline_sdc_hash = hashlib.sha256(sdc_file_path.read_bytes()).hexdigest()

        # Iteration 0: pristine PnR baseline before applying any LLM proposal
        print(f"\n  {C.BOLD}Iteration 0: Baseline PnR{C.RESET}")
        info("OpenROAD: Synth → Floorplan → Place → CTS → Route → Timing")

        baseline_result = orfs.run_design(
            design_config=design_config,
            changes=baseline_config,
            iteration=0,
            clean=True,
        )
        latest_physical_timing_report = baseline_result.timing_report_text or ""
        baseline_source_matches = all(
            (src_dir / filename).is_file()
            and hashlib.sha256((src_dir / filename).read_bytes()).hexdigest() == digest
            for filename, digest in baseline_source_hashes.items()
        )
        physical_baseline_evidence = {
            "rtl_matches_unmodified_preprocessed_inputs": baseline_source_matches,
            "preprocessed_rtl_sha256": baseline_source_hashes,
            "config_sha256": baseline_config_hash,
            "sdc_sha256": baseline_sdc_hash,
            "llm_plan_applied": False,
            "baseline_config": dict(baseline_config),
        }

        if baseline_result.success:
            real_trajectory.append({
                "iteration": 0,
                "clock_period_ns": requested_clock_period_ns,
                "clock_period_ns_is_analysis_hint": source_sdc_text is not None,
                "wns_ns": baseline_result.wns_ns,
                "tns_ns": baseline_result.tns_ns,
                "num_violations": baseline_result.num_violations,
                "setup_violation_count": baseline_result.setup_violation_count,
                "hold_violation_count": baseline_result.hold_violation_count,
                "timing_evidence_complete": baseline_result.timing_evidence_complete,
                "reported_corners": baseline_result.reported_corners,
                "timing_met": baseline_result.timing_met,
                "changes": {"mode": "baseline"},
                "runtime_s": baseline_result.runtime_seconds,
            })
            baseline_feedback = physical_feedback_tracker.record(
                baseline_result,
                iteration=0,
                clock_period_ns=requested_clock_period_ns,
                config=current_config,
            )
            real_trajectory[-1]["seg_ccr"] = baseline_feedback.summary
            if baseline_feedback.seg:
                ok(
                    f"SEG captured {baseline_feedback.summary['reported_setup_path_count']} "
                    "reported setup paths from real OpenROAD timing"
                )
            best_real_wns = baseline_result.wns_ns
            prev_wns = baseline_result.wns_ns
            prev_timing_met = baseline_result.timing_met
            ok(f"Baseline: WNS={baseline_result.wns_ns:+.3f}ns TNS={baseline_result.tns_ns:+.3f}ns ({baseline_result.runtime_seconds:.0f}s)")
            baseline_timing_evidence = save_iteration_snapshot(
                0,
                {"mode": "baseline"},
                wns=baseline_result.wns_ns,
                tns=baseline_result.tns_ns,
                timing_report_path=baseline_result.timing_report_path,
            )
            if baseline_timing_evidence:
                real_trajectory[-1]["timing_report"] = baseline_timing_evidence

            if baseline_result.timing_met:
                real_closed = True
                if source_sdc_text is None:
                    print(f"\n  {C.GREEN}{C.BOLD}✓ TIMING MET at baseline — tightening clock by 0.25ns{C.RESET}")
                    clock_period_ns -= 0.25
                    info(f"New clock target: {clock_period_ns}ns")
                    if sdc_file_path.exists():
                        sdc_text = sdc_file_path.read_text()
                        sdc_text = re.sub(r'set clk_period\s+[\d.]+', f'set clk_period {clock_period_ns}', sdc_text)
                        sdc_file_path.write_text(sdc_text)
                else:
                    print(f"\n  {C.GREEN}{C.BOLD}✓ TIMING MET at baseline under supplied SDC constraints{C.RESET}")
        else:
            prev_timing_met = False
            fail(f"Baseline failed: {baseline_result.error}")
            physical_feedback_tracker.record(
                baseline_result,
                iteration=0,
                clock_period_ns=requested_clock_period_ns,
                config=current_config,
            )
            if baseline_result.log:
                print(f"\n{C.DIM}--- Log (last 1000 chars) ---{C.RESET}")
                print(baseline_result.log[-1000:])

        # Restore the saved LLM plan for optimization iteration 1 onward.
        for filename, text in treatment_rtl.items():
            (src_dir / filename).write_text(text + "\n", encoding="utf-8")
        config_mk_path.write_text(treatment_config_mk, encoding="utf-8")
        sdc_file_path.write_text(treatment_sdc, encoding="utf-8")
        current_rtl = treatment_rtl
        current_config = dict(initial_config)

        if baseline_result.success:
            stage_best_gds(0)

        # Closed-loop iterations: alternate between AI RTL fixes and PnR knob tuning
        stagnant = 0
        times_closed = 0

        # Read current RTL state
        loop_rtl = dict(current_rtl) if 'current_rtl' in dir() else dict(original_rtl)
        loop_config_text = config_mk_path.read_text() if config_mk_path.exists() else original_config_mk
        loop_sdc_text = sdc_file_path.read_text() if sdc_file_path.exists() else original_sdc

        if baseline_result.success:
            for iteration in range(1, max_iterations + 1):
                section_char = _physical_iteration_strategy(
                    iteration,
                    prev_timing_met,
                    bool(inference_caller),
                    initial_ai_plan_applied,
                )
                pnr_changes_for_iteration: dict[str, str] = {}

                if section_char == "AI" and iteration > 1:
                    # ── ODD iterations: AI-targeted RTL fix ──────────
                    print(f"\n  {C.BOLD}Iteration {iteration}: AI Critical Path Fix{C.RESET}")

                    # Extract actual critical path from post-PnR
                    timing_report = _extract_critical_path(num_paths=3)
                    if timing_report:
                        info(f"  Critical path extracted ({len(timing_report)} chars)")
                        # Show snippet
                        for line in timing_report.split('\n'):
                            if 'slack' in line.lower() and ('MET' in line or 'VIOLATED' in line):
                                info(f"  {line.strip()}")

                    # Have AI target the specific critical path (GENERATOR AGENT)
                    new_rtl = _ai_fix_critical_path(timing_report, loop_rtl, iteration)

                    # Check if anything actually changed
                    changed_files = [f for f in new_rtl if new_rtl[f] != loop_rtl.get(f, '')]
                    if not changed_files:
                        warn(f"  AI made no changes — trying PnR knob tuning instead")
                        section_char = "PnR"
                    else:
                        # ── CHECKER AGENT: Validate before accepting ──
                        print(f"  {C.BOLD}Checker Agent: validating {len(changed_files)} file(s)...{C.RESET}")
                        validated_rtl, checker_report = _checker_validate(loop_rtl, new_rtl, iteration)

                        # Print checker verdict
                        for rline in checker_report.split('\n'):
                            if '✗' in rline:
                                warn(f"  {rline.strip()}")
                            elif '✓' in rline and 'ACCEPTED' in rline:
                                ok(f"  {rline.strip()}")
                            elif 'VERDICT' in rline:
                                print(f"  {C.BOLD}{rline.strip()}{C.RESET}")

                        # Save checker report
                        report_path = run_dir / f"iter_{iteration}_checker_report.txt"
                        report_path.write_text(checker_report)

                        # Use validated RTL (bad patches auto-reverted)
                        actually_changed = [f for f in validated_rtl if validated_rtl[f] != loop_rtl.get(f, '')]
                        if ai_timing_actions and ai_timing_actions[-1].get("iteration") == iteration:
                            ai_timing_actions[-1]["checker_result"] = "accepted" if actually_changed else "rejected"
                            ai_timing_actions[-1]["accepted"] = bool(actually_changed)
                            ai_timing_actions[-1]["result"] = "rtl_change_accepted" if actually_changed else "checker_rejected_patch"
                        if actually_changed:
                            loop_rtl = validated_rtl
                            # Write validated RTL to ORFS src
                            for fn, txt in loop_rtl.items():
                                (src_dir / fn).write_text(txt + "\n")
                            info(f"  Accepted: {', '.join(actually_changed)}")
                        else:
                            warn(f"  Checker rejected all changes — keeping original")
                            section_char = "PnR"

                if section_char == "PnR":
                    # ── PnR knob tuning ───────────────────────────────
                    progressive_knobs = [
                        {"PLACE_DENSITY": "0.75", "MAX_FANOUT": "16"},
                        {"PLACE_DENSITY": "0.80", "CTS_BUF_DISTANCE": "70"},
                        {"PLACE_DENSITY": "0.85", "CTS_BUF_DISTANCE": "50", "MAX_FANOUT": "12"},
                        {"SETUP_SLACK_MARGIN": "0.10", "PLACE_DENSITY": "0.88"},
                        {"PLACE_DENSITY": "0.90", "SETUP_SLACK_MARGIN": "0.15"},
                    ]
                    knob_idx = pnr_tuning_count % len(progressive_knobs)
                    pnr_tuning_count += 1
                    knob_changes = dict(progressive_knobs[knob_idx])
                    ccr_changes = dict(physical_feedback_tracker.pending_changes)
                    if ccr_changes:
                        knob_changes.update(ccr_changes)
                        physical_feedback_tracker.pending_changes = {}
                    pnr_changes_for_iteration = dict(knob_changes)
                    current_config.update(knob_changes)
                    print(f"\n  {C.BOLD}Iteration {iteration}: PnR Knob Tuning {C.YELLOW}{knob_changes}{C.RESET}")

                # Run PnR
                info("OpenROAD: Synth → Floorplan → Place → CTS → Route → Timing")
                iter_result = orfs.run_design(
                    design_config=design_config,
                    changes=current_config,
                    iteration=iteration,
                    clean=True,
                )
                latest_physical_timing_report = iter_result.timing_report_text or ""

                if iter_result.success:
                    real_wns = iter_result.wns_ns
                    real_tns = iter_result.tns_ns
                    improvement = real_wns - prev_wns
                    iteration_clock_period_ns = float(clock_period_ns)

                    real_trajectory.append({
                        "iteration": iteration,
                        "clock_period_ns": iteration_clock_period_ns,
                        "clock_period_ns_is_analysis_hint": source_sdc_text is not None,
                        "wns_ns": real_wns,
                        "tns_ns": real_tns,
                        "num_violations": iter_result.num_violations,
                        "setup_violation_count": iter_result.setup_violation_count,
                        "hold_violation_count": iter_result.hold_violation_count,
                        "timing_evidence_complete": iter_result.timing_evidence_complete,
                        "reported_corners": iter_result.reported_corners,
                        "timing_met": iter_result.timing_met,
                        "changes": {
                            "type": section_char,
                            "pnr_overrides": pnr_changes_for_iteration,
                            "initial_llm_plan_applied": bool(
                                iteration == 1 and initial_ai_plan_applied
                            ),
                        },
                        "config": dict(current_config),
                        "runtime_s": iter_result.runtime_seconds,
                    })
                    physical_feedback = physical_feedback_tracker.record(
                        iter_result,
                        iteration=iteration,
                        clock_period_ns=iteration_clock_period_ns,
                        config=current_config,
                    )
                    real_trajectory[-1]["seg_ccr"] = physical_feedback.summary
                    if physical_feedback.ccr and physical_feedback.ccr.causal_edges:
                        ok(
                            "SEG/CCR identified "
                            f"{len(physical_feedback.ccr.causal_edges)} ranked cause(s) "
                            "from consecutive physical runs"
                        )
                    elif physical_feedback.seg:
                        info("SEG captured real OpenROAD timing; CCR found no causal degradation")

                    if iter_result.timing_met:
                        wns_color = C.GREEN
                        marker = f"{C.GREEN}▶▶▶{C.RESET}"
                    elif improvement > 0:
                        wns_color = C.YELLOW
                        marker = f"{C.YELLOW} ▲ {C.RESET}"
                    elif improvement < 0:
                        wns_color = C.RED
                        marker = f"{C.RED} ▼ {C.RESET}"
                    else:
                        wns_color = C.DIM
                        marker = f"{C.DIM} · {C.RESET}"

                    print(f"  {marker} WNS={wns_color}{real_wns:+.3f}ns{C.RESET} TNS={real_tns:+.3f}ns (Δ={improvement:+.3f}ns) ({iter_result.runtime_seconds:.0f}s)")

                    # Save iteration snapshot
                    timing_evidence = save_iteration_snapshot(
                        iteration,
                        {"type": section_char},
                        wns=real_wns,
                        tns=real_tns,
                        timing_report_path=iter_result.timing_report_path,
                    )
                    if timing_evidence:
                        real_trajectory[-1]["timing_report"] = timing_evidence

                    # Record in RL tracker
                    if ml_rl:
                        try:
                            strategy_used = "ai_rtl_fix" if section_char == "AI" else "pnr_tuning"
                            changed = [f for f in loop_rtl if loop_rtl[f] != original_rtl.get(f, '')]
                            ml_rl.record(
                                design_name=top_module,
                                clock_period_ns=clock_period_ns,
                                iteration=iteration,
                                strategy=strategy_used,
                                change_type=section_char.lower(),
                                changes_description=f"Iter {iteration}: {section_char}",
                                pre_wns=prev_wns if iteration > 1 else (baseline_result.wns_ns if baseline_result.success else 0),
                                pre_tns=real_trajectory[-2]["tns_ns"] if len(real_trajectory) >= 2 else 0,
                                post_wns=real_wns,
                                post_tns=real_tns,
                                files_modified=changed,
                            )
                            # Also feed classifier training data
                            if ml_classifier and timing_report:
                                try:
                                    pf = extract_path_features(timing_report, clock_period_ns)
                                    ml_classifier.add_training_example(pf, strategy_used, improvement)
                                except Exception:
                                    pass
                        except Exception as e:
                            warn(f"  RL tracking failed: {e}")

                    prev_wns = real_wns
                    prev_timing_met = iter_result.timing_met

                    if iter_result.timing_met:
                        times_closed += 1
                        if (not real_closed) or iteration_clock_period_ns < best_real_clock_period_ns:
                            best_real_wns = real_wns
                            best_real_config = dict(current_config)
                            best_real_iter = iteration
                            best_real_clock_period_ns = iteration_clock_period_ns
                            stagnant = 0
                        else:
                            stagnant += 1
                        real_closed = True
                        if source_sdc_text is None:
                            print(f"\n  {C.GREEN}{C.BOLD}✓ TIMING CLOSED at iteration {iteration} — tightening clock by 0.25ns{C.RESET}")
                            clock_period_ns -= 0.25
                            info(f"New clock target: {clock_period_ns}ns (tightened {times_closed}x)")
                            if sdc_file_path.exists():
                                sdc_text = sdc_file_path.read_text()
                                sdc_text = re.sub(r'set clk_period\s+[\d.]+', f'set clk_period {clock_period_ns}', sdc_text)
                                sdc_file_path.write_text(sdc_text)
                        else:
                            print(f"\n  {C.GREEN}{C.BOLD}✓ TIMING MET at iteration {iteration} under supplied SDC constraints{C.RESET}")
                            info("Keeping the supplied SDC fixed for all physical iterations.")
                        stagnant = 0
                    elif not real_closed and real_wns > best_real_wns:
                        best_real_wns = real_wns
                        best_real_config = dict(current_config)
                        best_real_iter = iteration
                        best_real_clock_period_ns = iteration_clock_period_ns
                        stagnant = 0
                    else:
                        stagnant += 1

                    if best_real_iter == iteration:
                        stage_best_gds(iteration)

                    if stagnant >= 4 and not fixed_iterations:
                        print(f"\n  {C.YELLOW}⚠ No improvement for {stagnant} iterations — stopping{C.RESET}")
                        break
                else:
                    fail(f"Iteration {iteration} failed: {iter_result.error}")
                    physical_feedback_tracker.record(
                        iter_result,
                        iteration=iteration,
                        clock_period_ns=float(clock_period_ns),
                        config=current_config,
                    )
                    continue

        # Trajectory summary
        if real_trajectory:
            print(f"\n  {C.BOLD}OpenROAD Trajectory:{C.RESET}")
            for entry in real_trajectory:
                it = entry["iteration"]
                w = entry["wns_ns"]
                if entry.get("timing_met", False):
                    marker = f"{C.GREEN}▶▶▶{C.RESET}"
                    wns_color = C.GREEN
                else:
                    marker = f"{C.DIM} · {C.RESET}"
                    wns_color = C.DIM
                ch = entry.get("changes", {})
                ch_str = f"  {C.DIM}[{', '.join(f'{k}={v}' for k,v in ch.items())}]{C.RESET}" if ch else ""
                print(f"  {marker} iter {it:>2}: WNS={wns_color}{w:>8.3f}ns{C.RESET}  TNS={entry['tns_ns']:>8.3f}ns{ch_str}")

    # ════════════════════════════════════════════════════════════════
    # STEP 5: GENERATE OUTPUTS
    # ════════════════════════════════════════════════════════════════
    section(5, "Generate Outputs")

    output_dir = Path(f"gli_flow_runs/{top_module}")
    output_dir.mkdir(parents=True, exist_ok=True)
    results_dir = Path("results")
    results_dir.mkdir(parents=True, exist_ok=True)

    # Find next version
    existing = sorted(results_dir.glob(f"{top_module}_v*.json"))
    if existing:
        versions = [int(re.search(r"_v(\d+)", f.stem).group(1)) for f in existing if re.search(r"_v(\d+)", f.stem)]
        version = max(versions) + 1 if versions else 1
    else:
        version = 1
    versioned_name = f"{top_module}_v{version}"

    input_sdc_snapshot = None
    if source_sdc_text is not None:
        input_sdc_snapshot = results_dir / f"{versioned_name}_input.sdc"
        input_sdc_snapshot.write_bytes(source_sdc_bytes)

    # Save analysis results
    analysis_path = output_dir / "analysis.json"
    analysis_path.write_text(json.dumps(analysis.to_dict(), indent=2))
    ok(f"Analysis: {analysis_path}")

    # Save optimization plan
    plan_path = output_dir / "optimization_plan.json"
    plan_path.write_text(json.dumps(plan.to_dict(), indent=2))
    ok(f"Plan: {plan_path}")

    # Save ORFS config override if we have PnR results
    best_config = best_real_config if orfs_ready else {
        cc.parameter: cc.proposed_value
        for cc in plan.constraint_changes if cc.category == "pnr"
    }
    if best_config:
        orfs_config_path = output_dir / "config_override.mk"
        generate_override_mk(best_config, orfs_config_path, best_real_iter if orfs_ready else 0)
        ok(f"ORFS config: {orfs_config_path}")

    # Save SDC
    from src.runners.constraint_writer import ConstraintWriter, ConstraintPatch
    vivado_writer = ConstraintWriter(tool="vivado")
    vivado_patch = ConstraintPatch(changes=best_config, tool="vivado", iteration=0)
    sdc_path = output_dir / "timing_overrides.sdc"
    vivado_writer.write_sdc(vivado_patch, sdc_path)
    ok(f"SDC: {sdc_path}")

    # Save summary
    rtl_real_trajectory = real_trajectory if orfs_ready and "real_trajectory" in dir() else []
    rtl_physical_complete = bool(rtl_real_trajectory)
    rtl_physical_closed = bool(real_closed) if rtl_physical_complete and "real_closed" in dir() else False
    requested_corner_names = set(normalized_corner_libraries or {})
    reported_corner_names = set(
        rtl_real_trajectory[-1].get("reported_corners", [])
        if rtl_physical_complete else []
    )
    unlisted_corner_names = requested_corner_names - reported_corner_names
    multi_corner_report_labels_complete = bool(
        requested_corner_names
        and rtl_physical_complete
        and not unlisted_corner_names
    )
    rtl_execution_mode = (
        "physical_pnr" if rtl_physical_complete
        else "physical_pnr_failed" if orfs_ready
        else "analysis_only"
    )

    gds_output = None
    if rtl_physical_complete and staged_best_gds is not None:
        gds_output = archive_gds(
            staged_best_gds,
            output_dir / "gdsii",
            f"{versioned_name}_6_final",
        )
        if gds_output:
            gds_output["best_iteration"] = best_real_iter
            ok(f"Final GDSII: {gds_output['path']}")
        else:
            warn("Physical PnR completed, but the final GDSII artifact could not be archived.")
    elif rtl_physical_complete:
        warn("Physical PnR completed, but ORFS did not produce a final GDSII artifact.")
    if gds_staging is not None:
        gds_staging.cleanup()

    summary = {
        "version": version,
        "mode": "rtl",
        "execution_mode": rtl_execution_mode,
        "physical_pnr_attempted": bool(orfs_ready),
        "physical_pnr_completed": rtl_physical_complete,
        "physical_baseline": physical_baseline_evidence,
        "timing_closed_physical": rtl_physical_closed,
        "gds_output": gds_output,
        "signoff_status": "not_verified",
        "ai_enabled": bool(not no_ai and inference_caller),
        "llm_provider": endpoint_name if inference_caller else "",
        "llm_provider_requested": os.environ.get("GLI_LLM_PROVIDER", "auto").strip().lower(),
        "requested_gemini_model": os.environ.get("GLI_GEMINI_MODEL", "").strip(),
        "physical_platform": orfs.platform if orfs_ready else None,
        "orfs_design_nickname": target_design if orfs_ready else None,
        "physical_toolchain": {
            "orfs_directory": str(orfs.orfs_dir) if orfs.orfs_dir else None,
            "pdk_root": str(orfs.pdk_root) if orfs.pdk_root else None,
            "openroad_path": orfs_status.get("openroad_path"),
            "openroad_version": orfs_status.get("openroad_version"),
            "yosys_path": orfs_status.get("yosys_path"),
            "yosys_version": orfs_status.get("yosys_version"),
            "gnu_make_available": orfs_status.get("make_available", False),
        },
        "multi_corner_analysis_requested": bool(normalized_corner_libraries),
        "multi_corner_analysis_enabled": bool(
            normalized_corner_libraries and rtl_physical_complete
        ),
        "multi_corner_timing_evidence_complete": False,
        "multi_corner_corners_expected": sorted(requested_corner_names),
        "multi_corner_report_corner_names": sorted(reported_corner_names),
        "multi_corner_report_labels_complete": multi_corner_report_labels_complete,
        "multi_corner_corners_not_listed_in_report": sorted(unlisted_corner_names),
        "timing_corner_libraries": corner_library_manifest,
        "design": top_module,
        "rtl_files": [str(f) for f in rtl_files],
        "rtl_inputs": rtl_input_manifest,
        "rtl_conversion": rtl_conversion,
        "clock_period_ns_source": "cli_analysis_hint" if source_sdc_text is not None else "generated_from_cli",
        "physical_constraint_source": "input_sdc" if source_sdc_text is not None else "generated_sdc",
        "input_sdc": ({
            "source_path": str(source_sdc_path),
            "sha256": source_sdc_sha256,
            "staged_sha256": hashlib.sha256(source_sdc_text.encode("utf-8")).hexdigest(),
            "snapshot_path": str(input_sdc_snapshot),
            "authoritative_for_physical_runs": True,
        } if source_sdc_text is not None else None),
        "clock_period_ns": best_real_clock_period_ns if orfs_ready and real_trajectory else clock_period_ns,
        "requested_clock_period_ns": requested_clock_period_ns if "requested_clock_period_ns" in dir() else clock_period_ns,
        "max_iterations_requested": max_iterations,
        "fixed_iterations_requested": bool(fixed_iterations),
        "analysis_wns_ns": analysis.critical_paths.wns_ns if analysis.critical_paths else None,
        "analysis": analysis.to_dict(),
        "optimization_plan": plan.to_dict(),
        "ai_timing_actions": ai_timing_actions,
        "best_config": best_config,
    }
    summary["physical_feedback_history"] = (
        physical_feedback_tracker.history if orfs_ready else []
    )
    if rtl_physical_complete:
        summary["real_trajectory"] = rtl_real_trajectory
        summary["best_real_wns_ns"] = best_real_wns
        summary["best_real_clock_period_ns"] = best_real_clock_period_ns
        summary["timing_closed"] = real_closed
    summary_path = output_dir / "gli_flow_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    ok(f"Summary: {summary_path}")

    # Versioned copy
    versioned_summary = results_dir / f"{versioned_name}_summary.json"
    versioned_summary.write_text(json.dumps(summary, indent=2))
    ok(f"Versioned: {versioned_summary}")

    # ════════════════════════════════════════════════════════════════
    # FINAL SUMMARY
    # ════════════════════════════════════════════════════════════════
    total_elapsed = time.time() - t_start

    if orfs_ready and real_closed:
        print(f"""
{C.GREEN}╔══════════════════════════════════════════════════════════════════════╗
║                    TIMING CLOSED                                     ║
╚══════════════════════════════════════════════════════════════════════╝{C.RESET}
""")
    elif orfs_ready and not real_closed:
        print(f"""
{C.RED}╔══════════════════════════════════════════════════════════════════════╗
║  TIMING NOT CLOSED — RTL changes recommended                         ║
╚══════════════════════════════════════════════════════════════════════╝{C.RESET}
""")
    else:
        print(f"""
{C.CYAN}╔══════════════════════════════════════════════════════════════════════╗
║  ANALYSIS COMPLETE — Apply optimizations and run OpenROAD             ║
╚══════════════════════════════════════════════════════════════════════╝{C.RESET}
""")

    kv("Design", top_module)
    if no_ai:
        mode_label = (
            "RTL Analysis → Deterministic Optimization → PnR Loop"
            if orfs_ready else "RTL Analysis → Deterministic Optimization"
        )
    else:
        mode_label = (
            "RTL Analysis → AI Inference → PnR Loop"
            if orfs_ready else "RTL Analysis → AI Inference"
        )
    kv("Mode", mode_label)
    if analysis.resources:
        kv("Cells", str(analysis.resources.num_cells))
    if analysis.fanout:
        kv("Max fanout", str(analysis.fanout.max_fanout))
    if analysis.logic_depth:
        kv("Max depth", str(analysis.logic_depth.max_depth))
    if analysis.critical_paths:
        kv("STA WNS", f"{analysis.critical_paths.wns_ns:+.3f}ns")
    if orfs_ready:
        kv("Best PnR WNS", f"{best_real_wns:+.3f}ns", C.GREEN if real_closed else C.RED)
    kv("RTL changes", str(len(plan.rtl_changes)))
    kv("Constraint changes", str(len(plan.constraint_changes)))
    kv("Total time", f"{total_elapsed:.1f}s")
    kv("Version", versioned_name)
    kv("Output dir", str(output_dir))

    # Show RTL change recommendations
    if plan.rtl_changes:
        print(f"\n{C.CYAN}{'━' * 72}")
        print(f"  {C.BOLD}{C.WHITE}RECOMMENDED RTL CHANGES{C.RESET}")
        print(f"{C.CYAN}{'━' * 72}{C.RESET}")
        for ch in plan.rtl_changes:
            conf_color = {"high": C.GREEN, "medium": C.YELLOW, "low": C.RED}.get(ch.confidence, C.DIM)
            print(f"\n  {C.CYAN}#{ch.priority}{C.RESET} {conf_color}[{ch.confidence}]{C.RESET} {C.BOLD}{ch.change_type}{C.RESET} in {ch.module}")
            print(f"    {ch.description}")
            if ch.expected_improvement:
                print(f"    {C.GREEN}Expected: {ch.expected_improvement}{C.RESET}")

    print()


# ══════════════════════════════════════════════════════════════════
# REPORT MODE PIPELINE (legacy v1)
# ══════════════════════════════════════════════════════════════════

def run_report_mode(report_path: Path, no_ai: bool = False):
    """Original v1 pipeline: parse timing report → optimize → iterate."""
    banner()
    kv("Mode", f"{C.YELLOW}Report Analysis (v1){C.RESET}")
    kv("Report", str(report_path))
    kv("Size", f"{report_path.stat().st_size / 1024:.1f} KB")
    t_start = time.time()

    # STEP 1: PARSE
    section(1, "Parse Vivado Report")

    t0 = time.time()
    parsed = load_and_parse_report(str(report_path))
    paths = parsed.get("paths", [])
    elapsed = time.time() - t0

    if not paths:
        fail("No timing paths found — is this a Vivado timing report?")
        sys.exit(1)

    ok(f"Parsed {len(paths)} timing paths in {elapsed:.2f}s")

    design_name = auto_detect_design(report_path)
    sorted_paths = sorted(paths, key=lambda p: p.slack_ns)
    wns = sorted_paths[0].slack_ns
    tns = sum(p.slack_ns for p in paths if p.slack_ns < 0)
    violated = sum(1 for p in paths if p.slack_ns < 0)
    clock_ns = auto_detect_clock(sorted_paths)
    max_depth = max(p.logic_levels for p in paths)

    print()
    kv("Design", design_name, C.BOLD)
    kv("Clock", f"{clock_ns}ns ({1000/clock_ns:.0f}MHz)")
    kv("WNS", f"{wns:+.3f}ns", C.RED if wns < 0 else C.GREEN)
    kv("TNS", f"{tns:+.3f}ns")
    kv("Violated", f"{violated}/{len(paths)} paths")
    kv("Max depth", f"{max_depth} logic levels")

    # Critical paths table
    print(f"\n  {C.BOLD}Critical Paths:{C.RESET}")
    seen = set()
    shown = 0
    for p in sorted_paths:
        key = (round(p.slack_ns, 3), p.source[:40], p.destination[:40])
        if key in seen:
            continue
        seen.add(key)
        shown += 1
        if shown > 5:
            break

        color = C.RED if p.slack_ns < -1.0 else C.YELLOW
        src = p.source.split("/")[-1][:35] if "/" in p.source else p.source[:35]
        dst = p.destination.split("/")[-1][:35] if "/" in p.destination else p.destination[:35]

        print(
            f"    {color}#{shown}{C.RESET}  "
            f"slack={color}{p.slack_ns:+.3f}ns{C.RESET}  "
            f"depth={p.logic_levels:>2}  "
            f"logic={p.logic_delay_ns:.1f}ns({p.logic_pct:.0f}%)  "
            f"route={p.route_delay_ns:.1f}ns({p.route_pct:.0f}%)"
        )
        print(f"       {C.DIM}{src} → {dst}{C.RESET}")
        if p.high_fanout_nets:
            worst_net = max(p.high_fanout_nets, key=lambda n: n.fanout)
            print(f"       {C.YELLOW}⚡ fanout={worst_net.fanout}{C.RESET} {C.DIM}{worst_net.name.split('/')[-1]}{C.RESET}")

    # STEP 2: BUILD SEG
    section(2, "Build Semantic Execution Graph")

    seg = build_from_report_file(
        filepath=str(report_path),
        design_name=design_name,
        run_id=f"{design_name}_closure",
    )
    seg.clock_period_ns = clock_ns

    type_counts = {}
    for node in seg.nodes.values():
        t = node.node_type.value
        type_counts[t] = type_counts.get(t, 0) + 1

    ok(f"{len(seg.nodes)} nodes, {len(seg.edges)} edges")
    info(f"Types: {type_counts}")

    # STEP 3: CONNECT INTELLIGENCE
    section(3, "Connect Intelligence")

    opt_caller = None if no_ai else make_smart_caller(AICREDITS_OPTIMIZER, "Optimizer")
    rtl_caller = None if no_ai else make_smart_caller(AICREDITS_RTL, "RTL Analyzer")

    if no_ai:
        info("--no-ai: deterministic report analysis; external LLM requests disabled")
    elif opt_caller:
        endpoint = _caller_endpoint(opt_caller, AICREDITS_OPTIMIZER)
        ok(f"Optimizer: {C.BOLD}{endpoint.model}{C.RESET} via {endpoint.provider}")
    else:
        warn("No API key → deterministic optimizer (set AICREDITS_API_KEY or GEMINI_API_KEY)")

    if rtl_caller:
        endpoint = _caller_endpoint(rtl_caller, AICREDITS_RTL)
        ok(f"RTL Feedback: {C.BOLD}{endpoint.model}{C.RESET} via {endpoint.provider}")
    else:
        warn(f"RTL Feedback: deterministic mode")

    # Check OpenROAD
    orfs = ORFSRunner()
    orfs_status = orfs.check_status()
    orfs_toolchain_ready = bool(orfs_status["ready"])
    # A timing report does not provide RTL to synthesize. Running an ORFS
    # example selected by a similar design name would produce physical data
    # for a different design and could be mistaken for closure evidence.
    orfs_ready = False

    if orfs_toolchain_ready:
        info("OpenROAD is available, but report mode has no RTL input; physical PnR is skipped.")
        info("Use RTL-to-GDSII mode to produce physical timing evidence for this design.")
    else:
        missing = [k for k, v in orfs_status.items() if not v and k != "ready"]
        warn(f"OpenROAD: not available ({', '.join(missing)})")
        info("Report analysis will continue without physical implementation.")

    # STEP 4: CLOSURE
    max_iter = compute_smart_max_iter(wns, max_depth)

    initial_config = {"PLACE_DENSITY": "0.70", "CTS_BUF_DISTANCE": "100"}
    max_fo = max((p.max_net_fanout for p in paths), default=50)
    if max_fo > 30:
        initial_config["MAX_FANOUT"] = str(max_fo)
    physical_improvement_ns = None

    if orfs_ready:
        section(4, "Autonomous Timing Closure (Real OpenROAD)")
        info(f"Target: WNS ≥ 0ns | Max iterations: {max_iter}")
        info(f"Each iteration runs FULL OpenROAD: Synth → Place → CTS → Route → Timing")

        available = orfs.get_available_designs()
        target_design = None
        design_config = None
        design_lower = design_name.lower()
        for d in available:
            if d.lower() in design_lower or design_lower in d.lower():
                target_design = d
                design_config = f"designs/{orfs.platform}/{d}/config.mk"
                break
        if not target_design and "gcd" in available:
            target_design = "gcd"
            design_config = f"designs/{orfs.platform}/gcd/config.mk"
            info(f"Using 'gcd' as test design (your design '{design_name}' not in ORFS)")

        info(f"Initial config: {initial_config}")
        print()

        loop = ClosureLoop(
            mode="simulation",
            max_iterations=max_iter,
            convergence_threshold_ns=0.005,
            convergence_patience=3,
            llm_call_fn=opt_caller,
            enable_rtl_feedback=not no_ai,
        )
        if rtl_caller and loop.rtl_analyzer:
            loop.rtl_analyzer._llm_call = rtl_caller
            endpoint = _caller_endpoint(rtl_caller, AICREDITS_RTL)
            loop.rtl_analyzer._endpoint_info = f"{endpoint.provider}/{endpoint.model}"

        t0 = time.time()
        sim_result = loop.run(
            initial_seg=seg,
            design_name=design_name,
            initial_config=initial_config,
        )

        physical_feedback_tracker = PhysicalFeedbackTracker(
            design_name=design_name,
            llm_call_fn=opt_caller if not no_ai else None,
        )
        real_trajectory = []
        current_config = dict(initial_config)
        best_real_wns = -999.0
        best_real_config = dict(initial_config)
        best_real_iter = 0
        real_closed = False

        print(f"  {C.BOLD}Iteration 0: Baseline{C.RESET}")
        info("OpenROAD: Synth → Floorplan → Place → CTS → Route → Timing")
        baseline_result = orfs.run_design(
            design_config=design_config,
            changes=None,
            iteration=0,
            clean=True,
        )
        if baseline_result.success:
            real_trajectory.append({
                "iteration": 0,
                "wns_ns": baseline_result.wns_ns,
                "tns_ns": baseline_result.tns_ns,
                "num_violations": baseline_result.num_violations,
                "setup_violation_count": baseline_result.setup_violation_count,
                "hold_violation_count": baseline_result.hold_violation_count,
                "timing_evidence_complete": baseline_result.timing_evidence_complete,
                "reported_corners": baseline_result.reported_corners,
                "timing_met": baseline_result.timing_met,
                "changes": {},
                "runtime_s": baseline_result.runtime_seconds,
            })
            baseline_feedback = physical_feedback_tracker.record(
                baseline_result,
                iteration=0,
                clock_period_ns=clock_ns,
                # This baseline runs with ORFS design defaults. GLI closure
                # overrides begin with the following physical iteration.
                config={},
            )
            real_trajectory[-1]["seg_ccr"] = baseline_feedback.summary
            best_real_wns = baseline_result.wns_ns
            prev_wns = baseline_result.wns_ns
            ok(f"Baseline: WNS={baseline_result.wns_ns:+.3f}ns TNS={baseline_result.tns_ns:+.3f}ns ({baseline_result.runtime_seconds:.0f}s)")

            if baseline_result.timing_met:
                print(f"\n  {C.GREEN}{C.BOLD}✓ TIMING ALREADY MET{C.RESET}")
                real_closed = True
        else:
            fail(f"Baseline failed: {baseline_result.error}")
            physical_feedback_tracker.record(
                baseline_result,
                iteration=0,
                clock_period_ns=clock_ns,
                config=current_config,
            )

        proposed_changes = []
        for rec in sim_result.history:
            if rec.changes_applied:
                proposed_changes.append(rec.changes_applied)

        progressive_knobs = [
            {"PLACE_DENSITY": "0.75"},
            {"PLACE_DENSITY": "0.80"},
            {"CTS_BUF_DISTANCE": "70"},
            {"PLACE_DENSITY": "0.85", "CTS_BUF_DISTANCE": "50"},
            {"SETUP_SLACK_MARGIN": "0.10"},
            {"PLACE_DENSITY": "0.90", "SETUP_SLACK_MARGIN": "0.15"},
            {"CELL_SIZING": "aggressive"},
            {"PLACE_DENSITY": "0.92", "CTS_BUF_DISTANCE": "30"},
            {"SETUP_SLACK_MARGIN": "0.20"},
            {"PLACE_DENSITY": "0.95", "CTS_BUF_DISTANCE": "20", "SETUP_SLACK_MARGIN": "0.25"},
        ]

        all_change_sets = proposed_changes + progressive_knobs

        stagnant = 0
        if not real_closed and baseline_result.success:
            for i, changes in enumerate(all_change_sets[:max_iter], 1):
                current_config.update(changes)
                ccr_changes = dict(physical_feedback_tracker.pending_changes)
                if ccr_changes:
                    current_config.update(ccr_changes)
                    physical_feedback_tracker.pending_changes = {}
                physical_changes = dict(changes)
                physical_changes.update(ccr_changes)

                print(f"\n  {C.BOLD}Iteration {i}: {C.YELLOW}{physical_changes}{C.RESET}")
                info("OpenROAD: Synth → Floorplan → Place → CTS → Route → Timing")

                iter_result = orfs.run_design(
                    design_config=design_config,
                    changes=current_config,
                    iteration=i,
                    clean=True,
                )

                if iter_result.success:
                    real_wns = iter_result.wns_ns
                    real_tns = iter_result.tns_ns
                    improvement = real_wns - prev_wns

                    real_trajectory.append({
                        "iteration": i,
                        "wns_ns": real_wns,
                        "tns_ns": real_tns,
                        "num_violations": iter_result.num_violations,
                        "setup_violation_count": iter_result.setup_violation_count,
                        "hold_violation_count": iter_result.hold_violation_count,
                        "timing_evidence_complete": iter_result.timing_evidence_complete,
                        "reported_corners": iter_result.reported_corners,
                        "timing_met": iter_result.timing_met,
                        "changes": physical_changes,
                        "config": dict(current_config),
                        "runtime_s": iter_result.runtime_seconds,
                    })
                    physical_feedback = physical_feedback_tracker.record(
                        iter_result,
                        iteration=i,
                        clock_period_ns=clock_ns,
                        config=current_config,
                    )
                    real_trajectory[-1]["seg_ccr"] = physical_feedback.summary
                    if physical_feedback.summary.get("validated_pnr_changes"):
                        info(
                            "SEG/CCR validated next-iteration PnR changes: "
                            f"{physical_feedback.summary['validated_pnr_changes']}"
                        )

                    if iter_result.timing_met:
                        wns_color = C.GREEN
                        marker = f"{C.GREEN}▶▶▶{C.RESET}"
                    elif improvement > 0:
                        wns_color = C.YELLOW
                        marker = f"{C.YELLOW} ▲ {C.RESET}"
                    elif improvement < 0:
                        wns_color = C.RED
                        marker = f"{C.RED} ▼ {C.RESET}"
                    else:
                        wns_color = C.DIM
                        marker = f"{C.DIM} · {C.RESET}"

                    print(f"  {marker} WNS={wns_color}{real_wns:+.3f}ns{C.RESET} TNS={real_tns:+.3f}ns (Δ={improvement:+.3f}ns) ({iter_result.runtime_seconds:.0f}s)")

                    if real_wns > best_real_wns:
                        best_real_wns = real_wns
                        best_real_config = dict(current_config)
                        best_real_iter = i
                        stagnant = 0
                    else:
                        stagnant += 1

                    prev_wns = real_wns

                    if iter_result.timing_met:
                        print(f"\n  {C.GREEN}{C.BOLD}✓ REAL TIMING CLOSED at iteration {i}!{C.RESET}")
                        real_closed = True
                        break

                    if stagnant >= 3:
                        print(f"\n  {C.YELLOW}⚠ No improvement for {stagnant} iterations — stopping{C.RESET}")
                        break
                else:
                    fail(f"Iteration {i} failed: {iter_result.error}")
                    physical_feedback_tracker.record(
                        iter_result,
                        iteration=i,
                        clock_period_ns=clock_ns,
                        config=current_config,
                    )
                    continue

        best_config = best_real_config
        sim_time = time.time() - t0

        print(f"\n  {C.BOLD}Real OpenROAD Trajectory:{C.RESET}")
        for entry in real_trajectory:
            it = entry["iteration"]
            w = entry["wns_ns"]
            t_ns = entry["tns_ns"]
            if entry.get("timing_met", False):
                marker = f"{C.GREEN}▶▶▶{C.RESET}"
                wns_color = C.GREEN
            else:
                marker = f"{C.DIM} · {C.RESET}"
                wns_color = C.DIM
            ch = entry.get("changes", {})
            ch_str = f"  {C.DIM}[{', '.join(f'{k}={v}' for k,v in ch.items())}]{C.RESET}" if ch else ""
            print(f"  {marker} iter {it:>2}: WNS={wns_color}{w:>8.3f}ns{C.RESET}  TNS={t_ns:>8.3f}ns{ch_str}")

        improvement_ns = best_real_wns - real_trajectory[0]["wns_ns"] if real_trajectory else 0
        physical_improvement_ns = improvement_ns
        print(f"\n  Best real WNS: {C.GREEN}{best_real_wns:+.3f}ns{C.RESET} at iteration {best_real_iter}")
        print(f"  Total time: {sim_time:.1f}s")

        class _RealResult:
            pass
        result = _RealResult()
        result.closed = real_closed
        result.best_wns_ns = best_real_wns
        result.iterations_used = len(real_trajectory) - 1
        result.stop_reason = "closed" if real_closed else "max_iter"
        result.history = []
        result.best_iteration = best_real_iter
        result.rtl_feedback = None
        if not real_closed and hasattr(sim_result, 'rtl_feedback'):
            result.rtl_feedback = sim_result.rtl_feedback

    else:
        section(4, "Autonomous Timing Closure (Simulation)")
        info(f"Target: WNS ≥ 0ns | Max iterations: {max_iter}")
        info(f"OpenROAD not available — using simulation mode")

        loop = ClosureLoop(
            mode="simulation",
            max_iterations=max_iter,
            convergence_threshold_ns=0.005,
            convergence_patience=3,
            llm_call_fn=opt_caller,
            enable_rtl_feedback=not no_ai,
        )
        if rtl_caller and loop.rtl_analyzer:
            loop.rtl_analyzer._llm_call = rtl_caller
            endpoint = _caller_endpoint(rtl_caller, AICREDITS_RTL)
            loop.rtl_analyzer._endpoint_info = f"{endpoint.provider}/{endpoint.model}"

        info(f"Initial config: {initial_config}")
        print()

        t0 = time.time()
        result = loop.run(
            initial_seg=seg,
            design_name=design_name,
            initial_config=initial_config,
        )
        sim_result = result
        sim_time = time.time() - t0

        best_config = dict(initial_config)
        for rec in result.history[:result.best_iteration + 1]:
            best_config.update(rec.changes_applied)

        improvement_ns = result.best_wns_ns - seg.wns_ns

        if result.closed:
            print(f"\n  {C.GREEN}{C.BOLD}✓ SIMULATION: TIMING CLOSED{C.RESET}")
        else:
            print(f"\n  {C.RED}{C.BOLD}✗ SIMULATION: NOT CLOSED ({result.stop_reason}){C.RESET}")

        print(f"\n  {C.BOLD}Trajectory:{C.RESET}")
        for rec in result.history:
            if rec.wns_ns >= 0:
                marker = f"{C.GREEN}▶▶▶{C.RESET}"
                wns_color = C.GREEN
            elif rec.improvement_ns > 0:
                marker = f"{C.YELLOW} ▲ {C.RESET}"
                wns_color = C.YELLOW
            elif rec.improvement_ns < 0:
                marker = f"{C.RED} ▼ {C.RESET}"
                wns_color = C.RED
            else:
                marker = f"{C.DIM} · {C.RESET}"
                wns_color = C.DIM

            delta = f"Δ={rec.improvement_ns:+.3f}ns" if rec.iteration > 0 else "baseline"
            changes = ""
            if rec.changes_applied:
                changes = f"  {C.DIM}[{', '.join(f'{k}={v}' for k,v in rec.changes_applied.items())}]{C.RESET}"
            print(f"  {marker} iter {rec.iteration:>2}: WNS={wns_color}{rec.wns_ns:>8.3f}ns{C.RESET}  ({delta}){changes}")

        print(f"\n  Simulation improvement: {C.GREEN}{improvement_ns:+.3f}ns{C.RESET} in {result.iterations_used} iterations ({sim_time:.1f}s)")

    # STEP 5: GENERATE CONSTRAINT FILES
    section(5, "Generate Constraint Files")

    results_dir = Path("results")
    results_dir.mkdir(parents=True, exist_ok=True)
    report_stem = report_path.stem

    existing = sorted(results_dir.glob(f"{report_stem}_v*.rpt"))
    if existing:
        last_ver = max(
            int(re.search(r"_v(\d+)", f.stem).group(1))
            for f in existing if re.search(r"_v(\d+)", f.stem)
        )
        version = last_ver + 1
    else:
        version = 1
    versioned_name = f"{report_stem}_v{version}"

    output_dir = Path(f"gli_flow_runs/{design_name}")
    output_dir.mkdir(parents=True, exist_ok=True)

    orfs_config_path = output_dir / "config_override.mk"
    generate_override_mk(best_config, orfs_config_path, result.best_iteration)
    ok(f"ORFS config: {orfs_config_path}")

    from src.runners.constraint_writer import ConstraintWriter, ConstraintPatch
    vivado_writer = ConstraintWriter(tool="vivado")
    vivado_patch = ConstraintPatch(changes=best_config, tool="vivado", iteration=result.best_iteration)
    vivado_tcl_path = output_dir / "vivado_overrides.tcl"
    vivado_writer.write_vivado_tcl(vivado_patch, vivado_tcl_path)
    ok(f"Vivado TCL: {vivado_tcl_path}")

    sdc_path = output_dir / "timing_overrides.sdc"
    vivado_writer.write_sdc(vivado_patch, sdc_path)
    ok(f"SDC: {sdc_path}")

    report_real_trajectory = real_trajectory if orfs_ready and "real_trajectory" in dir() else []
    report_physical_complete = bool(report_real_trajectory)
    report_physical_closed = bool(real_closed) if orfs_ready and "real_closed" in dir() else False
    report_execution_mode = (
        "physical_pnr" if report_physical_complete
        else "physical_pnr_failed" if orfs_ready
        else "simulation_only"
    )

    summary = {
        "mode": "report",
        "design": design_name,
        "input_report": str(report_path),
        "execution_mode": report_execution_mode,
        "physical_pnr_attempted": bool(orfs_ready),
        "physical_pnr_completed": report_physical_complete,
        "timing_closed_physical": report_physical_closed,
        "physical_platform": orfs.platform if orfs_ready else None,
        "initial_wns_ns": wns,
        "initial_tns_ns": tns,
        "simulated_wns_ns": sim_result.best_wns_ns,
        "improvement_ns": sim_result.best_wns_ns - wns,
        "physical_improvement_ns": physical_improvement_ns,
        "iterations": sim_result.iterations_used,
        "physical_iterations": max(0, len(report_real_trajectory) - 1),
        "timing_closed_simulation": sim_result.closed,
        "best_real_wns_ns": best_real_wns if report_physical_complete else None,
        "real_trajectory": report_real_trajectory,
        "physical_feedback_history": (
            physical_feedback_tracker.history if orfs_ready else []
        ),
        "best_config": best_config,
        "ai_enabled": bool(not no_ai and (opt_caller or rtl_caller)),
        "llm_provider": (
            f"{_caller_endpoint(opt_caller or rtl_caller, AICREDITS_OPTIMIZER).provider}/"
            f"{_caller_endpoint(opt_caller or rtl_caller, AICREDITS_OPTIMIZER).model}"
            if (opt_caller or rtl_caller) else ""
        ),
        "llm_provider_requested": os.environ.get("GLI_LLM_PROVIDER", "auto").strip().lower(),
        "requested_gemini_model": os.environ.get("GLI_GEMINI_MODEL", "").strip(),
        "constraint_files": {
            "orfs_config": str(orfs_config_path),
            "vivado_tcl": str(vivado_tcl_path),
            "sdc": str(sdc_path),
        },
    }
    if sim_result.optimization_plans:
        summary["optimization_history"] = sim_result.optimization_plans
        summary["optimization_plan"] = sim_result.optimization_plans[-1]
    if result.rtl_feedback:
        feedback = result.rtl_feedback
        feedback_provider = str(feedback.llm_used or "deterministic")
        feedback_source = (
            "deterministic_fallback" if "fallback" in feedback_provider.lower()
            else "llm" if feedback_provider.lower() != "deterministic"
            else "deterministic"
        )
        summary["rtl_feedback"] = {
            "diagnosis": feedback.diagnosis,
            "inference_source": feedback_source,
            "inference_provider": feedback_provider if feedback_source != "deterministic" else "",
            "suggestions": [
                {
                    "module": suggestion.module,
                    "transformation": suggestion.transformation,
                    "description": suggestion.description,
                    "expected_improvement_ns": suggestion.expected_improvement_ns,
                    "complexity": suggestion.complexity,
                    "changes_functionality": suggestion.changes_functionality,
                    "implementation_hint": suggestion.implementation_hint,
                }
                for suggestion in feedback.suggestions
            ],
        }
        plan = summary.get("optimization_plan")
        if not isinstance(plan, dict) or not plan:
            summary["optimization_plan"] = {
                "summary": feedback.diagnosis,
                "rtl_changes": summary["rtl_feedback"]["suggestions"],
                "constraint_changes": [],
                "inference_source": feedback_source,
                "inference_provider": summary["rtl_feedback"]["inference_provider"],
            }
    summary_path = output_dir / "gli_flow_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    ok(f"Summary: {summary_path}")

    print(f"\n  {C.BOLD}Optimized Parameters:{C.RESET}")
    for param, value in sorted(best_config.items()):
        orig = initial_config.get(param, "—")
        changed = orig != value and orig != "—"
        marker = f"{C.GREEN}*{C.RESET}" if changed else " "
        print(f"  {marker} {C.YELLOW}{param}{C.RESET} = {C.BOLD}{value}{C.RESET}" +
              (f"  {C.DIM}(was {orig}){C.RESET}" if changed else ""))

    # STEP 6: SAVE & VISUALIZE
    section(6, "Save Results & Visualize")

    summary["version"] = version
    summary["real_trajectory"] = report_real_trajectory
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    ok(f"Summary: {summary_path}")

    versioned_summary = results_dir / f"{versioned_name}_summary.json"
    versioned_summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    ok(f"Versioned summary: {versioned_summary}")

    for src_file, suffix in [
        (output_dir / "config_override.mk", "_config.mk"),
        (output_dir / "vivado_overrides.tcl", "_vivado.tcl"),
        (output_dir / "timing_overrides.sdc", "_timing.sdc"),
    ]:
        if src_file.exists():
            shutil.copy2(src_file, results_dir / f"{versioned_name}{suffix}")

    if orfs_ready and 'orfs' in dir():
        flow_dir = orfs.orfs_dir / "flow"
        td = target_design if 'target_design' in dir() else "gcd"
        odb_path = flow_dir / "results" / orfs.platform / td / "base" / "5_route.odb"
        if not odb_path.exists():
            odb_path = flow_dir / "results" / orfs.platform / td / "base" / "6_final.odb"

        if odb_path.exists():
            print(f"\n  {C.BOLD}Opening OpenROAD GUI...{C.RESET}")
            ok(f"Loading: {odb_path}")
            openroad_exe = orfs.openroad_exe or shutil.which("openroad") or "openroad"
            env = os.environ.copy()
            tcl_script = output_dir / "_open_gui.tcl"
            tcl_script.write_text(f'read_db {odb_path}\n', encoding="utf-8")
            subprocess.Popen(
                [openroad_exe, "-gui", str(tcl_script)],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    else:
        info("OpenROAD not available — constraint files saved for manual use")

    total_elapsed = time.time() - t_start

    if report_physical_complete and report_physical_closed:
        final_status = "PHYSICAL TIMING CLOSED"
        status_color = C.GREEN
    elif report_physical_complete:
        final_status = "PHYSICAL TIMING NOT CLOSED"
        status_color = C.RED
    elif orfs_ready:
        final_status = "PHYSICAL PnR FAILED — NO MEASURED RESULT"
        status_color = C.RED
    elif result.closed:
        final_status = "SIMULATION ONLY — HEURISTIC TARGET MET"
        status_color = C.YELLOW
    else:
        final_status = "SIMULATION ONLY — HEURISTIC TARGET NOT MET"
        status_color = C.YELLOW

    print(f"\n  {status_color}{C.BOLD}{final_status}{C.RESET}")
    if not report_physical_complete and not orfs_ready:
        print(f"  {C.DIM}No routed timing result is available. Simulation estimates are heuristic only.{C.RESET}")

    kv("Design", design_name)
    kv("Initial WNS", f"{wns:+.3f}ns", C.RED)
    kv("Simulated WNS", f"{result.best_wns_ns:+.3f}ns", C.GREEN if result.closed else C.RED)
    kv("Improvement", f"{improvement_ns:+.3f}ns", C.GREEN)
    kv("Iterations", f"{result.iterations_used}")
    kv("Total time", f"{total_elapsed:.1f}s")
    kv("Version", versioned_name)
    kv("Results dir", str(results_dir))
    kv("Output dir", str(output_dir))

    if result.rtl_feedback:
        fb = result.rtl_feedback
        print(f"\n{C.RED}{'━' * 72}")
        print(f"  {C.BOLD}{C.WHITE}RTL-LEVEL FEEDBACK{C.RESET}")
        print(f"{C.RED}{'━' * 72}{C.RESET}")
        print(f"\n  {fb.diagnosis}")

        if fb.suggestions:
            print(f"\n  {C.BOLD}RTL Changes Required:{C.RESET}")
            for s in fb.suggestions:
                cmplx_color = {"low": C.GREEN, "medium": C.YELLOW, "high": C.RED}.get(s.complexity, C.DIM)
                flag = f" {C.RED}⚠ CHANGES BEHAVIOR{C.RESET}" if s.changes_functionality else ""
                print(f"\n    {C.CYAN}#{s.priority}{C.RESET} {cmplx_color}[{s.complexity.upper()}]{C.RESET} {C.BOLD}{s.transformation}{C.RESET} in {s.module}{flag}")
                print(f"      {s.description}")
                print(f"      {C.GREEN}Expected: {s.expected_improvement_ns:+.2f}ns{C.RESET}")
                if s.implementation_hint:
                    print(f"      {C.DIM}💡 {s.implementation_hint}{C.RESET}")

    print()


# ══════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════

def _configure_console_encoding():
    """Keep the Unicode CLI output usable in Windows consoles and captures."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main():
    _configure_console_encoding()

    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(f"""
{C.BOLD}GLI-FLOW v2{C.RESET} — Autonomous VLSI Timing Closure

{C.BOLD}Usage:{C.RESET}
  python3 gli_flow.py <input>

  Input can be:
    report.rpt       Vivado timing report → v1 analysis pipeline
    module.sv        RTL file → v2 RTL-aware pipeline
    ./rtl_dir/       Directory of RTL → v2 RTL-aware pipeline

{C.BOLD}Options:{C.RESET}
  --top MODULE       Set top module name (auto-detected if omitted)
  --clock PERIOD     Clock period in ns (default: 20.0)
  --clock-port PORT  Clock port name (default: clk)
  --sdc PATH         Use a project SDC as the authoritative physical constraint file
  --platform NAME    Select an installed ORFS physical-design platform
  --pdk-root PATH    Override the configured WSL PDK root directory
  --corner NAME=LIB  Add a Liberty timing corner; repeat for each corner/library
  --max-iter N       Max PnR iterations (default: 10)
  --fixed-iterations Run all requested iterations, even after stagnation
  --require-llm      Stop before PnR unless a live LLM response was received
  --work-root PATH   Store generated files in an isolated workspace
  --save-only        Apply AI changes & save files, skip PnR loop

{C.BOLD}Examples:{C.RESET}
  python3 gli_flow.py soc_timing_report.txt
  python3 gli_flow.py uart_top.sv
  python3 gli_flow.py ./uart_rtl/ --top uart_top --clock 10.0
  python3 gli_flow.py ./dma_rtl/ --top dma_fsm --clock 20.0

{C.BOLD}What happens (RTL mode):{C.RESET}
  1. Reads RTL files (.sv/.v)
  2. Synthesizes with Yosys
  3. Analyzes: fanout, logic depth, resources, critical paths
  4. AI inference proposes RTL & constraint changes
  5. Runs OpenROAD PnR iteration loop
  6. Produces optimized constraints + change recommendations

{C.BOLD}Setup:{C.RESET}
  {C.CYAN}./setup_openroad.sh{C.RESET}     Configure native WSL OpenROAD, Yosys, ORFS, and the PDK
  Add AICREDITS_API_KEY to .env for LLM-powered optimization
""")
        sys.exit(0)

    logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")

    # Parse arguments
    input_path = None
    top_module = ""
    clock_period = 20.0
    clock_port = "clk"
    input_sdc_path = None
    platform_override = None
    pdk_root_override = None
    corner_libraries = {}
    max_iter = 10
    save_only = False
    no_ai = False
    fixed_iterations = False
    require_llm = False
    work_root = None

    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--top" and i + 1 < len(args):
            top_module = args[i + 1]
            i += 2
        elif args[i] == "--clock" and i + 1 < len(args):
            clock_period = float(args[i + 1])
            i += 2
        elif args[i] == "--clock-port" and i + 1 < len(args):
            clock_port = args[i + 1]
            i += 2
        elif args[i] == "--sdc" and i + 1 < len(args):
            input_sdc_path = Path(args[i + 1]).expanduser().resolve()
            i += 2
        elif args[i] == "--platform" and i + 1 < len(args):
            platform_override = args[i + 1]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", platform_override):
                print(f"Error: invalid ORFS platform name: {platform_override!r}")
                sys.exit(2)
            i += 2
        elif args[i] == "--pdk-root" and i + 1 < len(args):
            pdk_root_override = Path(args[i + 1]).expanduser().resolve()
            i += 2
        elif args[i] == "--corner" and i + 1 < len(args):
            corner_spec = args[i + 1]
            if "=" not in corner_spec:
                print("Error: --corner must be NAME=/path/to/corner.lib")
                sys.exit(2)
            corner_name, library_path = corner_spec.split("=", 1)
            corner_libraries.setdefault(corner_name, []).append(
                Path(library_path).expanduser().resolve()
            )
            i += 2
        elif args[i] == "--max-iter" and i + 1 < len(args):
            max_iter = int(args[i + 1])
            i += 2
        elif args[i] == "--fixed-iterations":
            fixed_iterations = True
            i += 1
        elif args[i] == "--require-llm":
            require_llm = True
            i += 1
        elif args[i] == "--work-root" and i + 1 < len(args):
            work_root = Path(args[i + 1]).expanduser().resolve()
            i += 2
        elif args[i] == "--save-only":
            save_only = True
            i += 1
        elif args[i] == "--no-ai":
            no_ai = True
            i += 1
        elif not args[i].startswith("--"):
            input_path = Path(args[i])
            i += 1
        else:
            print(f"Unknown option: {args[i]}")
            sys.exit(1)

    if not input_path:
        print("Error: no input file or directory specified")
        sys.exit(1)

    if require_llm and no_ai:
        print("Error: --no-ai and --require-llm cannot be used together")
        sys.exit(2)

    if not input_path.exists():
        print(f"Error: {input_path} not found")
        sys.exit(1)

    # Detect input type and route to appropriate pipeline
    input_type = detect_input_type(input_path)

    if input_type in ("rtl_file", "rtl_dir"):
        rtl_files = collect_rtl_files(input_path)
        if not rtl_files:
            print(f"Error: no .sv or .v files found in {input_path}")
            sys.exit(1)
        rtl_files = [path.resolve() for path in rtl_files]

        # Keep ordinary runs in the project root. Isolated work roots let
        # experiment drivers preserve each run without overwriting artifacts.
        execution_root = work_root or Path(__file__).resolve().parent
        execution_root.mkdir(parents=True, exist_ok=True)
        os.chdir(execution_root)

        run_rtl_mode(
            rtl_files=rtl_files,
            top_module=top_module,
            clock_period_ns=clock_period,
            clock_port=clock_port,
            max_iterations=max_iter,
            save_only=save_only,
            no_ai=no_ai,
            input_sdc_path=input_sdc_path,
            platform=platform_override,
            pdk_root=pdk_root_override,
            corner_libraries=corner_libraries or None,
            fixed_iterations=fixed_iterations,
            require_llm=require_llm,
        )
    elif input_type in ("report", "report_dir"):
        if (
            input_sdc_path is not None
            or platform_override is not None
            or pdk_root_override is not None
            or corner_libraries
        ):
            print("Error: --sdc, --platform, --pdk-root, and --corner require RTL input")
            sys.exit(1)
        if input_type == "report_dir":
            rpt_files = sorted(input_path.glob("*.rpt")) + sorted(input_path.glob("*.txt"))
            if not rpt_files:
                print(f"Error: no report files found in {input_path}")
                sys.exit(1)
            input_path = rpt_files[0]

        execution_root = work_root or Path(__file__).resolve().parent
        execution_root.mkdir(parents=True, exist_ok=True)
        os.chdir(execution_root)
        run_report_mode(input_path, no_ai=no_ai)
    else:
        print(f"Error: cannot determine input type for {input_path}")
        print("Supported: .sv, .v (RTL), .rpt, .txt (timing reports), or a directory")
        sys.exit(1)


if __name__ == "__main__":
    main()

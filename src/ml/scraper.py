"""
VLSI Optimization Knowledge Scraper
Scrapes timing closure techniques, RTL optimization patterns, and
OpenROAD-specific strategies from curated sources.
"""

import json
import hashlib
import logging
import re
import time
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# ── Data model ──────────────────────────────────────────────────────

@dataclass
class OptimizationPattern:
    """A single optimization technique/pattern scraped from the web."""
    id: str = ""
    title: str = ""
    source_url: str = ""
    source_name: str = ""
    category: str = ""          # timing_closure, rtl_optimization, pnr_tuning, constraint, openroad
    subcategory: str = ""       # pipelining, retiming, fanout, carry_opt, fsm, mux, memory, etc.
    description: str = ""
    technique: str = ""         # The actual optimization technique
    code_before: str = ""       # Example RTL before optimization
    code_after: str = ""        # Example RTL after optimization
    applicability: str = ""     # When to apply this pattern
    expected_improvement: str = ""
    risk: str = ""
    tags: list = field(default_factory=list)
    path_features: list = field(default_factory=list)  # What critical path features trigger this


# ── Curated source list ─────────────────────────────────────────────

SOURCES = [
    # OpenROAD documentation
    {
        "url": "https://openroad-flow-scripts.readthedocs.io/en/latest/user/FlowTuning.html",
        "name": "OpenROAD Flow Tuning Guide",
        "category": "pnr_tuning",
    },
    {
        "url": "https://openroad.readthedocs.io/en/latest/main/src/rsz/README.html",
        "name": "OpenROAD Resizer",
        "category": "timing_closure",
    },
    {
        "url": "https://openroad.readthedocs.io/en/latest/main/src/cts/README.html",
        "name": "OpenROAD CTS",
        "category": "timing_closure",
    },
    # VLSI timing closure techniques
    {
        "url": "https://www.design-reuse.com/articles/42580/timing-closure-in-vlsi-design.html",
        "name": "Timing Closure in VLSI Design",
        "category": "timing_closure",
    },
    {
        "url": "https://anysilicon.com/timing-closure-tips/",
        "name": "AnySilicon Timing Closure Tips",
        "category": "timing_closure",
    },
    # RTL optimization
    {
        "url": "https://www.chipverify.com/verilog/verilog-timing-control",
        "name": "ChipVerify Verilog Timing",
        "category": "rtl_optimization",
    },
    # sky130 specific
    {
        "url": "https://skywater-pdk.readthedocs.io/en/main/rules/assumptions.html",
        "name": "SKY130 PDK Design Rules",
        "category": "openroad",
    },
    # ── ML-for-EDA research sources ────────────────────────────────
    {
        "url": "https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts/blob/master/docs/tutorials/FlowTuning.md",
        "name": "ORFS Flow Tuning Tutorial",
        "category": "pnr_tuning",
    },
    {
        "url": "https://chipverify.com/rtl-synthesis/timing-closure-techniques",
        "name": "ChipVerify Timing Closure Techniques",
        "category": "timing_closure",
    },
    {
        "url": "https://www.01signal.com/constraints/timing/timing-closure/",
        "name": "01Signal Timing Closure Guide",
        "category": "timing_closure",
    },
    {
        "url": "https://arxiv.org/abs/2510.26985",
        "name": "ML for Physical Design (arxiv)",
        "category": "ml_eda",
    },
    {
        "url": "https://github.com/NVlabs/CircuitOps",
        "name": "CircuitOps — GNN bridge for EDA",
        "category": "ml_eda",
    },
    {
        "url": "https://github.com/limbo018/DREAMPlace",
        "name": "DREAMPlace GPU-Accelerated Placement",
        "category": "ml_eda",
    },
]

# ── Built-in knowledge (always available, no scraping needed) ───────

BUILTIN_PATTERNS = [
    OptimizationPattern(
        id="builtin_pipeline_insert",
        title="Pipeline Register Insertion",
        category="rtl_optimization",
        subcategory="pipelining",
        description="Insert pipeline registers to break long combinational paths into multiple clock cycles.",
        technique=(
            "Identify the longest combinational path between two flip-flops. "
            "Insert a register stage at approximately the midpoint. "
            "Split the combinational logic into two stages: "
            "stage1_comb → stage1_reg → stage2_comb → destination_reg. "
            "Update any dependent logic to account for the extra cycle of latency."
        ),
        code_before=(
            "// Single-cycle: long combinational path\n"
            "always_comb begin\n"
            "    result = func_a(func_b(func_c(input_data)));\n"
            "end\n"
            "always_ff @(posedge clk) out_q <= result;"
        ),
        code_after=(
            "// Two-cycle pipelined version\n"
            "always_comb begin\n"
            "    stage1_result = func_c(input_data);  // first half\n"
            "end\n"
            "always_ff @(posedge clk) stage1_q <= stage1_result;\n"
            "\n"
            "always_comb begin\n"
            "    result = func_a(func_b(stage1_q));   // second half\n"
            "end\n"
            "always_ff @(posedge clk) out_q <= result;"
        ),
        applicability="Critical path has >20 logic levels or path delay > 60% of clock period",
        expected_improvement="50% reduction in critical path delay (doubles latency by 1 cycle)",
        risk="Adds 1 cycle latency to the data path; may break existing handshake protocols",
        tags=["pipelining", "critical_path", "logic_depth"],
        path_features=["deep_logic", "long_comb_chain", "adder_chain", "mux_chain"],
    ),
    OptimizationPattern(
        id="builtin_carry_select",
        title="Carry-Select Adder Optimization",
        category="rtl_optimization",
        subcategory="carry_optimization",
        description="Replace ripple-carry adders with carry-select or carry-lookahead for wide additions.",
        technique=(
            "For additions wider than 16 bits on the critical path: "
            "Split into upper and lower halves. Compute upper half twice "
            "(assuming carry_in=0 and carry_in=1). Select based on actual carry. "
            "Or use a prefix tree (Brent-Kung, Kogge-Stone) structure."
        ),
        code_before=(
            "// Ripple carry (deep logic path)\n"
            "assign sum = a + b + carry_in;"
        ),
        code_after=(
            "// Carry-select: parallel upper computation\n"
            "wire [15:0] sum_lo = a[15:0] + b[15:0] + carry_in;\n"
            "wire carry_mid = sum_lo[16]; // would need extra bit\n"
            "wire [15:0] sum_hi_0 = a[31:16] + b[31:16];      // carry=0\n"
            "wire [15:0] sum_hi_1 = a[31:16] + b[31:16] + 1;  // carry=1\n"
            "assign sum = {carry_mid ? sum_hi_1 : sum_hi_0, sum_lo[15:0]};"
        ),
        applicability="Critical path contains adder/carry chain (ha, fa, COUT signals in timing report)",
        expected_improvement="30-50% reduction in adder path delay for 32-bit operations",
        risk="Increases area by ~50% for the adder; only worthwhile if adder is on critical path",
        tags=["carry", "adder", "arithmetic", "datapath"],
        path_features=["carry_chain", "ha_cell", "fa_cell", "COUT_signal", "adder_tree"],
    ),
    OptimizationPattern(
        id="builtin_register_replication",
        title="Register Replication for High Fanout",
        category="rtl_optimization",
        subcategory="fanout",
        description="Duplicate high-fanout registers to reduce load and improve timing.",
        technique=(
            "When a register drives >16 loads (ASIC) or >64 loads (FPGA), "
            "replicate it into N copies, each driving a subset of loads. "
            "Synthesis tools can do this with set_max_fanout, but explicit "
            "replication in RTL gives more control. Use (* dont_touch *) "
            "attribute to prevent optimization from merging them back."
        ),
        code_before=(
            "// Single register driving 100+ loads\n"
            "always_ff @(posedge clk) enable_q <= enable_d;\n"
            "// enable_q fans out to 100 consumers"
        ),
        code_after=(
            "// Replicated registers, split fanout\n"
            "(* dont_touch = \"true\" *) reg enable_q_a, enable_q_b, enable_q_c;\n"
            "always_ff @(posedge clk) begin\n"
            "    enable_q_a <= enable_d;  // drives consumers 0-33\n"
            "    enable_q_b <= enable_d;  // drives consumers 34-66\n"
            "    enable_q_c <= enable_d;  // drives consumers 67-99\n"
            "end"
        ),
        applicability="Timing report shows high-fanout net on critical path; net fanout >16",
        expected_improvement="Reduces net delay by 2-5x depending on fanout reduction",
        risk="Minimal — functionally equivalent, slight area increase",
        tags=["fanout", "replication", "buffering"],
        path_features=["high_fanout", "buffer_chain", "large_net_delay"],
    ),
    OptimizationPattern(
        id="builtin_mux_flatten",
        title="MUX Tree Flattening / Binary Encoding",
        category="rtl_optimization",
        subcategory="mux_optimization",
        description="Replace deep priority-encoded MUX chains with flat parallel decode.",
        technique=(
            "Deep if-else chains synthesize to priority MUX trees with O(N) depth. "
            "Replace with case statements (parallel MUX) or one-hot decode for O(log N) depth. "
            "For address decoding, use a registered lookup table."
        ),
        code_before=(
            "// Priority chain — O(N) depth\n"
            "always_comb begin\n"
            "    if (sel == 4'd0) out = in0;\n"
            "    else if (sel == 4'd1) out = in1;\n"
            "    else if (sel == 4'd2) out = in2;\n"
            "    // ... 16 levels deep\n"
            "end"
        ),
        code_after=(
            "// Parallel decode — O(log N) depth\n"
            "always_comb begin\n"
            "    case (sel)\n"
            "        4'd0: out = in0;\n"
            "        4'd1: out = in1;\n"
            "        4'd2: out = in2;\n"
            "        // ... all in parallel\n"
            "        default: out = '0;\n"
            "    endcase\n"
            "end"
        ),
        applicability="Critical path contains mux2/mux4 chains or deep if-else priority encoding",
        expected_improvement="Reduce MUX depth from O(N) to O(log N)",
        risk="Low — case and if-else are functionally equivalent when mutually exclusive",
        tags=["mux", "decode", "priority", "case"],
        path_features=["mux_chain", "mux2_cell", "mux4_cell", "priority_encode"],
    ),
    OptimizationPattern(
        id="builtin_precompute",
        title="Pre-computation / Speculation",
        category="rtl_optimization",
        subcategory="precomputation",
        description="Move invariant or slowly-changing computations to earlier pipeline stages.",
        technique=(
            "If a value on the critical path depends on signals that are stable for "
            "multiple cycles (e.g., FSM state, config registers), pre-compute it in "
            "the cycle before it's needed and register the result. The critical path "
            "then just uses the pre-computed registered value."
        ),
        code_before=(
            "// Critical path: compute base_addr every cycle\n"
            "always_comb begin\n"
            "    base_addr = (channel_sel * STRIDE) + BASE_OFFSET;\n"
            "    effective_addr = base_addr + word_idx;\n"
            "end"
        ),
        code_after=(
            "// Pre-compute base_addr (only changes when channel_sel changes)\n"
            "always_ff @(posedge clk)\n"
            "    if (channel_sel != channel_sel_prev)\n"
            "        base_addr_q <= (channel_sel * STRIDE) + BASE_OFFSET;\n"
            "\n"
            "always_comb begin\n"
            "    effective_addr = base_addr_q + word_idx; // shorter path\n"
            "end"
        ),
        applicability="Critical path includes computations on signals that change infrequently",
        expected_improvement="Removes the slow computation from the critical path entirely",
        risk="Adds 1-cycle latency for the pre-computed value; need to handle initial state",
        tags=["precompute", "speculation", "invariant", "registered"],
        path_features=["multiplier", "complex_arithmetic", "config_dependent"],
    ),
    OptimizationPattern(
        id="builtin_retiming",
        title="Retiming — Move Registers Across Logic",
        category="rtl_optimization",
        subcategory="retiming",
        description="Move existing registers forward or backward through combinational logic to balance path delays.",
        technique=(
            "Forward retiming: move registers from inputs to outputs of a logic block, "
            "shortening the output-side critical path at the cost of lengthening the input side. "
            "Backward retiming: the reverse. Synthesis tools can do this automatically with "
            "'optimize_registers' but explicit RTL retiming is more reliable."
        ),
        applicability="Two adjacent pipeline stages have very unequal path delays",
        expected_improvement="Balances pipeline stages, improving overall throughput",
        risk="Changes cycle-by-cycle behavior; must verify handshake protocols still work",
        tags=["retiming", "register_balance", "pipeline"],
        path_features=["unbalanced_stages", "short_setup_slack", "long_path_one_side"],
    ),
    # OpenROAD-specific PnR patterns
    OptimizationPattern(
        id="builtin_orfs_density",
        title="OpenROAD Placement Density Tuning",
        category="pnr_tuning",
        subcategory="placement",
        description="Adjust PLACE_DENSITY to trade area for timing.",
        technique=(
            "Lower PLACE_DENSITY (0.50-0.65): more whitespace, shorter wires, better timing. "
            "Higher PLACE_DENSITY (0.80-0.95): compact area but congested routing, worse timing. "
            "For timing-critical designs, start at 0.60 and increase only if area is acceptable. "
            "PLACE_DENSITY_LB_ADDON adds extra density headroom for the placer."
        ),
        applicability="Post-route timing shows large wire delays; congestion-driven timing issues",
        expected_improvement="0.1-0.5ns improvement by reducing wire delays",
        tags=["placement", "density", "openroad", "pnr"],
        path_features=["wire_delay_dominant", "congestion", "long_wire"],
    ),
    OptimizationPattern(
        id="builtin_orfs_cts",
        title="OpenROAD CTS Buffer Tuning",
        category="pnr_tuning",
        subcategory="cts",
        description="Tune clock tree synthesis for better skew/insertion delay.",
        technique=(
            "CTS_BUF_DISTANCE: smaller = more buffers, better skew but more area. "
            "CTS_CLUSTER_SIZE/DIAMETER: affects clustering of sinks. "
            "For sky130hd: good starting point is CTS_BUF_DISTANCE=60-100. "
            "If clock uncertainty is eating into timing margin, tighten CTS."
        ),
        applicability="Clock uncertainty is large relative to path slack",
        expected_improvement="0.05-0.2ns from reduced clock skew",
        tags=["cts", "clock_tree", "skew", "openroad"],
        path_features=["clock_skew", "insertion_delay", "uncertainty"],
    ),
    OptimizationPattern(
        id="builtin_orfs_slack_margin",
        title="OpenROAD Setup/Hold Slack Margin",
        category="pnr_tuning",
        subcategory="margin",
        description="Add slack margin to give the optimizer more room.",
        technique=(
            "SETUP_SLACK_MARGIN: extra margin the resizer targets beyond zero slack. "
            "0.1-0.3ns forces the resizer to work harder, choosing faster cells. "
            "HOLD_SLACK_MARGIN: prevents hold violations from timing repair. "
            "TNS_END_PERCENT=100 ensures all violating paths are fixed, not just worst."
        ),
        applicability="Design is close to meeting timing but has scattered small violations",
        expected_improvement="0.05-0.15ns from more aggressive cell sizing",
        tags=["margin", "slack", "resizer", "openroad"],
        path_features=["small_violation", "scattered_tns", "near_closure"],
    ),
    OptimizationPattern(
        id="builtin_orfs_fanout",
        title="OpenROAD MAX_FANOUT Constraint",
        category="pnr_tuning",
        subcategory="synthesis",
        description="Limit maximum fanout during synthesis to reduce net delays.",
        technique=(
            "MAX_FANOUT=16 for ASIC (sky130). Forces the synthesizer to automatically "
            "insert buffers to limit fanout. Lower values (8-12) for timing-critical designs. "
            "Combine with register replication in RTL for high-fanout control signals."
        ),
        applicability="High-fanout nets visible in timing report (buffer chains, large net delays)",
        expected_improvement="0.1-0.3ns per high-fanout net on critical path",
        tags=["fanout", "synthesis", "buffering", "openroad"],
        path_features=["high_fanout", "buffer_chain", "net_delay"],
    ),
    # ── NEW: Patterns from timing closure research ──────────────────
    OptimizationPattern(
        id="builtin_buffer_insert_gate_size",
        title="Buffer Insertion & Gate Sizing",
        category="timing_closure",
        subcategory="physical_design",
        description="Insert buffers on long wires and upsize cells on critical paths to increase drive strength.",
        technique=(
            "For high-fanout nets: insert a buffer tree (balanced H-tree) to isolate loads. "
            "For long wires: add repeater buffers every ~500um to reduce RC delay. "
            "For weak drivers: upsize the cell (e.g., sky130_fd_sc_hd__buf_1 → buf_8) to "
            "increase drive strength. OpenROAD's resizer does this automatically, but you "
            "can force it with set_max_fanout and repair_timing commands. "
            "In RTL, duplicate registers to lower fanout explicitly."
        ),
        code_before="// High-fanout signal, long wire delay in timing report\nassign data_bus_valid = master_valid;  // fans out to 80 consumers",
        code_after=(
            "// Explicitly buffer — replicate the register\n"
            "(* dont_touch = \"true\" *) reg valid_buf_a, valid_buf_b;\n"
            "always_ff @(posedge clk) begin\n"
            "    valid_buf_a <= master_valid;  // drives group A\n"
            "    valid_buf_b <= master_valid;  // drives group B\n"
            "end"
        ),
        applicability="Post-route timing shows buffer chains or large net delays on critical path",
        expected_improvement="0.2-0.8ns from reduced wire/net delay",
        risk="Slight area increase; no functional change",
        tags=["buffer", "sizing", "drive_strength", "wire_delay", "fanout"],
        path_features=["buffer_chain", "high_fanout", "large_net_delay", "wire_delay_dominant"],
    ),
    OptimizationPattern(
        id="builtin_floorplan_critical",
        title="Critical Logic Floorplan Grouping",
        category="pnr_tuning",
        subcategory="floorplanning",
        description="Group timing-critical modules physically close to minimize interconnect delay.",
        technique=(
            "In OpenROAD: use create_region/create_group to constrain related modules to "
            "the same area. For ORFS: set MACRO_PLACEMENT_HALO, adjust DIE_AREA to give "
            "critical blocks room. Manual floorplanning via .def or TCL: "
            "create_region -name critical_zone -rect {x1 y1 x2 y2}; "
            "assign_region critical_zone {inst1 inst2}. "
            "Also reduce PLACE_DENSITY in the critical zone."
        ),
        applicability="Post-route critical path has long wires between modules in different chip regions",
        expected_improvement="0.3-1.0ns from shorter interconnect",
        risk="May increase congestion locally; iterate on region sizing",
        tags=["floorplan", "placement", "region", "proximity", "openroad"],
        path_features=["wire_delay_dominant", "cross_module_path", "long_wire"],
    ),
    OptimizationPattern(
        id="builtin_clock_gating",
        title="Clock Gating for Power & Timing",
        category="rtl_optimization",
        subcategory="clock",
        description="Gate clocks to unused blocks to reduce dynamic power and CTS load.",
        technique=(
            "Replace enable-gated register banks with integrated clock gating (ICG) cells: "
            "instead of 'if (en) q <= d', use a latch-based clock gate that AND's the "
            "enable with the clock. This reduces CTS load (fewer sinks to balance) "
            "and can improve timing by reducing clock insertion delay. "
            "Synthesis tools infer ICG automatically from gated FF patterns."
        ),
        code_before=(
            "// Enable-gated — every FF has a mux\n"
            "always_ff @(posedge clk)\n"
            "    if (en) data_q <= data_d;"
        ),
        code_after=(
            "// Clock-gated — single gate for entire bank\n"
            "wire gated_clk;\n"
            "sky130_fd_sc_hd__dlclkp_1 cg (.CLK(clk), .GATE(en), .GCLK(gated_clk));\n"
            "always_ff @(posedge gated_clk)\n"
            "    data_q <= data_d;"
        ),
        applicability="Large register banks with common enable; high CTS insertion delay",
        expected_improvement="Reduces CTS load, can improve clock uncertainty by 0.05-0.1ns",
        risk="Must ensure enable is stable before clock edge (latch requirement)",
        tags=["clock_gating", "icg", "power", "cts"],
        path_features=["clock_skew", "high_cts_load", "enable_gated_registers"],
    ),
    OptimizationPattern(
        id="builtin_false_multicycle_path",
        title="SDC False Path & Multicycle Exceptions",
        category="constraint",
        subcategory="sdc_exceptions",
        description="Mark non-functional or slow paths to remove them from timing analysis.",
        technique=(
            "False paths: set_false_path -from [get_clocks clkA] -to [get_clocks clkB] "
            "for asynchronous domain crossings with proper synchronizers. "
            "Multicycle paths: set_multicycle_path 2 -from reg_slow -to reg_fast "
            "for data that intentionally takes N cycles. "
            "This tells the STA tool to ignore or relax these paths, "
            "letting it focus optimization effort on real critical paths."
        ),
        applicability="STA reports false critical paths through CDC or deliberately slow logic",
        expected_improvement="Removes phantom violations; frees optimizer for real paths",
        risk="Must be 100% correct — wrong exceptions mask real bugs",
        tags=["sdc", "false_path", "multicycle", "constraint", "exception"],
        path_features=["cdc_crossing", "async_reset", "slow_config_path"],
    ),
    OptimizationPattern(
        id="builtin_overconstrain",
        title="Over-constraining for Timing Margin",
        category="constraint",
        subcategory="sdc_strategy",
        description="Set a tighter clock target during synthesis to force aggressive optimization.",
        technique=(
            "Target 10-20% tighter clock period during synthesis than the actual requirement. "
            "E.g., if target is 5ns, synthesize for 4.0-4.5ns. This forces the synthesis tool "
            "to choose faster cells, reduce logic depth, and optimize harder. "
            "After PnR, restore the real constraint for final signoff STA. "
            "In ORFS: use a separate constraint.sdc for synthesis vs PnR."
        ),
        applicability="Design consistently misses timing by small margin after PnR",
        expected_improvement="Builds 0.3-0.8ns of margin that absorbs PnR wire delay",
        risk="Over-aggressive targets cause synthesis to give up or inflate area",
        tags=["overconstrain", "margin", "synthesis", "sdc"],
        path_features=["near_closure", "small_violation", "consistent_miss"],
    ),
    OptimizationPattern(
        id="builtin_eco_fix",
        title="Engineering Change Order (ECO) Fix",
        category="timing_closure",
        subcategory="eco",
        description="Make localized netlist/routing changes to fix late-stage violations without full recompile.",
        technique=(
            "ECO flow: identify the violating path → swap cells to faster variants → "
            "add/remove buffers → re-route only affected nets. "
            "In OpenROAD: repair_timing -setup/-hold, resize, buffer_ports. "
            "For manual ECO: report_checks -path_delay max → identify the weakest cell → "
            "swap_cell inst sky130_fd_sc_hd__buf_8. "
            "ECO avoids disrupting converged placement/routing for the rest of the design."
        ),
        applicability="Post-route timing has a few remaining violations; full re-run is too expensive",
        expected_improvement="Fixes individual paths by 0.1-0.5ns without touching other paths",
        risk="May introduce hold violations on affected paths; run incremental timing check",
        tags=["eco", "incremental", "repair", "cell_swap", "buffer"],
        path_features=["near_closure", "few_violations", "late_stage"],
    ),
    OptimizationPattern(
        id="builtin_congestion_aware",
        title="Congestion-Aware Placement & Routing",
        category="pnr_tuning",
        subcategory="routing",
        description="Reduce routing congestion that forces detour wires and inflates delays.",
        technique=(
            "In OpenROAD: PLACE_DENSITY < 0.70 for timing-critical designs. "
            "Use set_routing_layers to restrict routing to lower-resistance metal layers. "
            "GLOBAL_ROUTING_LAYER_ADJUSTMENT 0.5 to leave headroom. "
            "If congestion is localized: add placement blockages or reduce macro density "
            "in the congested area. Monitor via report_congestion."
        ),
        applicability="Routing congestion visible in logs; many DRC violations; wire detours on critical path",
        expected_improvement="0.2-0.5ns from shorter, more direct routes",
        risk="Lower density = larger die area; may need die_area resize",
        tags=["congestion", "routing", "placement", "density", "openroad"],
        path_features=["wire_delay_dominant", "congestion", "drc_violations", "detour_routing"],
    ),
    OptimizationPattern(
        id="builtin_mmmc",
        title="Multi-Mode Multi-Corner (MMMC) Analysis",
        category="timing_closure",
        subcategory="signoff",
        description="Verify timing across PVT corners to ensure robust silicon.",
        technique=(
            "Run STA at multiple corners: slow-slow (worst setup), fast-fast (worst hold), "
            "typical-typical (nominal). In OpenROAD: use multiple liberty files in config. "
            "For sky130hd: sky130_fd_sc_hd__ss_100C_1v60 (slow), sky130_fd_sc_hd__ff_n40C_1v95 (fast). "
            "Fix setup at slow corner first, then hold at fast corner. "
            "OCV derating: set_timing_derate -early 0.95 -late 1.05."
        ),
        applicability="Tapeout-ready design; need signoff across all PVT corners",
        expected_improvement="Ensures no corner has violations; prevents silicon failure",
        risk="Multi-corner analysis is expensive; may reveal new critical paths",
        tags=["mmmc", "pvt", "corner", "signoff", "ocv", "derate"],
        path_features=["tapeout_ready", "multi_corner", "signoff"],
    ),
]


# ── Scraper ─────────────────────────────────────────────────────────

class VLSIKnowledgeScraper:
    """Scrapes and parses VLSI optimization knowledge from the web."""

    def __init__(self, cache_dir: Path = None):
        self.cache_dir = Path(cache_dir) if cache_dir else Path("gli_flow_runs/.knowledge_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.patterns: list[OptimizationPattern] = list(BUILTIN_PATTERNS)

    def _cache_path(self, url: str) -> Path:
        h = hashlib.md5(url.encode()).hexdigest()
        return self.cache_dir / f"{h}.html"

    def _fetch(self, url: str, force: bool = False) -> str:
        """Fetch a URL with caching."""
        cache = self._cache_path(url)
        if cache.exists() and not force:
            return cache.read_text(errors='replace')

        try:
            headers = {"User-Agent": "GLI-FLOW VLSI Optimizer/2.0 (research)"}
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            text = resp.text
            cache.write_text(text)
            return text
        except Exception as e:
            logger.warning(f"Failed to fetch {url}: {e}")
            return ""

    def _extract_text_blocks(self, html: str) -> list[str]:
        """Extract meaningful text blocks from HTML."""
        soup = BeautifulSoup(html, 'html.parser')
        # Remove script/style
        for tag in soup(['script', 'style', 'nav', 'footer', 'header']):
            tag.decompose()

        blocks = []
        for el in soup.find_all(['p', 'li', 'td', 'pre', 'code', 'h2', 'h3', 'h4']):
            text = el.get_text(strip=True)
            if len(text) > 30:
                blocks.append(text)
        return blocks

    def _parse_optimization_patterns(self, blocks: list[str], source_url: str, source_name: str, category: str) -> list[OptimizationPattern]:
        """Parse text blocks into optimization patterns using heuristics."""
        patterns = []

        # Keywords that indicate optimization techniques
        technique_keywords = {
            "pipelining": ["pipeline", "pipelined", "pipeline stage", "pipeline register"],
            "retiming": ["retiming", "retime", "register balancing"],
            "fanout": ["fanout", "fan-out", "buffer tree", "buffer insertion", "register replication"],
            "carry_optimization": ["carry", "carry-select", "carry-lookahead", "carry chain", "adder"],
            "mux_optimization": ["mux", "multiplexer", "decoder", "priority encoder", "one-hot"],
            "memory": ["bram", "sram", "memory inference", "block ram", "register file"],
            "clock": ["clock tree", "cts", "clock skew", "clock buffer", "clock gating"],
            "placement": ["placement", "density", "utilization", "floorplan", "core area"],
            "routing": ["routing", "congestion", "wire delay", "net delay", "detour"],
            "sizing": ["cell sizing", "gate sizing", "upsizing", "downsizing", "swap"],
            "constraint": ["sdc", "constraint", "clock period", "uncertainty", "margin", "slack"],
        }

        current_title = ""
        current_text = []

        for block in blocks:
            # Detect section headers
            if len(block) < 100 and any(kw in block.lower() for kwlist in technique_keywords.values() for kw in kwlist):
                # Save previous if we have content
                if current_title and current_text:
                    # Determine subcategory
                    full_text = ' '.join(current_text).lower()
                    subcat = "general"
                    for sc, kws in technique_keywords.items():
                        if any(kw in full_text for kw in kws):
                            subcat = sc
                            break

                    pat = OptimizationPattern(
                        id=hashlib.md5(f"{source_url}:{current_title}".encode()).hexdigest()[:12],
                        title=current_title,
                        source_url=source_url,
                        source_name=source_name,
                        category=category,
                        subcategory=subcat,
                        description=' '.join(current_text[:3]),
                        technique=' '.join(current_text),
                        tags=[subcat],
                    )
                    patterns.append(pat)

                current_title = block
                current_text = []
            else:
                current_text.append(block)

        # Don't forget the last section
        if current_title and current_text:
            full_text = ' '.join(current_text).lower()
            subcat = "general"
            for sc, kws in technique_keywords.items():
                if any(kw in full_text for kw in kws):
                    subcat = sc
                    break
            pat = OptimizationPattern(
                id=hashlib.md5(f"{source_url}:{current_title}".encode()).hexdigest()[:12],
                title=current_title,
                source_url=source_url,
                source_name=source_name,
                category=category,
                subcategory=subcat,
                description=' '.join(current_text[:3]),
                technique=' '.join(current_text),
                tags=[subcat],
            )
            patterns.append(pat)

        return patterns

    def scrape_all(self, force: bool = False) -> list[OptimizationPattern]:
        """Scrape all sources and return optimization patterns."""
        all_patterns = list(BUILTIN_PATTERNS)

        for source in SOURCES:
            url = source["url"]
            logger.info(f"Scraping: {source['name']} ({url})")
            html = self._fetch(url, force=force)
            if not html:
                continue

            blocks = self._extract_text_blocks(html)
            if blocks:
                patterns = self._parse_optimization_patterns(
                    blocks, url, source["name"], source["category"]
                )
                all_patterns.extend(patterns)
                logger.info(f"  Extracted {len(patterns)} patterns from {source['name']}")

            time.sleep(0.5)  # polite delay

        self.patterns = all_patterns
        self._save_patterns()
        return all_patterns

    def _save_patterns(self):
        """Save patterns to disk."""
        path = self.cache_dir / "patterns.json"
        data = [asdict(p) for p in self.patterns]
        path.write_text(json.dumps(data, indent=2))

    def load_patterns(self) -> list[OptimizationPattern]:
        """Load cached patterns or return builtins."""
        path = self.cache_dir / "patterns.json"
        if path.exists():
            try:
                data = json.loads(path.read_text())
                self.patterns = [OptimizationPattern(**d) for d in data]
                return self.patterns
            except Exception:
                pass
        return list(BUILTIN_PATTERNS)

    def get_patterns(self) -> list[OptimizationPattern]:
        """Get patterns (load from cache or scrape if needed)."""
        patterns = self.load_patterns()
        if len(patterns) <= len(BUILTIN_PATTERNS):
            # Only builtins — try to scrape
            try:
                patterns = self.scrape_all()
            except Exception as e:
                logger.warning(f"Scraping failed: {e}, using builtins only")
        return patterns

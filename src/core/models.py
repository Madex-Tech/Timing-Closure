"""
Core data models for the VLSI multi-agent system.

These define the shared language between all agents, runners, and evaluators.
Every component communicates through these types.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Netlist representation (the "common playground")
# ---------------------------------------------------------------------------

class CellType(Enum):
    """Standard cell functional categories."""
    COMBINATIONAL = "combinational"   # AND, OR, MUX, INV, BUF, etc.
    SEQUENTIAL = "sequential"         # DFF, latch
    CLOCK_BUFFER = "clock_buffer"     # CLKBUF, CLKINV
    MACRO = "macro"                   # SRAM, PLL, analog IP
    IO_PAD = "io_pad"                 # Input/output pads
    FILLER = "filler"                 # Filler/decap cells


@dataclass
class Pin:
    """A pin on a cell — the connection point for nets."""
    name: str
    direction: str          # "input", "output", "inout"
    clock: bool = False     # True if this is a clock pin
    net_id: str | None = None


@dataclass
class Cell:
    """A single cell (gate) in the netlist."""
    id: str                          # Unique instance name (e.g., "U1234")
    lib_cell: str                    # Library cell name (e.g., "AND2_X1")
    cell_type: CellType
    pins: dict[str, Pin] = field(default_factory=dict)

    # Physical properties from LEF (populated by parser)
    width_nm: float = 0.0
    height_nm: float = 0.0

    # Placement coordinates (populated DURING physical design, not before)
    x: float | None = None
    y: float | None = None
    orientation: str | None = None   # N, S, FN, FS, E, W, FE, FW

    @property
    def is_placed(self) -> bool:
        return self.x is not None and self.y is not None


@dataclass
class Net:
    """A net (hyperedge) connecting multiple cell pins."""
    id: str                          # Net name
    driver: tuple[str, str] | None = None    # (cell_id, pin_name) that drives this net
    sinks: list[tuple[str, str]] = field(default_factory=list)  # [(cell_id, pin_name), ...]

    is_clock: bool = False
    fanout: int = 0

    # Timing (populated by STA)
    slack_ps: float | None = None    # Worst slack in picoseconds

    @property
    def pin_count(self) -> int:
        return len(self.sinks) + (1 if self.driver else 0)


@dataclass
class TimingPath:
    """A single timing path from STA."""
    startpoint: str           # Cell/pin name
    endpoint: str             # Cell/pin name
    path_type: str            # "setup" or "hold"
    slack_ps: float           # Slack in picoseconds (negative = violation)
    path_delay_ps: float      # Total path delay
    clock_period_ps: float    # Clock period constraint
    cells_on_path: list[str] = field(default_factory=list)  # Cell IDs along the path

    @property
    def is_violating(self) -> bool:
        return self.slack_ps < 0

    @property
    def slack_ns(self) -> float:
        return self.slack_ps / 1000.0


@dataclass
class ClockDomain:
    """A clock domain grouping."""
    name: str
    period_ps: float
    source_pin: str
    cell_ids: list[str] = field(default_factory=list)  # Cells in this domain


@dataclass
class Netlist:
    """
    The complete netlist — the central data structure.

    This is the 'common playground' that all agents operate on.
    Before physical design: cells + nets + timing constraints (no coordinates).
    During physical design: coordinates get populated incrementally.
    """
    name: str
    cells: dict[str, Cell] = field(default_factory=dict)
    nets: dict[str, Net] = field(default_factory=dict)
    clock_domains: list[ClockDomain] = field(default_factory=list)
    timing_paths: list[TimingPath] = field(default_factory=list)

    # Design-level stats (populated by parser/analysis)
    total_cell_count: int = 0
    total_net_count: int = 0
    total_sequential_count: int = 0
    total_combinational_count: int = 0
    max_fanout: int = 0
    max_logic_depth: int = 0

    def get_critical_paths(self, n: int = 10) -> list[TimingPath]:
        """Return the N worst-slack timing paths."""
        return sorted(self.timing_paths, key=lambda p: p.slack_ps)[:n]

    def get_violating_paths(self) -> list[TimingPath]:
        """Return all paths with negative slack."""
        return [p for p in self.timing_paths if p.is_violating]

    def get_cells_by_type(self, cell_type: CellType) -> list[Cell]:
        """Return all cells of a given type."""
        return [c for c in self.cells.values() if c.cell_type == cell_type]


# ---------------------------------------------------------------------------
# Design Topology Card — the structured summary agents reason over
# ---------------------------------------------------------------------------

@dataclass
class DesignTopologyCard:
    """
    The intermediate representation between raw netlist and LLM reasoning.

    This is what agents actually read. Early on, populated by heuristic
    extractors from OpenROAD reports. Later, a GNN can replace/augment
    these features with learned structural embeddings.
    """
    design_name: str

    # Scale
    cell_count: int = 0
    net_count: int = 0
    sequential_count: int = 0
    macro_count: int = 0

    # Timing character
    clock_period_ps: float = 0.0
    critical_path_depth: int = 0          # Logic levels on worst path
    wns_ps: float = 0.0                   # Worst negative slack
    tns_ps: float = 0.0                   # Total negative slack
    violating_path_count: int = 0
    setup_violation_count: int = 0
    hold_violation_count: int = 0

    # Connectivity character
    avg_fanout: float = 0.0
    max_fanout: int = 0
    high_fanout_net_count: int = 0        # Nets with fanout > 32

    # Clock structure
    clock_domain_count: int = 0
    clock_domain_names: list[str] = field(default_factory=list)

    # Area estimates
    total_cell_area_um2: float = 0.0
    macro_area_um2: float = 0.0
    estimated_die_area_um2: float = 0.0   # At target utilization

    # Congestion estimates (populated after placement)
    estimated_congestion_score: float = 0.0  # 0.0 - 1.0
    congestion_hotspot_count: int = 0

    # Power estimates
    estimated_total_power_mw: float = 0.0
    estimated_leakage_power_mw: float = 0.0

    # GNN features (populated later when GNN is integrated)
    gnn_embeddings: list[float] | None = None

    def to_prompt_text(self) -> str:
        """Convert to text format for LLM consumption."""
        lines = [
            f"=== Design Topology Card: {self.design_name} ===",
            f"",
            f"SCALE: {self.cell_count:,} cells, {self.net_count:,} nets, "
            f"{self.sequential_count:,} sequential, {self.macro_count} macros",
            f"",
            f"TIMING:",
            f"  Clock period: {self.clock_period_ps:.0f} ps ({self.clock_period_ps/1000:.2f} ns)",
            f"  WNS: {self.wns_ps:.0f} ps | TNS: {self.tns_ps:.0f} ps",
            f"  Violating paths: {self.violating_path_count} "
            f"(setup: {self.setup_violation_count}, hold: {self.hold_violation_count})",
            f"  Critical path depth: {self.critical_path_depth} logic levels",
            f"",
            f"CONNECTIVITY:",
            f"  Avg fanout: {self.avg_fanout:.1f} | Max fanout: {self.max_fanout}",
            f"  High-fanout nets (>32): {self.high_fanout_net_count}",
            f"",
            f"CLOCKS: {self.clock_domain_count} domains: {', '.join(self.clock_domain_names)}",
            f"",
            f"AREA:",
            f"  Cell area: {self.total_cell_area_um2:.0f} um² | Macro area: {self.macro_area_um2:.0f} um²",
            f"  Estimated die: {self.estimated_die_area_um2:.0f} um²",
            f"",
            f"CONGESTION: score={self.estimated_congestion_score:.2f}, hotspots={self.congestion_hotspot_count}",
            f"POWER: total={self.estimated_total_power_mw:.2f} mW, leakage={self.estimated_leakage_power_mw:.3f} mW",
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Design configuration — what the agent produces as output
# ---------------------------------------------------------------------------

@dataclass
class DesignConfig:
    """
    A complete PnR configuration — the agent's 'action'.

    Each field maps to an ORFS variable. The agent proposes these,
    the runner executes them, the evaluator scores the result.
    """
    name: str                          # Human-readable strategy name
    strategy_description: str = ""     # LLM's rationale for this config

    # Floorplan
    core_utilization: float = 0.55     # CORE_UTILIZATION (0.0 - 1.0)
    core_aspect_ratio: float = 1.0     # CORE_ASPECT_RATIO
    core_margin_um: float = 2.0        # CORE_MARGIN in micrometers

    # Placement
    place_density: float = 0.70        # PLACE_DENSITY (0.0 - 1.0)
    place_density_lb_addon: float = 0.05  # Lower bound addon

    # CTS
    cts_buf_distance: int = 100        # CTS_BUF_DISTANCE
    cts_cluster_size: int = 30         # CTS_CLUSTER_SIZE
    cts_cluster_diameter: int = 100    # CTS_CLUSTER_DIAMETER

    # Routing
    min_routing_layer: str = "met1"    # MIN_ROUTING_LAYER
    max_routing_layer: str = "met5"    # MAX_ROUTING_LAYER
    routing_layer_adjustment: float = 0.5  # GRT_LAYER_ADJUSTMENTS

    # Timing
    clock_period_ps: float = 5000.0    # SDC clock period
    setup_slack_margin: float = 0.0    # SETUP_SLACK_MARGIN
    hold_slack_margin: float = 0.0     # HOLD_SLACK_MARGIN

    # Additional ORFS overrides (catch-all for params not explicitly modeled)
    extra_params: dict[str, Any] = field(default_factory=dict)

    def to_orfs_env(self) -> dict[str, str]:
        """Convert to ORFS environment variable dict."""
        env = {
            "CORE_UTILIZATION": str(int(self.core_utilization * 100)),
            "CORE_ASPECT_RATIO": str(self.core_aspect_ratio),
            "CORE_MARGIN": str(int(self.core_margin_um)),
            "PLACE_DENSITY": str(self.place_density),
            "PLACE_DENSITY_LB_ADDON": str(self.place_density_lb_addon),
            "CTS_BUF_DISTANCE": str(self.cts_buf_distance),
            "CTS_CLUSTER_SIZE": str(self.cts_cluster_size),
            "CTS_CLUSTER_DIAMETER": str(self.cts_cluster_diameter),
            "MIN_ROUTING_LAYER": self.min_routing_layer,
            "MAX_ROUTING_LAYER": self.max_routing_layer,
            "GRT_LAYER_ADJUSTMENTS": str(self.routing_layer_adjustment),
            "SETUP_SLACK_MARGIN": str(self.setup_slack_margin),
            "HOLD_SLACK_MARGIN": str(self.hold_slack_margin),
        }
        env.update({k: str(v) for k, v in self.extra_params.items()})
        return env


# ---------------------------------------------------------------------------
# Design result — what comes back from a PnR run
# ---------------------------------------------------------------------------

class RunStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"


@dataclass
class TimingResult:
    """Timing metrics from STA."""
    wns_ps: float = 0.0           # Worst negative slack (setup)
    tns_ps: float = 0.0           # Total negative slack (setup)
    whs_ps: float = 0.0           # Worst hold slack
    ths_ps: float = 0.0           # Total hold slack
    setup_violations: int = 0
    hold_violations: int = 0
    critical_paths: list[TimingPath] = field(default_factory=list)

    @property
    def is_timing_clean(self) -> bool:
        return self.wns_ps >= 0 and self.whs_ps >= 0


@dataclass
class PowerResult:
    """Power metrics."""
    total_power_mw: float = 0.0
    dynamic_power_mw: float = 0.0
    leakage_power_mw: float = 0.0
    clock_power_mw: float = 0.0
    clock_power_pct: float = 0.0   # Clock network % of total


@dataclass
class AreaResult:
    """Area metrics."""
    die_area_um2: float = 0.0
    core_area_um2: float = 0.0
    cell_area_um2: float = 0.0
    utilization: float = 0.0       # Actual utilization
    macro_area_um2: float = 0.0


@dataclass
class RoutingResult:
    """Routing quality metrics."""
    drc_violations: int = 0
    antenna_violations: int = 0
    wire_length_um: float = 0.0
    via_count: int = 0
    congestion_score: float = 0.0  # 0.0 - 1.0
    overflow_count: int = 0        # Routing overflows


@dataclass
class DesignResult:
    """
    Complete result from a single PnR run.

    This is what goes into the evaluation matrix. Each run produces one
    of these, and the optimizer compares across all runs.
    """
    run_id: str
    config: DesignConfig
    status: RunStatus = RunStatus.PENDING

    timing: TimingResult = field(default_factory=TimingResult)
    power: PowerResult = field(default_factory=PowerResult)
    area: AreaResult = field(default_factory=AreaResult)
    routing: RoutingResult = field(default_factory=RoutingResult)

    runtime_seconds: float = 0.0
    log_path: Path | None = None
    def_path: Path | None = None     # Final DEF file

    # Stage-by-stage timing trajectory
    timing_trajectory: dict[str, float] = field(default_factory=dict)
    # e.g., {"post_placement": -150.0, "post_cts": -80.0, "post_route": -45.0}

    error_message: str | None = None

    def to_metrics_dict(self) -> dict[str, float]:
        """Flat dict of all metrics for the evaluation matrix."""
        return {
            "wns_ps": self.timing.wns_ps,
            "tns_ps": self.timing.tns_ps,
            "whs_ps": self.timing.whs_ps,
            "setup_violations": self.timing.setup_violations,
            "hold_violations": self.timing.hold_violations,
            "total_power_mw": self.power.total_power_mw,
            "leakage_power_mw": self.power.leakage_power_mw,
            "clock_power_pct": self.power.clock_power_pct,
            "die_area_um2": self.area.die_area_um2,
            "utilization": self.area.utilization,
            "drc_violations": self.routing.drc_violations,
            "wire_length_um": self.routing.wire_length_um,
            "congestion_score": self.routing.congestion_score,
            "runtime_seconds": self.runtime_seconds,
        }


# ---------------------------------------------------------------------------
# Agent message protocol
# ---------------------------------------------------------------------------

class MessageType(Enum):
    """Types of messages passed between agents."""
    DESIGN_TOPOLOGY = "design_topology"     # Topology card for a design
    CONFIG_PROPOSAL = "config_proposal"     # Agent proposes a design config
    RUN_RESULT = "run_result"               # Result from a PnR run
    EVAL_MATRIX = "eval_matrix"             # Evaluation matrix across runs
    REVIEW_REPORT = "review_report"         # Holistic review findings
    OPTIMIZATION_REQUEST = "optimization_request"
    ESCALATION = "escalation"               # Agent escalates issue upstream


@dataclass
class AgentMessage:
    """A message passed between agents in the pipeline."""
    msg_type: MessageType
    sender: str              # Agent name
    receiver: str            # Target agent or "broadcast"
    payload: Any = None      # The actual data (typed by msg_type)
    iteration: int = 0       # Which optimization iteration
    timestamp: str = ""      # ISO timestamp

"""
Critical Path Classifier
Maps critical path features → optimization strategy using a trained model.
Starts with rule-based classification, learns from actual PnR results over time.
"""

import json
import logging
import pickle
import re
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


# ── Strategy definitions ────────────────────────────────────────────

STRATEGIES = {
    "pipeline_insert": {
        "name": "Pipeline Register Insertion",
        "description": "Break the critical path by inserting a register stage at the midpoint",
        "best_for": "Long combinational chains, deep logic (>20 levels), path delay > 70% of period",
        "risk": "Adds 1 cycle latency",
    },
    "carry_optimize": {
        "name": "Carry Chain Optimization",
        "description": "Replace ripple-carry with carry-select/lookahead for arithmetic paths",
        "best_for": "Adder-heavy paths with ha/fa cells, COUT signals in timing report",
        "risk": "Area increase ~50% for affected adders",
    },
    "mux_flatten": {
        "name": "MUX Tree Flattening",
        "description": "Replace priority-encoded MUX chains with parallel decode",
        "best_for": "Deep mux2/mux4 chains, priority-encoded if-else logic",
        "risk": "Low — functionally equivalent",
    },
    "register_replicate": {
        "name": "Register Replication",
        "description": "Duplicate high-fanout registers to reduce net delay",
        "best_for": "Buffer chains on critical path, high-fanout nets, large net delays",
        "risk": "Minimal area increase",
    },
    "precompute": {
        "name": "Pre-computation / Speculation",
        "description": "Move slow computations to earlier cycles, use registered result",
        "best_for": "Complex arithmetic on slowly-changing signals (FSM state, config)",
        "risk": "Adds latency for pre-computed values",
    },
    "retiming": {
        "name": "Retiming",
        "description": "Move registers across logic to balance pipeline stage delays",
        "best_for": "Unbalanced adjacent pipeline stages",
        "risk": "Changes cycle-by-cycle behavior",
    },
    "pnr_tuning": {
        "name": "PnR Knob Tuning Only",
        "description": "No RTL change needed — tune placement density, CTS, margins",
        "best_for": "Small violations (<0.3ns), wire-delay-dominant paths",
        "risk": "None — constraint/config changes only",
    },
    "buffer_insert": {
        "name": "Buffer Insertion / Gate Sizing",
        "description": "Insert buffers on long wires or upsize cells for more drive strength",
        "best_for": "Wire-delay-dominant paths, high-fanout nets, buffer chains",
        "risk": "Slight area increase",
    },
    "floorplan_group": {
        "name": "Critical Floorplan Grouping",
        "description": "Constrain timing-critical modules to same physical region",
        "best_for": "Cross-module paths with large wire delays",
        "risk": "Local congestion increase",
    },
    "constraint_fix": {
        "name": "SDC Constraint Fix (false/multicycle path)",
        "description": "Add timing exceptions for non-functional or multi-cycle paths",
        "best_for": "CDC crossings, config paths, reset paths flagged as critical",
        "risk": "Must be correct — wrong exceptions mask real bugs",
    },
    "overconstrain": {
        "name": "Over-constrain Synthesis",
        "description": "Tighten synthesis clock target to force aggressive optimization",
        "best_for": "Consistent small misses after PnR; need more timing margin",
        "risk": "Too aggressive causes synthesis to give up or inflate area",
    },
}


# ── Feature extraction ──────────────────────────────────────────────

@dataclass
class PathFeatures:
    """Numeric features extracted from a timing report for classification."""
    # ── Structural features (from netlist/timing report) ──────────
    logic_depth: int = 0
    path_delay_ns: float = 0.0
    slack_ns: float = 0.0
    clock_period_ns: float = 0.0
    slack_ratio: float = 0.0        # slack / clock_period
    num_carry_cells: int = 0        # ha, fa cells
    num_mux_cells: int = 0          # mux2, mux4 cells
    num_buffer_cells: int = 0       # buf, clkbuf cells
    num_logic_cells: int = 0        # nand, nor, inv, etc.
    num_xor_cells: int = 0          # xor, xnor cells
    max_cell_delay_ns: float = 0.0  # single largest cell delay
    wire_delay_fraction: float = 0.0  # estimated wire delay / total delay
    is_io_path: bool = False        # input → output path
    is_reg2reg: bool = False        # FF → FF path
    is_reg2out: bool = False        # FF → output path
    # ── Spatial / physical features (from PnR reports) ────────────
    total_net_delay_ns: float = 0.0   # sum of wire delays on path
    num_unique_modules: int = 0       # modules traversed (cross-module = long wires)
    fanout_max: int = 0               # highest fanout on any net in path
    clock_uncertainty_ns: float = 0.0 # clock uncertainty (skew + jitter)
    has_clock_gating: bool = False    # ICG cell on path
    num_dff_cells: int = 0            # flip-flops in the path

    def to_vector(self) -> np.ndarray:
        """Convert to feature vector for ML model."""
        return np.array([
            self.logic_depth,
            self.path_delay_ns,
            self.slack_ns,
            self.slack_ratio,
            self.num_carry_cells,
            self.num_mux_cells,
            self.num_buffer_cells,
            self.num_logic_cells,
            self.num_xor_cells,
            self.max_cell_delay_ns,
            self.wire_delay_fraction,
            float(self.is_io_path),
            float(self.is_reg2reg),
            float(self.is_reg2out),
            self.total_net_delay_ns,
            self.num_unique_modules,
            self.fanout_max,
            self.clock_uncertainty_ns,
            float(self.has_clock_gating),
            self.num_dff_cells,
        ], dtype=np.float32)

    @staticmethod
    def feature_names() -> list[str]:
        return [
            "logic_depth", "path_delay_ns", "slack_ns", "slack_ratio",
            "num_carry", "num_mux", "num_buffer", "num_logic", "num_xor",
            "max_cell_delay", "wire_delay_frac", "is_io", "is_reg2reg", "is_reg2out",
            "total_net_delay", "num_modules", "fanout_max", "clock_uncertainty",
            "has_clock_gating", "num_dff",
        ]


def extract_path_features(timing_report: str, clock_period_ns: float = 20.0) -> PathFeatures:
    """Extract PathFeatures from an OpenROAD timing report."""
    f = PathFeatures(clock_period_ns=clock_period_ns)
    lines = timing_report.split('\n')

    prev_time = 0.0
    max_cell_delay = 0.0
    total_delay = 0.0

    modules_seen = set()
    net_delay_accum = 0.0
    max_fanout_seen = 0

    for line in lines:
        lower = line.lower()

        # Count cell types
        cell_m = re.search(r'\(sky130_fd_sc_hd__(\w+)', line)
        if cell_m:
            cell = cell_m.group(1)
            f.logic_depth += 1
            if cell.startswith(('ha_', 'fa_')):
                f.num_carry_cells += 1
            elif cell.startswith('mux'):
                f.num_mux_cells += 1
            elif cell.startswith(('buf_', 'clkbuf', 'clkdly', 'dlygate')):
                f.num_buffer_cells += 1
            elif cell.startswith(('xor', 'xnor')):
                f.num_xor_cells += 1
            elif cell.startswith(('dff', 'dfx', 'dfb', 'sdf', 'dlat', 'edf')):
                f.num_dff_cells += 1
            elif cell.startswith(('dlclk', 'sdlclk')):
                f.has_clock_gating = True
            else:
                f.num_logic_cells += 1

            # Track max single-cell delay
            time_m = re.match(r'\s+([\d.]+)\s+([\d.]+)', line)
            if time_m:
                delay = float(time_m.group(1))
                if delay > max_cell_delay:
                    max_cell_delay = delay

        # Track module names (instance hierarchy paths like "mod/submod/cell")
        inst_m = re.search(r'(\w+)/\w+/?\s', line)
        if inst_m:
            modules_seen.add(inst_m.group(1))

        # Extract net delay lines (OpenROAD format: "  0.12    3.45 ^ net_name")
        net_m = re.match(r'\s+([\d.]+)\s+([\d.]+)\s+[\^v]\s+\S+\s+\(net\)', line)
        if net_m:
            net_delay_accum += float(net_m.group(1))

        # Extract fanout from report
        fanout_m = re.search(r'fanout\s*[:=]\s*(\d+)', lower)
        if fanout_m:
            fo = int(fanout_m.group(1))
            if fo > max_fanout_seen:
                max_fanout_seen = fo

        # Extract slack
        slack_m = re.search(r'([-\d.]+)\s+slack\s+\((MET|VIOLATED)\)', line)
        if slack_m:
            f.slack_ns = float(slack_m.group(1))

        # Extract data arrival time
        if 'data arrival time' in lower:
            arr_m = re.search(r'([\d.]+)\s+data arrival', line)
            if arr_m:
                f.path_delay_ns = float(arr_m.group(1))

        # Extract clock uncertainty (formats: "-0.15 clock uncertainty" or "clock uncertainty -0.150")
        if 'uncertainty' in lower:
            unc_m = re.search(r'([-\d.]+)\s+clock uncertainty', line) or \
                    re.search(r'clock uncertainty\s+([-\d.]+)', line)
            if unc_m:
                f.clock_uncertainty_ns = abs(float(unc_m.group(1)))

        # Detect path type
        if 'input port' in lower and 'startpoint' in lower:
            f.is_io_path = True
        if 'output port' in lower and 'endpoint' in lower:
            f.is_reg2out = True
        if 'flip-flop' in lower and 'startpoint' in lower:
            f.is_reg2reg = True

    f.max_cell_delay_ns = max_cell_delay
    f.slack_ratio = f.slack_ns / clock_period_ns if clock_period_ns > 0 else 0
    f.total_net_delay_ns = net_delay_accum
    f.num_unique_modules = len(modules_seen)
    f.fanout_max = max_fanout_seen

    # Estimate wire delay fraction (buffers are usually wire-delay driven)
    if f.logic_depth > 0:
        f.wire_delay_fraction = f.num_buffer_cells / f.logic_depth

    return f


# ── Classifier ──────────────────────────────────────────────────────

class PathClassifier:
    """
    Classifies critical paths into optimization strategies.
    Starts rule-based, can be trained on actual results.
    """

    def __init__(self, cache_dir: Path = None):
        self.cache_dir = Path(cache_dir) if cache_dir else Path("gli_flow_runs/.knowledge_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.model = None  # sklearn model (trained later)
        self.training_data: list[dict] = []
        self._load_training_data()

    def _load_training_data(self):
        """Load accumulated training data from past runs."""
        path = self.cache_dir / "classifier_training.json"
        if path.exists():
            try:
                self.training_data = json.loads(path.read_text())
            except Exception:
                self.training_data = []

    def _save_training_data(self):
        """Save training data."""
        path = self.cache_dir / "classifier_training.json"
        path.write_text(json.dumps(self.training_data, indent=2))

    def add_training_example(self, features: PathFeatures, strategy: str, wns_improvement: float):
        """Record what strategy was used and how much it improved WNS."""
        example = {
            "features": features.to_vector().tolist(),
            "strategy": strategy,
            "wns_improvement": wns_improvement,
            "success": wns_improvement > 0,
        }
        self.training_data.append(example)
        self._save_training_data()

        # Re-train if we have enough data
        if len(self.training_data) >= 10:
            self._train()

    def _train(self):
        """Train the classifier on accumulated data."""
        if len(self.training_data) < 5:
            return

        try:
            from sklearn.ensemble import RandomForestClassifier

            # Only use successful examples for training
            good = [d for d in self.training_data if d["success"]]
            if len(good) < 3:
                return

            X = np.array([d["features"] for d in good])
            y = [d["strategy"] for d in good]

            self.model = RandomForestClassifier(
                n_estimators=50, max_depth=5, random_state=42
            )
            self.model.fit(X, y)

            # Save model
            model_path = self.cache_dir / "path_classifier.pkl"
            with open(model_path, 'wb') as f:
                pickle.dump(self.model, f)

            logger.info(f"Classifier trained on {len(good)} examples")
        except Exception as e:
            logger.warning(f"Classifier training failed: {e}")

    def classify(self, features: PathFeatures) -> list[tuple[str, float]]:
        """
        Classify a critical path → ranked list of (strategy, confidence).
        Uses trained model if available, falls back to rules.
        """
        # Try trained model first
        if self.model is not None:
            try:
                X = features.to_vector().reshape(1, -1)
                probs = self.model.predict_proba(X)[0]
                classes = self.model.classes_
                ranked = sorted(zip(classes, probs), key=lambda x: -x[1])
                return [(s, float(c)) for s, c in ranked if c > 0.05]
            except Exception:
                pass

        # Rule-based fallback
        scores = {}

        # Pipeline insertion: for deep logic
        if features.logic_depth > 20 or features.path_delay_ns > features.clock_period_ns * 1.2:
            scores["pipeline_insert"] = 0.9
        elif features.logic_depth > 12:
            scores["pipeline_insert"] = 0.5

        # Carry optimization: for adder-heavy paths
        if features.num_carry_cells >= 3:
            scores["carry_optimize"] = 0.85
        elif features.num_carry_cells >= 1:
            scores["carry_optimize"] = 0.4

        # MUX flattening
        if features.num_mux_cells >= 3:
            scores["mux_flatten"] = 0.8
        elif features.num_mux_cells >= 1:
            scores["mux_flatten"] = 0.3

        # Register replication / buffer insertion
        if features.num_buffer_cells >= 3 or features.wire_delay_fraction > 0.3:
            scores["register_replicate"] = 0.7
        if features.fanout_max > 16 or features.total_net_delay_ns > features.path_delay_ns * 0.4:
            scores["buffer_insert"] = 0.75

        # Pre-computation
        if features.num_xor_cells >= 2 and features.num_carry_cells >= 2:
            scores["precompute"] = 0.6

        # PnR tuning only (small violations)
        if features.slack_ns > -0.3 and features.slack_ns < 0:
            scores["pnr_tuning"] = 0.8

        # Retiming
        if features.slack_ratio < -0.1 and features.logic_depth > 8:
            scores["retiming"] = 0.4

        # Cross-module wire delay → floorplan grouping
        if features.num_unique_modules >= 3 and features.wire_delay_fraction > 0.25:
            scores["floorplan_group"] = 0.65

        # Over-constraining: consistent small misses
        if -0.5 < features.slack_ns < -0.1 and features.logic_depth < 15:
            scores["overconstrain"] = 0.5

        # Clock uncertainty eating into margin
        if features.clock_uncertainty_ns > 0.2 and features.slack_ns > -0.5:
            scores["pnr_tuning"] = max(scores.get("pnr_tuning", 0), 0.7)

        # Default: pipeline for large violations, pnr_tuning for small
        if not scores:
            if features.slack_ns < -0.5:
                scores["pipeline_insert"] = 0.5
            else:
                scores["pnr_tuning"] = 0.5

        ranked = sorted(scores.items(), key=lambda x: -x[1])
        return ranked

    def format_for_llm(self, features: PathFeatures) -> str:
        """Format classification results as LLM prompt context."""
        ranked = self.classify(features)
        if not ranked:
            return ""

        lines = [
            "ML CLASSIFIER — Recommended strategies for this critical path:",
            f"  Path: {features.logic_depth} stages, {features.path_delay_ns:.2f}ns delay, "
            f"{features.slack_ns:+.2f}ns slack",
            f"  Cells: {features.num_carry_cells} carry, {features.num_mux_cells} mux, "
            f"{features.num_buffer_cells} buffer, {features.num_xor_cells} xor, "
            f"{features.num_dff_cells} dff",
            f"  Physical: net_delay={features.total_net_delay_ns:.2f}ns, "
            f"modules={features.num_unique_modules}, fanout_max={features.fanout_max}, "
            f"clk_unc={features.clock_uncertainty_ns:.3f}ns",
            "",
        ]

        for strategy, confidence in ranked[:3]:
            info = STRATEGIES.get(strategy, {})
            lines.append(f"  → {info.get('name', strategy)} (confidence: {confidence:.0%})")
            lines.append(f"    {info.get('description', '')}")
            lines.append(f"    Best for: {info.get('best_for', '')}")
            lines.append("")

        return '\n'.join(lines)

"""
RTL-Level Feedback Module — suggests architectural changes when
timing cannot close at the physical design level.

Triggered when the closure loop exhausts PnR-level knobs and timing
is still negative. Analyzes the CCR diagnosis + closure history to
identify structural bottlenecks that require RTL modification.

Uses Gemini Flash (or AICredits proxy) for cost-effective analysis.
Falls back to deterministic heuristics when no LLM is available.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from src.seg.graph import SEGRun, NodeType
from src.ccr.resolver import CCRResult, CausalEdge
from src.ccr.failure_atlas import FailureAtlas
from src.core.llm_client import (
    LLMCaller, LLMEndpoint,
    AICREDITS_RTL, AICREDITS_GEMINI_FLASH, GEMINI_FLASH,
    create_llm_caller, create_best_available_caller, strip_markdown_fences,
)

logger = logging.getLogger(__name__)


RTL_FEEDBACK_SYSTEM_PROMPT = """You are an expert VLSI RTL architect analyzing timing closure failures.

The physical design closure loop has EXHAUSTED all PnR-level optimizations (placement density,
CTS tuning, fanout limiting, cell sizing, slack margin) but timing still cannot close.

You receive:
  1. The CCR (Constraint Causality Resolver) diagnosis — ranked root causes with scores
  2. Closure loop history — what was tried, how much it helped
  3. Critical path structure — logic depth, cell types, delay breakdown

Your job: identify which RTL-level changes would remove the structural bottleneck.

RULES:
  - Every suggestion must trace back to a specific CCR cause or critical path
  - Be specific: name the module, path, and transformation (not "optimize the design")
  - Rank suggestions by expected impact
  - Flag suggestions that change functionality vs pure micro-architectural changes
  - Consider: pipeline insertion, retiming, operator sharing, FSM re-encoding,
    carry-chain optimization, memory inference, clock domain changes

Respond in JSON:
{
    "diagnosis": "Why PnR-level optimization is insufficient (one paragraph)",
    "structural_bottlenecks": [
        {
            "module": "Module/hierarchy path",
            "issue": "What's structurally wrong",
            "ccr_cause_rank": 1,
            "logic_depth": 15,
            "critical_delay_ns": 3.5
        }
    ],
    "rtl_suggestions": [
        {
            "priority": 1,
            "module": "target module path",
            "transformation": "pipeline_insert | retime | operator_share | fsm_reencode | carry_opt | mem_infer | restructure | clock_domain",
            "description": "Specific change to make",
            "expected_improvement_ns": 1.5,
            "complexity": "low | medium | high",
            "changes_functionality": false,
            "implementation_hint": "Concrete RTL code guidance"
        }
    ],
    "alternative_approaches": [
        "Constraint relaxation options if RTL changes aren't feasible"
    ]
}
"""


@dataclass
class StructuralBottleneck:
    """A timing bottleneck that requires RTL changes."""
    module: str
    issue: str
    ccr_cause_rank: int = 0
    logic_depth: int = 0
    critical_delay_ns: float = 0.0


@dataclass
class RTLSuggestion:
    """A specific RTL modification suggestion."""
    priority: int
    module: str
    transformation: str  # pipeline_insert, retime, operator_share, etc.
    description: str
    expected_improvement_ns: float = 0.0
    complexity: str = "medium"  # low, medium, high
    changes_functionality: bool = False
    implementation_hint: str = ""


@dataclass
class RTLFeedbackResult:
    """Complete RTL feedback analysis."""
    diagnosis: str = ""
    bottlenecks: list[StructuralBottleneck] = field(default_factory=list)
    suggestions: list[RTLSuggestion] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)

    # Context
    final_wns_ns: float = 0.0
    iterations_exhausted: int = 0
    pnr_improvement_ns: float = 0.0

    # Which LLM produced this
    llm_used: str = "deterministic"

    def summary(self) -> str:
        lines = [
            "=" * 70,
            "  RTL-LEVEL FEEDBACK — Timing cannot close at PnR level",
            "=" * 70,
            f"  Final WNS: {self.final_wns_ns:.3f}ns after {self.iterations_exhausted} iterations",
            f"  PnR-level improvement achieved: {self.pnr_improvement_ns:+.3f}ns",
            f"  Remaining gap: {abs(self.final_wns_ns):.3f}ns needs RTL changes",
            "",
            f"  Diagnosis: {self.diagnosis}",
            "",
        ]

        if self.bottlenecks:
            lines.append("  Structural Bottlenecks:")
            for b in self.bottlenecks:
                lines.append(
                    f"    [{b.module}] {b.issue} "
                    f"(depth={b.logic_depth}, delay={b.critical_delay_ns:.2f}ns)"
                )
            lines.append("")

        if self.suggestions:
            lines.append("  RTL Suggestions (by priority):")
            for s in self.suggestions:
                flag = " [CHANGES BEHAVIOR]" if s.changes_functionality else ""
                lines.append(
                    f"    #{s.priority} [{s.complexity.upper()}] {s.transformation} "
                    f"in {s.module}{flag}"
                )
                lines.append(f"       {s.description}")
                lines.append(
                    f"       Expected: {s.expected_improvement_ns:+.2f}ns"
                )
                if s.implementation_hint:
                    lines.append(f"       Hint: {s.implementation_hint}")
            lines.append("")

        if self.alternatives:
            lines.append("  Alternative Approaches:")
            for a in self.alternatives:
                lines.append(f"    - {a}")

        lines.append("=" * 70)
        return "\n".join(lines)


class RTLFeedbackAnalyzer:
    """
    Analyzes timing closure failures and suggests RTL-level changes.

    Uses Gemini Flash by default (cheapest option for long-context analysis).
    Falls back to deterministic heuristics when no LLM is available.
    """

    def __init__(
        self,
        llm_call_fn: LLMCaller | None = None,
        endpoint: LLMEndpoint | None = None,
        auto_discover: bool = True,
    ):
        self._endpoint_info = "deterministic"

        if llm_call_fn:
            self._llm_call = llm_call_fn
            self._endpoint_info = "custom caller"
        elif endpoint:
            self._llm_call = create_llm_caller(endpoint)
            self._endpoint_info = f"{endpoint.provider}/{endpoint.model}"
        elif auto_discover:
            # Prefer Gemini Flash Lite via AICredits — cheapest for long context
            caller, ep = create_best_available_caller(
                preferred=[AICREDITS_RTL, AICREDITS_GEMINI_FLASH, GEMINI_FLASH]
            )
            self._llm_call = caller
            if ep:
                self._endpoint_info = f"{ep.provider}/{ep.model}"
        else:
            self._llm_call = None

        logger.info(f"[RTLFeedback] Using: {self._endpoint_info}")

    def analyze(
        self,
        final_seg: SEGRun,
        ccr_result: CCRResult | None,
        closure_history: list[dict[str, Any]],
        initial_wns_ns: float,
        final_wns_ns: float,
        iterations_used: int,
        atlas: FailureAtlas | None = None,
    ) -> RTLFeedbackResult:
        """
        Analyze why timing couldn't close and suggest RTL changes.

        Args:
            final_seg: The SEG from the last closure iteration
            ccr_result: Last CCR diagnosis (if available)
            closure_history: List of {iteration, wns_ns, changes_applied, top_cause}
            initial_wns_ns: WNS at the start of closure
            final_wns_ns: WNS at the end (still negative)
            iterations_used: How many iterations were run
            atlas: Failure Atlas with accumulated patterns
        """
        result = RTLFeedbackResult(
            final_wns_ns=final_wns_ns,
            iterations_exhausted=iterations_used,
            pnr_improvement_ns=final_wns_ns - initial_wns_ns,
            llm_used="deterministic",
        )

        # Build analysis context
        prompt = self._build_prompt(
            final_seg, ccr_result, closure_history,
            initial_wns_ns, final_wns_ns, iterations_used, atlas,
        )

        if self._llm_call:
            try:
                response = self._llm_call(RTL_FEEDBACK_SYSTEM_PROMPT, prompt)
                cleaned = strip_markdown_fences(response)
                raw = json.loads(cleaned)
                logger.info(
                    f"[RTLFeedback] LLM suggested "
                    f"{len(raw.get('rtl_suggestions', []))} RTL changes"
                )
                result.llm_used = self._endpoint_info
            except Exception as e:
                logger.warning(f"RTL feedback LLM failed: {e}, using heuristics")
                raw = self._deterministic_analysis(
                    final_seg, ccr_result, final_wns_ns
                )
                result.llm_used = "deterministic_fallback"
        else:
            raw = self._deterministic_analysis(
                final_seg, ccr_result, final_wns_ns
            )

        return self._parse_result(raw, result)

    def _build_prompt(
        self,
        seg: SEGRun,
        ccr_result: CCRResult | None,
        history: list[dict[str, Any]],
        initial_wns: float,
        final_wns: float,
        iterations: int,
        atlas: FailureAtlas | None,
    ) -> str:
        sections = [
            "=== TIMING CLOSURE FAILURE ANALYSIS ===",
            f"Design: {seg.design_name}",
            f"Initial WNS: {initial_wns:.3f}ns → Final WNS: {final_wns:.3f}ns",
            f"Improvement achieved: {final_wns - initial_wns:+.3f}ns over {iterations} iterations",
            f"Remaining gap: {abs(final_wns):.3f}ns",
            "",
        ]

        # Critical paths
        sections.append("=== CRITICAL PATHS ===")
        paths = seg.get_timing_paths()
        violating = [p for p in paths if p.properties.get("slack_ns", 0) < 0]
        for i, path in enumerate(sorted(
            violating, key=lambda p: p.properties.get("slack_ns", 0)
        )[:10]):
            props = path.properties
            sections.append(
                f"  Path {i+1}: slack={props.get('slack_ns', 0):.3f}ns "
                f"depth={props.get('logic_levels', '?')} "
                f"logic={props.get('logic_delay_ns', 0):.2f}ns "
                f"route={props.get('route_delay_ns', 0):.2f}ns "
                f"({props.get('logic_pct', 0):.0f}%/{props.get('route_pct', 0):.0f}%) "
                f"start={props.get('startpoint', '?')} end={props.get('endpoint', '?')}"
            )
        sections.append("")

        # CCR diagnosis
        if ccr_result:
            sections.append("=== CCR DIAGNOSIS (last iteration) ===")
            sections.append(ccr_result.to_diagnosis_text())
            sections.append("")

        # Closure history
        sections.append("=== CLOSURE LOOP HISTORY ===")
        for rec in history[-10:]:  # Last 10 iterations
            sections.append(
                f"  iter {rec.get('iteration', '?')}: "
                f"WNS={rec.get('wns_ns', 0):.3f}ns "
                f"changes={rec.get('changes_applied', {})} "
                f"cause={rec.get('top_cause', '')[:50]}"
            )
        sections.append("")

        # Design statistics
        sections.append("=== DESIGN STATISTICS ===")
        cell_count = sum(1 for n in seg.nodes.values() if n.node_type == NodeType.CELL)
        net_count = sum(1 for n in seg.nodes.values() if n.node_type == NodeType.NET)
        seq_count = sum(
            1 for n in seg.nodes.values()
            if n.node_type == NodeType.CELL and n.properties.get("is_sequential")
        )
        high_fanout = sum(
            1 for n in seg.nodes.values()
            if n.node_type == NodeType.NET and n.properties.get("fanout", 0) > 50
        )
        sections.append(f"  Cells: {cell_count} ({seq_count} sequential)")
        sections.append(f"  Nets: {net_count} ({high_fanout} high-fanout)")
        sections.append(f"  Clock period: {seg.clock_period_ns:.2f}ns")
        sections.append("")

        # Atlas patterns
        atlas_entries = atlas.get_all_entries() if atlas else []
        if atlas_entries:
            sections.append("=== RECURRING FAILURE PATTERNS ===")
            for entry in atlas_entries[:5]:
                sections.append(
                    f"  [{entry.occurrences}x] {entry.description} "
                    f"(confidence={entry.confidence:.0%})"
                )

        sections.append(
            "\nIdentify structural RTL bottlenecks and suggest specific "
            "architectural changes to close this timing gap."
        )

        return "\n".join(sections)

    def _deterministic_analysis(
        self,
        seg: SEGRun,
        ccr_result: CCRResult | None,
        final_wns: float,
    ) -> dict:
        """Rule-based RTL analysis when no LLM is available."""
        bottlenecks = []
        suggestions = []
        alternatives = []
        gap = abs(final_wns)

        # Analyze critical paths
        paths = seg.get_timing_paths()
        violating = [p for p in paths if p.properties.get("slack_ns", 0) < 0]

        for i, path in enumerate(sorted(
            violating, key=lambda p: p.properties.get("slack_ns", 0)
        )[:5]):
            props = path.properties
            depth = props.get("logic_levels", 0)
            logic_delay = props.get("logic_delay_ns", 0)
            route_delay = props.get("route_delay_ns", 0)
            logic_pct = props.get("logic_pct", 50)
            start = props.get("startpoint", "unknown")
            end = props.get("endpoint", "unknown")

            # Extract module from hierarchy
            module = path.id.hierarchy if hasattr(path, 'id') else "unknown"

            # --- Bottleneck detection rules ---

            # Rule 1: Deep logic — needs pipelining
            if depth > 15:
                bottlenecks.append({
                    "module": module,
                    "issue": f"Logic depth {depth} exceeds pipeline-friendly threshold",
                    "ccr_cause_rank": i + 1,
                    "logic_depth": depth,
                    "critical_delay_ns": logic_delay,
                })

                stages = max(2, depth // 8)
                suggestions.append({
                    "priority": len(suggestions) + 1,
                    "module": module,
                    "transformation": "pipeline_insert",
                    "description": (
                        f"Insert {stages} pipeline stages to split "
                        f"{depth}-level combinational path between "
                        f"{start} → {end}. Target: ≤{depth // stages} "
                        f"logic levels per stage."
                    ),
                    "expected_improvement_ns": logic_delay * (1 - 1.0 / stages),
                    "complexity": "medium" if stages <= 2 else "high",
                    "changes_functionality": False,
                    "implementation_hint": (
                        f"Add {stages - 1} register stage(s) after every "
                        f"~{depth // stages} logic levels. Use `always_ff` "
                        f"blocks with pipeline enable signals."
                    ),
                })

            # Rule 2: Logic-dominated path — retiming candidate
            elif logic_pct > 70 and depth > 8:
                bottlenecks.append({
                    "module": module,
                    "issue": f"Logic-dominated path ({logic_pct:.0f}% logic) with depth {depth}",
                    "ccr_cause_rank": i + 1,
                    "logic_depth": depth,
                    "critical_delay_ns": logic_delay,
                })

                suggestions.append({
                    "priority": len(suggestions) + 1,
                    "module": module,
                    "transformation": "retime",
                    "description": (
                        f"Retime registers to balance {logic_pct:.0f}% logic-dominated "
                        f"path. Move register boundaries to equalize combinational "
                        f"delay across pipeline stages."
                    ),
                    "expected_improvement_ns": logic_delay * 0.3,
                    "complexity": "low",
                    "changes_functionality": False,
                    "implementation_hint": (
                        "Enable retiming in synthesis (set_optimize_registers). "
                        "Or manually move flops: shift output register earlier "
                        "into the combinational cone."
                    ),
                })

            # Rule 3: Balanced but deep — still needs pipelining
            elif depth > 10 and logic_delay + route_delay > gap:
                bottlenecks.append({
                    "module": module,
                    "issue": f"Deep combinational path (depth {depth}) with balanced delay split",
                    "ccr_cause_rank": i + 1,
                    "logic_depth": depth,
                    "critical_delay_ns": logic_delay + route_delay,
                })

                stages = max(2, depth // 10)
                suggestions.append({
                    "priority": len(suggestions) + 1,
                    "module": module,
                    "transformation": "pipeline_insert",
                    "description": (
                        f"Insert {stages} pipeline stage(s) to break "
                        f"{depth}-level path ({logic_delay:.2f}ns logic + "
                        f"{route_delay:.2f}ns routing). Place registers at "
                        f"module boundaries between {start} → {end}."
                    ),
                    "expected_improvement_ns": (logic_delay + route_delay) * (1 - 1.0 / stages),
                    "complexity": "medium",
                    "changes_functionality": False,
                    "implementation_hint": (
                        f"Add pipeline registers at module hierarchy boundaries. "
                        f"For {depth}-deep paths, target ≤{depth // stages} levels "
                        f"per stage. Consider retiming pass after insertion."
                    ),
                })

            # Rule 4: Route-dominated — restructure placement
            elif logic_pct < 40 and route_delay > gap:
                bottlenecks.append({
                    "module": module,
                    "issue": f"Route-dominated path ({100-logic_pct:.0f}% routing)",
                    "ccr_cause_rank": i + 1,
                    "logic_depth": depth,
                    "critical_delay_ns": route_delay,
                })

                suggestions.append({
                    "priority": len(suggestions) + 1,
                    "module": module,
                    "transformation": "restructure",
                    "description": (
                        f"Restructure module to reduce routing: split long "
                        f"interconnects by duplicating logic near consumers. "
                        f"Consider register-based data forwarding."
                    ),
                    "expected_improvement_ns": route_delay * 0.4,
                    "complexity": "medium",
                    "changes_functionality": False,
                    "implementation_hint": (
                        "Duplicate the driving register near each cluster of "
                        "loads. For bus signals, add local pipeline registers "
                        "at module boundaries."
                    ),
                })

        # Check for high-fanout patterns across many paths
        high_fo_nets = [
            n for n in seg.nodes.values()
            if n.node_type == NodeType.NET and n.properties.get("fanout", 0) > 80
        ]
        if high_fo_nets:
            suggestions.append({
                "priority": len(suggestions) + 1,
                "module": "top-level",
                "transformation": "restructure",
                "description": (
                    f"{len(high_fo_nets)} nets with fanout >80 — add explicit "
                    f"buffer trees or restructure data distribution. Consider "
                    f"one-hot vs binary encoding for wide buses."
                ),
                "expected_improvement_ns": 0.3,
                "complexity": "low",
                "changes_functionality": False,
                "implementation_hint": (
                    "Instantiate explicit clock-gated buffer trees. For control "
                    "signals, use hierarchical distribution (one buffer per "
                    "sub-module cluster)."
                ),
            })

        # Alternative approaches
        if gap < 0.5:
            alternatives.append(
                f"Gap is only {gap:.3f}ns — consider relaxing clock period by "
                f"{gap * 1.1:.2f}ns if performance target allows"
            )
        alternatives.append(
            "Multi-cycle path exceptions for paths that don't need single-cycle timing"
        )
        alternatives.append(
            "Clock domain partitioning: move slow logic to a divided clock"
        )

        # Diagnosis summary
        if bottlenecks:
            top = bottlenecks[0]
            diagnosis = (
                f"Timing gap of {gap:.3f}ns persists after PnR optimization. "
                f"Primary bottleneck: {top['issue']} in {top['module']} "
                f"(depth={top['logic_depth']}, delay={top['critical_delay_ns']:.2f}ns). "
                f"This is a structural limitation that requires RTL architectural changes."
            )
        else:
            diagnosis = (
                f"Timing gap of {gap:.3f}ns. No single dominant bottleneck found — "
                f"gap is distributed across multiple paths. Consider pipeline insertion "
                f"or clock period relaxation."
            )

        return {
            "diagnosis": diagnosis,
            "structural_bottlenecks": bottlenecks,
            "rtl_suggestions": suggestions[:6],
            "alternative_approaches": alternatives,
        }

    def _parse_result(
        self, raw: dict, result: RTLFeedbackResult
    ) -> RTLFeedbackResult:
        """Parse LLM/deterministic output into RTLFeedbackResult."""
        result.diagnosis = raw.get("diagnosis", "")

        for b in raw.get("structural_bottlenecks", []):
            if not isinstance(b, dict):
                continue
            result.bottlenecks.append(StructuralBottleneck(
                module=b.get("module", "unknown"),
                issue=b.get("issue", ""),
                ccr_cause_rank=b.get("ccr_cause_rank", 0),
                logic_depth=b.get("logic_depth", 0),
                critical_delay_ns=b.get("critical_delay_ns", 0),
            ))

        for s in raw.get("rtl_suggestions", []):
            if not isinstance(s, dict):
                continue
            result.suggestions.append(RTLSuggestion(
                priority=s.get("priority", 99),
                module=s.get("module", "unknown"),
                transformation=s.get("transformation", "restructure"),
                description=s.get("description", ""),
                expected_improvement_ns=s.get("expected_improvement_ns", 0),
                complexity=s.get("complexity", "medium"),
                changes_functionality=s.get("changes_functionality", False),
                implementation_hint=s.get("implementation_hint", ""),
            ))

        result.alternatives = raw.get("alternative_approaches", [])
        return result

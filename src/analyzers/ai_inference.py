"""
AI Inference Engine — Combines parameter analysis results and proposes
RTL changes + constraint optimizations via LLM.

Takes the output of RTLAnalyzer.analyze() and produces:
  1. RTL modification proposals (code changes to .sv files)
  2. Constraint recommendations (SDC, clock period, fanout limits)
  3. PnR parameter suggestions (placement density, CTS settings)
  4. Priority-ranked optimization plan
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from .rtl_analyzer import RTLAnalysisResult

logger = logging.getLogger(__name__)

LLMCaller = Callable[[str, str], str]


# ── Data classes for proposals ────────────────────────────────────

@dataclass
class RTLChange:
    """A proposed change to an RTL source file."""
    file: str = ""
    module: str = ""
    change_type: str = ""  # "register_replication", "pipeline_insert", "fsm_recode", "memory_inference", etc.
    description: str = ""
    priority: int = 0  # 1=highest
    confidence: str = ""  # "high", "medium", "low"
    expected_improvement: str = ""
    code_before: str = ""
    code_after: str = ""
    rationale: str = ""


@dataclass
class ConstraintChange:
    """A proposed constraint/parameter change."""
    parameter: str = ""
    current_value: str = ""
    proposed_value: str = ""
    category: str = ""  # "sdc", "pnr", "synthesis"
    rationale: str = ""
    confidence: str = ""
    expected_impact_ns: float = 0.0


@dataclass
class OptimizationPlan:
    """Combined optimization plan from AI inference."""
    design_name: str = ""
    summary: str = ""
    rtl_changes: list[RTLChange] = field(default_factory=list)
    constraint_changes: list[ConstraintChange] = field(default_factory=list)
    estimated_wns_improvement_ns: float = 0.0
    estimated_area_reduction_pct: float = 0.0
    risk_assessment: str = ""
    iteration_strategy: str = ""  # What order to try changes
    inference_source: str = "not_recorded"
    inference_provider: str = ""

    def to_dict(self) -> dict:
        return {
            "design_name": self.design_name,
            "summary": self.summary,
            "rtl_changes": [
                {
                    "file": c.file, "module": c.module, "type": c.change_type,
                    "description": c.description, "priority": c.priority,
                    "confidence": c.confidence, "expected_improvement": c.expected_improvement,
                    "code_before": c.code_before, "code_after": c.code_after,
                    "rationale": c.rationale,
                }
                for c in self.rtl_changes
            ],
            "constraint_changes": [
                {
                    "parameter": c.parameter, "current": c.current_value,
                    "proposed": c.proposed_value, "category": c.category,
                    "rationale": c.rationale, "confidence": c.confidence,
                    "expected_impact_ns": c.expected_impact_ns,
                }
                for c in self.constraint_changes
            ],
            "estimated_wns_improvement_ns": self.estimated_wns_improvement_ns,
            "estimated_area_reduction_pct": self.estimated_area_reduction_pct,
            "risk_assessment": self.risk_assessment,
            "iteration_strategy": self.iteration_strategy,
            "inference_source": self.inference_source,
            "inference_provider": self.inference_provider,
        }


# ── System prompts ────────────────────────────────────────────────

SYSTEM_PROMPT = """You are an expert VLSI timing closure engineer. You analyze RTL synthesis results
and propose specific, implementable optimizations to close timing and reduce area.

You receive detailed analysis data including:
- Resource utilization (cell counts, flip-flops, memories)
- Fanout distribution and high-fanout nets
- Logic depth profiling
- Critical path analysis (if available)
- The actual RTL source code of the design

Your job is to produce a concrete optimization plan with:
1. RTL code changes (with before/after code snippets)
2. Constraint changes (SDC, synthesis, PnR parameters)
3. Priority ranking and confidence levels
4. Expected timing/area improvements

IMPORTANT RULES:
- Only propose changes you are confident will work
- Include actual code snippets, not just descriptions
- Consider that this targets sky130hd (ASIC) or Xilinx 7-series (FPGA)
- Fanout > 16 in ASIC or > 64 in FPGA is problematic
- Logic depth > 20 needs pipelining
- Large MUX trees should use binary encoding or BRAM
- Memory arrays > 256 bits should use SRAM/BRAM macros

Respond with valid JSON matching this schema:
{
  "summary": "One-paragraph assessment",
  "rtl_changes": [
    {
      "file": "filename.sv",
      "module": "module_name",
      "change_type": "pipeline_insert|register_replication|fsm_recode|memory_inference|mux_optimize|...",
      "description": "What to change and why",
      "priority": 1,
      "confidence": "high|medium|low",
      "expected_improvement": "Description of expected improvement",
      "code_before": "// existing code snippet",
      "code_after": "// proposed replacement",
      "rationale": "Technical justification"
    }
  ],
  "constraint_changes": [
    {
      "parameter": "PARAM_NAME",
      "current_value": "current",
      "proposed_value": "new_value",
      "category": "sdc|pnr|synthesis",
      "rationale": "Why this helps",
      "confidence": "high|medium|low",
      "expected_impact_ns": 0.5
    }
  ],
  "estimated_wns_improvement_ns": 1.5,
  "estimated_area_reduction_pct": 10.0,
  "risk_assessment": "Overall risk level and caveats",
  "iteration_strategy": "Recommended order to apply changes"
}"""


# ── AI Inference Engine ───────────────────────────────────────────

class AIInferenceEngine:
    """
    Takes RTL analysis results + source code and uses LLM to propose optimizations.
    """

    def __init__(self, llm_caller: Optional[LLMCaller] = None, llm_provider: str = ""):
        self.llm_caller = llm_caller
        self.llm_provider = llm_provider

    def infer(
        self,
        analysis: RTLAnalysisResult,
        rtl_sources: dict[str, str] = None,
        target_platform: str = "sky130hd",
        clock_period_ns: float = 20.0,
    ) -> OptimizationPlan:
        """
        Run AI inference on analysis results.

        Args:
            analysis: Output from RTLAnalyzer.analyze()
            rtl_sources: {filename: source_code} for the RTL files
            target_platform: "sky130hd" for ASIC, "xc7a100t" for FPGA
            clock_period_ns: Target clock period
        """
        if not self.llm_caller:
            logger.info("No LLM available — using deterministic inference")
            plan = self._deterministic_inference(analysis, target_platform)
            plan.inference_source = "deterministic"
            return plan

        # Build the user prompt with all analysis data
        user_prompt = self._build_prompt(analysis, rtl_sources, target_platform, clock_period_ns)

        last_error: Exception | None = None
        for attempt in range(1, 3):
            try:
                response = self.llm_caller(SYSTEM_PROMPT, user_prompt)
                plan = self._parse_response(response, analysis.design_name)
                plan.inference_source = "llm"
                plan.inference_provider = self.llm_provider
                return plan
            except Exception as exc:
                last_error = exc
                logger.error("LLM inference attempt %s/2 failed: %s", attempt, exc)

        plan = self._deterministic_inference(analysis, target_platform)
        plan.inference_source = "deterministic_fallback"
        plan.inference_provider = self.llm_provider
        if last_error is not None:
            plan.summary = f"LLM inference failed after 2 attempts: {last_error}"
        return plan

    def _build_prompt(
        self,
        analysis: RTLAnalysisResult,
        rtl_sources: dict[str, str] = None,
        target_platform: str = "sky130hd",
        clock_period_ns: float = 20.0,
    ) -> str:
        """Build the analysis prompt for the LLM."""
        sections = [
            f"# Design Analysis: {analysis.design_name}",
            f"Target platform: {target_platform}",
            f"Clock period: {clock_period_ns}ns ({1000/clock_period_ns:.0f}MHz)",
            "",
        ]

        # Analysis data
        data = analysis.to_dict()
        sections.append("## Synthesis Analysis Results")
        sections.append(f"```json\n{json.dumps(data, indent=2)}\n```")

        # RTL source code
        if rtl_sources:
            sections.append("\n## RTL Source Code")
            for fname, code in rtl_sources.items():
                # Truncate very long files
                if len(code) > 5000:
                    code = code[:5000] + f"\n// ... truncated ({len(code)} chars total)"
                sections.append(f"\n### {fname}")
                sections.append(f"```systemverilog\n{code}\n```")

        # Specific questions based on analysis
        sections.append("\n## Focus Areas")
        issues = []

        if analysis.fanout and analysis.fanout.max_fanout > 16:
            issues.append(
                f"- High fanout detected: max={analysis.fanout.max_fanout}, "
                f"{len(analysis.fanout.high_fanout_nets)} nets above threshold"
            )

        if analysis.logic_depth and analysis.logic_depth.max_depth > 15:
            issues.append(f"- Deep logic: {analysis.logic_depth.max_depth} levels max")

        if analysis.resources:
            r = analysis.resources
            if r.memory_bits > 0:
                issues.append(f"- Memory: {r.memory_bits} bits in {r.num_memories} memories — check BRAM inference")
            if r.num_muxes > r.num_cells * 0.3:
                issues.append(f"- High MUX ratio: {r.num_muxes}/{r.num_cells} cells are MUXes")

        if analysis.critical_paths and not analysis.critical_paths.timing_met:
            issues.append(
                f"- Timing violated: WNS={analysis.critical_paths.wns_ns:+.3f}ns, "
                f"{analysis.critical_paths.num_violations} failing paths"
            )

        if issues:
            sections.extend(issues)
        else:
            sections.append("- General optimization for area and timing")

        sections.append("\nProvide your optimization plan as JSON.")

        return "\n".join(sections)

    def _parse_response(self, response: str, design_name: str) -> OptimizationPlan:
        """Parse LLM JSON response into OptimizationPlan."""
        plan = OptimizationPlan(design_name=design_name)

        # Strip markdown fences
        text = response.strip()
        if "```json" in text:
            text = text.split("```json", 1)[1]
            if "```" in text:
                text = text.split("```", 1)[0]
        elif "```" in text:
            parts = text.split("```")
            if len(parts) >= 3:
                text = parts[1]

        try:
            data = json.loads(text)
        except json.JSONDecodeError as initial_error:
            # Try to find JSON object in the text
            import re
            m = re.search(r'\{.*\}', text, re.DOTALL)
            if m:
                try:
                    data = json.loads(m.group())
                except json.JSONDecodeError as nested_error:
                    raise ValueError("Gemini returned malformed optimization-plan JSON") from nested_error
            else:
                raise ValueError("Gemini response did not contain optimization-plan JSON") from initial_error

        if not isinstance(data, dict):
            raise ValueError("Gemini optimization plan must be a JSON object")
        for field_name in ("summary", "rtl_changes", "constraint_changes"):
            if field_name not in data:
                raise ValueError(f"Gemini optimization plan is missing {field_name!r}")
        if not isinstance(data["rtl_changes"], list) or not isinstance(data["constraint_changes"], list):
            raise ValueError("Gemini optimization plan change fields must be JSON arrays")

        plan.summary = data.get("summary", "")
        plan.estimated_wns_improvement_ns = data.get("estimated_wns_improvement_ns", 0.0)
        plan.estimated_area_reduction_pct = data.get("estimated_area_reduction_pct", 0.0)
        plan.risk_assessment = data.get("risk_assessment", "")
        plan.iteration_strategy = data.get("iteration_strategy", "")

        for rc in data.get("rtl_changes", []):
            plan.rtl_changes.append(RTLChange(
                file=rc.get("file", ""),
                module=rc.get("module", ""),
                change_type=rc.get("change_type", rc.get("type", "")),
                description=rc.get("description", ""),
                priority=rc.get("priority", 99),
                confidence=rc.get("confidence", "medium"),
                expected_improvement=rc.get("expected_improvement", ""),
                code_before=rc.get("code_before", ""),
                code_after=rc.get("code_after", ""),
                rationale=rc.get("rationale", ""),
            ))

        for cc in data.get("constraint_changes", []):
            plan.constraint_changes.append(ConstraintChange(
                parameter=cc.get("parameter", ""),
                current_value=cc.get("current_value", cc.get("current", "")),
                proposed_value=cc.get("proposed_value", cc.get("proposed", "")),
                category=cc.get("category", ""),
                rationale=cc.get("rationale", ""),
                confidence=cc.get("confidence", "medium"),
                expected_impact_ns=cc.get("expected_impact_ns", 0.0),
            ))

        return plan

    def _deterministic_inference(
        self, analysis: RTLAnalysisResult, target_platform: str
    ) -> OptimizationPlan:
        """Fallback: rule-based inference without LLM."""
        plan = OptimizationPlan(design_name=analysis.design_name)
        plan.summary = "Deterministic analysis (no LLM available)"

        is_fpga = "xc" in target_platform.lower()
        fanout_limit = 64 if is_fpga else 16

        # Rule 1: High fanout nets → register replication
        if analysis.fanout:
            for net in analysis.fanout.high_fanout_nets[:5]:
                if net.fanout > fanout_limit:
                    plan.rtl_changes.append(RTLChange(
                        module=analysis.top_module,
                        change_type="register_replication",
                        description=f"Replicate driver of {net.net_name} (fanout={net.fanout})",
                        priority=1,
                        confidence="high",
                        expected_improvement=f"Reduce fanout from {net.fanout} to ~{fanout_limit}",
                        rationale=f"Net {net.net_name} has fanout {net.fanout} > threshold {fanout_limit}",
                    ))

            plan.constraint_changes.append(ConstraintChange(
                parameter="MAX_FANOUT" if is_fpga else "set_max_fanout",
                proposed_value=str(fanout_limit),
                category="synthesis",
                rationale=f"Limit fanout to {fanout_limit} for {'FPGA' if is_fpga else 'ASIC'}",
                confidence="high",
            ))

        # Rule 2: Deep logic → pipeline insertion
        if analysis.logic_depth and analysis.logic_depth.max_depth > 15:
            plan.rtl_changes.append(RTLChange(
                module=analysis.top_module,
                change_type="pipeline_insert",
                description=f"Add pipeline registers to break {analysis.logic_depth.max_depth}-level path",
                priority=2,
                confidence="medium",
                expected_improvement=f"Reduce critical path depth from {analysis.logic_depth.max_depth} to ~{analysis.logic_depth.max_depth // 2}",
                rationale="Deep combinational logic limits clock frequency",
            ))

        # Rule 3: Memory inference
        if analysis.resources and analysis.resources.memory_bits > 256:
            plan.rtl_changes.append(RTLChange(
                module=analysis.top_module,
                change_type="memory_inference",
                description=f"Ensure {analysis.resources.memory_bits}-bit memories infer BRAM/SRAM macros",
                priority=2,
                confidence="high",
                expected_improvement=f"Save ~{analysis.resources.memory_bits // 100} cells",
                rationale="Large memories as distributed logic waste area and hurt timing",
            ))

        # Rule 4: PnR parameters
        plan.constraint_changes.extend([
            ConstraintChange(
                parameter="PLACE_DENSITY",
                proposed_value="0.70",
                category="pnr",
                rationale="Start with moderate density to allow routing flexibility",
                confidence="high",
            ),
            ConstraintChange(
                parameter="CTS_BUF_DISTANCE",
                proposed_value="100",
                category="pnr",
                rationale="Default CTS buffer distance for balanced clock tree",
                confidence="medium",
            ),
        ])

        return plan


# ── Convenience function ──────────────────────────────────────────

def infer_optimizations(
    analysis: RTLAnalysisResult,
    rtl_sources: dict[str, str] = None,
    llm_caller: Optional[LLMCaller] = None,
    target_platform: str = "sky130hd",
    clock_period_ns: float = 20.0,
) -> OptimizationPlan:
    """One-shot AI inference on analysis results."""
    engine = AIInferenceEngine(llm_caller=llm_caller)
    return engine.infer(
        analysis=analysis,
        rtl_sources=rtl_sources,
        target_platform=target_platform,
        clock_period_ns=clock_period_ns,
    )

"""
GLI-FLOW Benchmark Harness for CCR v0.1

Implements the testing protocol defined in GLI_FLOW_Benchmark_Test_Protocol.md.
Takes a directory of test cases, runs SEG + CCR, compares against ground truth,
and computes the final accuracy metrics with confidence intervals.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path

from src.ccr.resolver import resolve
from src.seg.builder import build_from_report_file
from src.seg.diff import compute_diff

logger = logging.getLogger(__name__)

@dataclass
class TestCase:
    id: str
    category: str # "synthetic" or "natural"
    subtype: str
    baseline_report: Path
    current_report: Path
    ground_truth_cause: str

@dataclass
class BenchmarkResult:
    total_cases: int = 0
    top1_correct: int = 0
    top3_correct: int = 0
    category_breakdown: dict = None

def compute_wilson_score_interval(correct: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Computes the 95% Wilson Score Interval for a binomial proportion."""
    if total == 0:
        return (0.0, 0.0)
    
    p = correct / total
    denominator = 1 + z**2 / total
    center = (p + z**2 / (2 * total)) / denominator
    spread = z * math.sqrt((p * (1 - p) + z**2 / (4 * total)) / total) / denominator
    
    return max(0.0, center - spread), min(1.0, center + spread)

class CCRBenchmarkHarness:
    def __init__(self, test_cases_dir: str | Path):
        self.test_cases_dir = Path(test_cases_dir)
        self.cases: list[TestCase] = []
        
    def load_test_cases(self, ground_truth_file: str | Path):
        """Load test cases and their ground truth labels."""
        gt_path = Path(ground_truth_file)
        if not gt_path.exists():
            logger.warning(f"Ground truth file not found: {gt_path}")
            return
            
        with open(gt_path, 'r') as f:
            gt_data = json.load(f)
            
        for case_data in gt_data:
            self.cases.append(TestCase(
                id=case_data["id"],
                category=case_data["category"],
                subtype=case_data.get("subtype", "unknown"),
                baseline_report=self.test_cases_dir / case_data["baseline_report"],
                current_report=self.test_cases_dir / case_data["current_report"],
                ground_truth_cause=case_data["ground_truth_cause"]
            ))
            
    def run(self) -> BenchmarkResult:
        """Run the full benchmark suite."""
        result = BenchmarkResult(total_cases=len(self.cases), category_breakdown={})
        
        for case in self.cases:
            if case.category not in result.category_breakdown:
                result.category_breakdown[case.category] = {"total": 0, "top1": 0, "top3": 0}
            
            result.category_breakdown[case.category]["total"] += 1
            
            # Run SEG
            try:
                baseline_seg = build_from_report_file(
                    filepath=str(case.baseline_report),
                    design_name=case.id,
                    run_id=f"{case.id}_baseline"
                )
                current_seg = build_from_report_file(
                    filepath=str(case.current_report),
                    design_name=case.id,
                    run_id=f"{case.id}_current",
                    baseline_run_id=baseline_seg.run_id
                )
            except Exception as e:
                logger.error(f"Failed to build SEG for {case.id}: {e}")
                continue
                
            # Compute Diff
            diff = compute_diff(baseline_seg, current_seg)
            
            # Run CCR (v0.1 logic: no Failure Atlas passed)
            ccr_result = resolve(
                baseline=baseline_seg,
                current=current_seg,
                diff=diff,
                failure_atlas=None,
                # Using weights emphasizing proximity and magnitude for v0.1
                weights={"proximity": 0.6, "magnitude": 0.4, "breadth": 0.0, "precedent": 0.0}
            )
            
            # Evaluate Accuracy
            top_causes = ccr_result.get_top_causes(3)
            if not top_causes:
                logger.warning(f"No causes found by CCR for {case.id}")
                continue
                
            # Exact match definition (as frozen in Pre-Registration)
            # Assuming ground_truth_cause matches the fingerprint of the diff event
            found_in_top1 = top_causes[0].diff_event.fingerprint == case.ground_truth_cause
            found_in_top3 = any(c.diff_event.fingerprint == case.ground_truth_cause for c in top_causes)
            
            if found_in_top1:
                result.top1_correct += 1
                result.category_breakdown[case.category]["top1"] += 1
            if found_in_top3:
                result.top3_correct += 1
                result.category_breakdown[case.category]["top3"] += 1
                
        return result

    def format_report(self, result: BenchmarkResult, pre_reg_ref: str, grader: str) -> str:
        """Generate the standardized Results Report."""
        top1_pct = (result.top1_correct / result.total_cases) * 100 if result.total_cases else 0
        top3_pct = (result.top3_correct / result.total_cases) * 100 if result.total_cases else 0
        
        top1_ci = compute_wilson_score_interval(result.top1_correct, result.total_cases)
        top3_ci = compute_wilson_score_interval(result.top3_correct, result.total_cases)
        
        synth_total = result.category_breakdown.get("synthetic", {}).get("total", 0)
        natural_total = result.category_breakdown.get("natural", {}).get("total", 0)
        
        report = f"""GLI-FLOW CCR v0.1 BENCHMARK RESULTS
Date run: {__import__('datetime').date.today()}
Pre-registration reference: {pre_reg_ref}

Test set: {result.total_cases} total cases ({synth_total} synthetic, {natural_total} natural)
Grader: {grader}
Match criterion used: Exact match — same design object/constraint identifier

Primary metric (top-1 accuracy): {result.top1_correct} / {result.total_cases} correct = {top1_pct:.1f} %
  95% confidence interval: {top1_ci[0]*100:.1f} % – {top1_ci[1]*100:.1f} %
Secondary metric (top-3 accuracy): {result.top3_correct} / {result.total_cases} correct = {top3_pct:.1f} %
  95% confidence interval: {top3_ci[0]*100:.1f} % – {top3_ci[1]*100:.1f} %

Breakdown by category:
"""
        for cat, stats in result.category_breakdown.items():
            pct = (stats['top1'] / stats['total']) * 100 if stats['total'] else 0
            report += f"  {cat.capitalize()}: {stats['top1']} / {stats['total']} ({pct:.1f}%)\n"

        report += """
Pre-registered bar met? [ ] Yes [ ] No
If no, diagnosis and next step: 

Scope disclaimer (required, include verbatim wherever this result is shown externally):
"This result demonstrates the deterministic approach on Sky130/GF180 as a proof of
concept. It makes no claim about commercial-node (28–90nm) accuracy, which requires
its own independent benchmark under the Stage 1 design-partner validation process."
"""
        return report

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-dir", required=True)
    parser.add_argument("--ground-truth", required=True)
    parser.add_argument("--pre-reg-ref", default="benchmark_pre_registration.txt")
    parser.add_argument("--grader", default="Automated Harness")
    args = parser.parse_args()
    
    harness = CCRBenchmarkHarness(args.test_dir)
    harness.load_test_cases(args.ground_truth)
    result = harness.run()
    
    print(harness.format_report(result, args.pre_reg_ref, args.grader))

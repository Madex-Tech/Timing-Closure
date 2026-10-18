#!/usr/bin/env python3
"""Run the three evidence-backed GLI-Flow physical experiments.

This driver never substitutes estimated data for failed physical runs. It
captures the complete CLI transcript and copies each versioned GLI summary
into the experiment output tree for the report generator.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXPERIMENT_ROOT = Path(__file__).resolve().parent
OUTPUT_ROOT = EXPERIMENT_ROOT / "outputs"

DESIGNS = {
    "uart": {"top": "uart", "clock_port": "clk"},
    "picorv32": {"top": "picorv32", "clock_port": "clk"},
    "ibex": {"top": "ibex_core", "clock_port": "clk_i"},
}


def _gemini_key_is_configured() -> bool:
    """Accept a process environment key or the ignored project .env.

    The value is deliberately never returned, printed, or copied.  This lets
    WSL users export GEMINI_API_KEY in the environment that launches the flow
    while retaining the existing Git-ignored .env option used by the GUI.
    """
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return True

    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return False
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip() == "GEMINI_API_KEY" and value.strip().strip("'\""):
            return True
    return False


def _run_one(name: str, top: str, clock_port: str) -> Path:
    design_root = EXPERIMENT_ROOT / name
    output_dir = OUTPUT_ROOT / name
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "gli_flow.log"
    prior_summaries = set((PROJECT_ROOT / "results").glob(f"{top}_v*_summary.json"))

    command = [
        sys.executable,
        str(PROJECT_ROOT / "gli_flow.py"),
        str(design_root / "rtl"),
        "--top", top,
        "--clock", "10.0",
        "--clock-port", clock_port,
        "--sdc", str(design_root / "constraints.sdc"),
        "--platform", "sky130hd",
        "--max-iter", "5",
        "--require-llm",
    ]

    print(f"\n=== {name}: GLI-Flow physical run ===", flush=True)
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            cwd=PROJECT_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            log.write(line)
            log.flush()
        return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(f"{name}: GLI-Flow exited with status {return_code}; see {log_path}")

    created = set((PROJECT_ROOT / "results").glob(f"{top}_v*_summary.json")) - prior_summaries
    candidates = created or set((PROJECT_ROOT / "results").glob(f"{top}_v*_summary.json"))
    if not candidates:
        raise RuntimeError(f"{name}: no versioned GLI summary was produced")
    summary_path = max(candidates, key=lambda path: path.stat().st_mtime_ns)
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if not summary.get("ai_enabled"):
        raise RuntimeError(f"{name}: summary says LLM assistance was not enabled")
    optimization_plan = summary.get("optimization_plan") or {}
    if optimization_plan.get("inference_source") != "llm":
        raise RuntimeError(
            f"{name}: optimization plan lacks genuine LLM provenance "
            f"(source={optimization_plan.get('inference_source')!r})"
        )
    if summary.get("max_iterations_requested") != 5:
        raise RuntimeError(f"{name}: summary does not record max_iterations_requested=5")
    if not summary.get("physical_pnr_completed"):
        raise RuntimeError(f"{name}: physical PnR did not complete; refusing synthetic results")

    copied_summary = output_dir / "gli_flow_summary.json"
    shutil.copy2(summary_path, copied_summary)
    shutil.copy2(design_root / "constraints.sdc", output_dir / "constraints.sdc")
    run_artifacts = PROJECT_ROOT / "gli_flow_runs" / top
    if run_artifacts.is_dir():
        shutil.copytree(run_artifacts, output_dir / "run_artifacts", dirs_exist_ok=True)
    return copied_summary


def main() -> int:
    if not _gemini_key_is_configured():
        print(
            "Missing GEMINI_API_KEY in the process environment or the "
            "Git-ignored project .env. Configure it locally without pasting "
            "it into logs or chat.",
            file=sys.stderr,
        )
        return 2

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    summaries = {}
    for name, settings in DESIGNS.items():
        summaries[name] = str(_run_one(name, **settings))

    manifest = {
        "physical_results_only": True,
        "llm_required": True,
        "max_iterations": 5,
        "clock_period_ns": 10.0,
        "summaries": summaries,
    }
    (OUTPUT_ROOT / "run_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    print("\nAll three physical runs completed with validated summaries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

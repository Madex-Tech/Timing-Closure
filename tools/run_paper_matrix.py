#!/usr/bin/env python3
"""Run the UART, Ibex, and PicoRV32 50/100 MHz physical experiment matrix in WSL."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.analyzers.sv2v_support import has_wildcard_package_import
from src.runners.orfs_runner import DEFAULT_ORFS_TIMEOUT_MINUTES


# Physical flow logs include Unicode box drawing characters. Windows consoles
# still using a legacy code page must not abort the runner while those lines
# are forwarded from the child process.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


DESIGNS = {
    "uart": {"top": "uart", "clock_port": "clk"},
    "ibex": {"top": "ibex_core", "clock_port": "clk_i"},
    "picorv32": {"top": "picorv32", "clock_port": "clk"},
}
FREQUENCIES_MHZ = (50, 100)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _record_optimization_mode(
    manifest: dict[str, Any], *, deterministic: bool, gemini_model: str
) -> None:
    """Record exactly which proposal source was requested for a physical run."""
    manifest["optimization_mode"] = "deterministic" if deterministic else "gemini"
    manifest["llm_required"] = not deterministic
    manifest["llm_provider_requested"] = "" if deterministic else "gemini"
    manifest["llm_model_requested"] = "" if deterministic else gemini_model


def _make_sdc(source: Path, destination: Path, clock_port: str, period_ns: float) -> None:
    text = source.read_text(encoding="utf-8")
    target_mhz = 1000.0 / period_ns
    text = re.sub(
        r"(?m)^(# GLI-Flow comparison constraint set: )\d+(?:\.\d+)? MHz nominal target\.$",
        lambda match: f"{match.group(1)}{target_mhz:g} MHz nominal target.",
        text,
    )
    line_pattern = re.compile(
        rf"(?m)^(\s*create_clock\b[^\r\n]*?\s-period\s+)"
        rf"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
        rf"([^\r\n]*\[\s*get_ports\s+{re.escape(clock_port)}\s*\][^\r\n]*)$"
    )
    updated, count = line_pattern.subn(
        lambda match: f"{match.group(1)}{period_ns:.3f}{match.group(2)}",
        text,
    )
    if count != 1:
        raise ValueError(
            f"Expected one create_clock for port {clock_port!r} in {source}, found {count}"
        )
    clocks = re.findall(
        rf"(?m)^\s*create_clock\b[^\r\n]*?\s-period\s+([-+]?\d+(?:\.\d*)?|[-+]?\.\d+)"
        rf"[^\r\n]*\[\s*get_ports\s+{re.escape(clock_port)}\s*\]",
        updated,
    )
    if len(clocks) != 1 or abs(float(clocks[0]) - period_ns) > 1e-9:
        raise ValueError(f"Could not verify {period_ns:.3f} ns clock in generated SDC {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(updated, encoding="utf-8", newline="")


def _source_manifest(rtl_root: Path) -> list[dict[str, Any]]:
    files = sorted(
        path for path in rtl_root.rglob("*")
        if path.is_file() and path.suffix.lower() in {".v", ".sv", ".svh", ".vh"}
    )
    return [
        {
            "path": path.relative_to(rtl_root).as_posix(),
            "size_bytes": path.stat().st_size,
            "sha256": _sha256(path),
        }
        for path in files
    ]


def _software_manifest() -> list[dict[str, Any]]:
    paths = [
        PROJECT_ROOT / "gli_flow.py",
        PROJECT_ROOT / "gli_timing_closure_gui.py",
        PROJECT_ROOT / "src" / "seg" / "builder.py",
        PROJECT_ROOT / "src" / "seg" / "diff.py",
        PROJECT_ROOT / "src" / "seg" / "graph.py",
        PROJECT_ROOT / "src" / "parsers" / "opensta_timing.py",
        PROJECT_ROOT / "src" / "ccr" / "resolver.py",
        PROJECT_ROOT / "src" / "core" / "llm_client.py",
        PROJECT_ROOT / "src" / "analyzers" / "sv2v_support.py",
        PROJECT_ROOT / "src" / "analyzers" / "ai_inference.py",
        PROJECT_ROOT / "src" / "optimization" / "optimizer.py",
        PROJECT_ROOT / "src" / "runners" / "physical_feedback.py",
        PROJECT_ROOT / "src" / "runners" / "orfs_runner.py",
        PROJECT_ROOT / "tools" / "run_paper_matrix.py",
        PROJECT_ROOT / "tools" / "export_paper_results.py",
        PROJECT_ROOT / "tools" / "check_gemini_connectivity.py",
    ]
    return [
        {
            "path": path.relative_to(PROJECT_ROOT).as_posix(),
            "size_bytes": path.stat().st_size,
            "sha256": _sha256(path),
        }
        for path in paths
    ]


def _completed_summary(run_root: Path, top: str, period_ns: float) -> dict[str, Any]:
    summary_path = run_root / "workspace" / "gli_flow_runs" / top / "gli_flow_summary.json"
    if not summary_path.is_file():
        raise RuntimeError(f"GLI summary is missing: {summary_path}")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    baseline = summary.get("physical_baseline") or {}
    run_manifest = json.loads((run_root / "run_manifest.json").read_text(encoding="utf-8"))
    optimization_mode = str(run_manifest.get("optimization_mode") or (
        "deterministic" if run_manifest.get("llm_required") is False else "gemini"
    )).lower()
    if optimization_mode not in {"gemini", "deterministic"}:
        raise RuntimeError(f"Unsupported optimization mode in run manifest: {optimization_mode!r}")
    if optimization_mode == "gemini" and (
        not summary.get("llm_provider") or not summary.get("requested_gemini_model")
    ):
        # Older physical summaries omitted LLM endpoint metadata. Reconcile it
        # only when the immutable run request and captured execution log prove
        # the configured Gemini endpoint actually returned an applied plan.
        provider = str(run_manifest.get("llm_provider_requested", "")).strip().lower()
        model = str(run_manifest.get("llm_model_requested", "")).strip()
        log_path = run_root / "flow.log"
        log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        endpoint_marker = f"AI Intelligence: connected ({provider}/{model})"
        has_applied_llm_plan = (
            "Applying AI proposals:" in log_text
            and "AI RTL changes applied to:" in log_text
            and (summary.get("optimization_plan") or {}).get("inference_source") == "llm"
        )
        if (
            run_manifest.get("llm_required") is True
            and provider == "gemini"
            and bool(model)
            and endpoint_marker in log_text
            and has_applied_llm_plan
        ):
            summary["llm_provider_requested"] = provider
            summary["llm_provider"] = f"{provider}/{model}"
            summary["requested_gemini_model"] = model
            summary["llm_metadata_provenance"] = {
                "source": "run_manifest_and_execution_log",
                "flow_log_sha256": _sha256(log_path),
                "applied_llm_plan_verified": True,
            }
            _write_json(summary_path, summary)
    expected_inputs = {
        (Path(str(item.get("path", ""))).name, str(item.get("sha256", "")))
        for item in (run_manifest.get("source_inputs") or [])
        if isinstance(item, dict) and Path(str(item.get("path", ""))).suffix.lower() in {".v", ".sv"}
    }
    summary_inputs = {
        (Path(str(item.get("path", ""))).name, str(item.get("sha256", "")))
        for item in (summary.get("rtl_inputs") or [])
        if isinstance(item, dict)
    }
    checks = {
        "physical PnR completed": bool(summary.get("physical_pnr_completed")),
        "requested five optimization iterations": summary.get("max_iterations_requested") == 5,
        "fixed iteration policy recorded": bool(summary.get("fixed_iterations_requested")),
        "physical constraint source is input SDC": summary.get("physical_constraint_source") == "input_sdc",
        "iteration 0 was measured before the LLM plan": (
            baseline.get("llm_plan_applied") is False
            and baseline.get("rtl_matches_unmodified_preprocessed_inputs") is True
            and (baseline.get("baseline_config") or {}).get("PLACE_DENSITY") == "0.70"
            and (baseline.get("baseline_config") or {}).get("CORE_UTILIZATION") in {"5", "40"}
        ),
        "baseline RTL, config, and SDC snapshots match their hashes": False,
        "summarized RTL hashes match the staged source": bool(expected_inputs)
        and summary_inputs == expected_inputs,
        "all staged RTL and header inputs match their manifest": (
            (run_root / "inputs" / "rtl").is_dir()
            and _source_manifest(run_root / "inputs" / "rtl") == run_manifest.get("source_inputs")
        ),
    }
    inference_source = (summary.get("optimization_plan") or {}).get("inference_source")
    if optimization_mode == "deterministic":
        checks["deterministic proposal mode is recorded and no external model was used"] = (
            run_manifest.get("optimization_mode", "deterministic") == "deterministic"
            and run_manifest.get("llm_required") is False
        ) and summary.get("ai_enabled") is False and inference_source in {
            "deterministic", "deterministic_fallback"
        }
    else:
        checks["live Gemini proposal was applied"] = (
            bool(summary.get("ai_enabled"))
            and inference_source == "llm"
            and str(summary.get("llm_provider_requested", "")).lower() == "gemini"
            and str(summary.get("llm_provider", "")).lower()
            == f"gemini/{summary.get('requested_gemini_model', '')}".lower()
            and bool(summary.get("requested_gemini_model"))
        )
    staged_rtl_root = run_root / "inputs" / "rtl"
    staged_rtl_files = sorted(
        path for path in staged_rtl_root.rglob("*")
        if path.is_file() and path.suffix.lower() in {".v", ".sv"}
    ) if staged_rtl_root.is_dir() else []
    conversion = summary.get("rtl_conversion")
    if has_wildcard_package_import(staged_rtl_files):
        conversion_files = (conversion or {}).get("converted_files") or []
        conversion_sources = {
            (Path(str(item.get("path", ""))).name, str(item.get("sha256", "")))
            for item in ((conversion or {}).get("source_files") or [])
            if isinstance(item, dict)
        }
        generated_files_match = bool(conversion_files)
        for item in conversion_files:
            if not isinstance(item, dict):
                generated_files_match = False
                break
            generated_path = Path(str(item.get("path", "")))
            generated_files_match = generated_files_match and (
                generated_path.is_file()
                and generated_path.stat().st_size == item.get("size_bytes")
                and _sha256(generated_path) == item.get("sha256")
            )
        checks["package-import RTL conversion is recorded and hash-verified"] = (
            (conversion or {}).get("tool") == "sv2v"
            and conversion_sources == expected_inputs
            and generated_files_match
        )
    baseline_dir = run_root / "workspace" / "gli_flow_runs" / top / "iter_0"
    baseline_sources = {
        path.name: _sha256(path)
        for path in (baseline_dir / "src").glob("*")
        if path.is_file() and path.suffix.lower() in {".v", ".sv", ".vh", ".svh"}
    }
    expected_baseline_sources = baseline.get("preprocessed_rtl_sha256") or {}
    checks["baseline RTL, config, and SDC snapshots match their hashes"] = (
        bool(expected_baseline_sources)
        and baseline_sources == expected_baseline_sources
        and (baseline_dir / "config.mk").is_file()
        and baseline.get("config_sha256") == _sha256(baseline_dir / "config.mk")
        and (baseline_dir / "constraint.sdc").is_file()
        and baseline.get("sdc_sha256") == _sha256(baseline_dir / "constraint.sdc")
    )
    trajectory = summary.get("real_trajectory")
    records = trajectory if isinstance(trajectory, list) else []
    successful_iterations = {
        int(item["iteration"])
        for item in records
        if isinstance(item, dict) and item.get("timing_evidence_complete")
        and isinstance(item.get("iteration"), int)
    }
    checks["baseline plus five physical iterations completed"] = successful_iterations == set(range(6))

    staged_sdc = run_root / "inputs" / "constraints.sdc"
    sdc_data = summary.get("input_sdc") or {}
    checks["exact generated SDC recorded"] = (
        staged_sdc.is_file()
        and sdc_data.get("staged_sha256") == _sha256(staged_sdc)
        and baseline.get("sdc_sha256") == _sha256(staged_sdc)
        and abs(float(summary.get("requested_clock_period_ns", -1)) - period_ns) < 1e-9
    )

    gds = summary.get("gds_output") or {}
    gds_path = Path(str(gds.get("path") or ""))
    if not gds_path.is_absolute():
        gds_path = run_root / "workspace" / gds_path
    checks["final GDS exists and matches its manifest"] = (
        gds_path.is_file()
        and gds.get("size_bytes") == gds_path.stat().st_size
        and gds.get("sha256") == _sha256(gds_path)
    )

    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise RuntimeError("Run evidence validation failed: " + "; ".join(failed))
    return summary


def _physical_stage_started(run_root: Path, manifest: dict[str, Any]) -> bool:
    if isinstance(manifest.get("physical_pnr_started"), bool):
        return manifest["physical_pnr_started"]
    log_path = run_root / "flow.log"
    if not log_path.is_file():
        return False
    return "STEP 4" in log_path.read_text(encoding="utf-8", errors="replace")


def _run_one(
    experiment_root: Path,
    design: str,
    frequency_mhz: int,
    *,
    dry_run: bool = False,
    resume: bool = False,
    deterministic: bool = False,
    gemini_model: str = "gemini-3.6-flash",
    run_tag: str = "",
    orfs_timeout_minutes: int = 90,
) -> Path:
    if not 1 <= orfs_timeout_minutes <= 24 * 60:
        raise ValueError("orfs_timeout_minutes must be between 1 and 1440")
    settings = DESIGNS[design]
    design_root = experiment_root / design
    rtl_root = design_root / "rtl"
    source_sdc = design_root / "constraints.sdc"
    if not rtl_root.is_dir() or not source_sdc.is_file():
        raise FileNotFoundError(f"Missing prepared inputs for {design}: {rtl_root} or {source_sdc}")
    if not _source_manifest(rtl_root):
        raise ValueError(f"No Verilog or SystemVerilog sources found under {rtl_root}")

    period_ns = 1000.0 / frequency_mhz
    run_name = f"{design}_{frequency_mhz}mhz"
    if run_tag:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", run_tag):
            raise ValueError("run_tag must be a short lowercase label containing letters, numbers, _ or -")
        run_name = f"{run_name}_{run_tag}"
    run_root = experiment_root / "outputs" / "paper_runs" / run_name
    workspace = run_root / "workspace"
    input_root = run_root / "inputs"
    manifest_path = run_root / "run_manifest.json"
    if run_root.exists():
        if resume and manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("design") != design or manifest.get("frequency_mhz") != frequency_mhz:
                raise ValueError(f"Run manifest does not match requested matrix entry: {manifest_path}")
            recorded_mode = str(manifest.get("optimization_mode") or (
                "deterministic" if manifest.get("llm_required") is False else "gemini"
            )).lower()
            requested_mode = "deterministic" if deterministic else "gemini"
            if recorded_mode != requested_mode:
                raise ValueError(
                    f"Requested optimization mode differs from immutable run manifest: "
                    f"{recorded_mode!r} != {requested_mode!r}"
                )
            if manifest.get("orfs_timeout_minutes", DEFAULT_ORFS_TIMEOUT_MINUTES) != orfs_timeout_minutes:
                raise ValueError(
                    f"Requested ORFS timeout differs from the immutable run manifest: {manifest_path}"
                )
            if manifest.get("status") == "completed":
                _completed_summary(run_root, settings["top"], period_ns)
                print(f"[SKIP] {run_name}: validated completed run", flush=True)
                return run_root
            if manifest.get("status") == "failed":
                if _physical_stage_started(run_root, manifest):
                    raise FileExistsError(
                        f"Physical PnR already started in this failed run; preserve its evidence and inspect it: {run_root}"
                    )
                old_log = run_root / "flow.log"
                if old_log.is_file():
                    attempt = int(manifest.get("attempt_count", 1))
                    archived_log = run_root / f"flow_attempt_{attempt}.log"
                    if not archived_log.exists():
                        old_log.replace(archived_log)
                    manifest.setdefault("attempt_history", []).append({
                        "status": "failed_before_physical_pnr",
                        "process_exit_code": manifest.get("process_exit_code"),
                        "log": archived_log.name,
                        "finished_at_utc": manifest.get("finished_at_utc"),
                    })
                manifest["attempt_count"] = int(manifest.get("attempt_count", 1)) + 1
                manifest["status"] = "running"
                manifest["started_at_utc"] = datetime.now(timezone.utc).isoformat()
            elif manifest.get("status") == "prepared":
                if not dry_run:
                    manifest["attempt_count"] = max(1, int(manifest.get("attempt_count") or 0))
                    manifest["status"] = "running"
                    manifest["started_at_utc"] = datetime.now(timezone.utc).isoformat()
            elif manifest.get("status") == "running":
                # A runner may exit after OpenROAD completed but before it
                # could validate and finalize the matrix manifest. Recover only
                # from a fully validated summary; never relaunch physical PnR.
                try:
                    summary = _completed_summary(run_root, settings["top"], period_ns)
                except RuntimeError as exc:
                    if _physical_stage_started(run_root, manifest):
                        raise FileExistsError(
                            "A physical run started but its final evidence did not validate; "
                            f"preserving it for inspection: {run_root}"
                        ) from exc
                    old_log = run_root / "flow.log"
                    if old_log.is_file():
                        attempt = int(manifest.get("attempt_count", 1))
                        archived_log = run_root / f"flow_attempt_{attempt}.log"
                        suffix = 2
                        while archived_log.exists():
                            archived_log = run_root / f"flow_attempt_{attempt}_{suffix}.log"
                            suffix += 1
                        old_log.replace(archived_log)
                        manifest.setdefault("attempt_history", []).append({
                            "status": "failed_before_physical_pnr",
                            "failure_reason": str(exc),
                            "log": archived_log.name,
                            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
                        })
                    manifest["attempt_count"] = int(manifest.get("attempt_count", 1)) + 1
                    manifest["failure_reason"] = str(exc)
                    manifest["status"] = "running"
                    manifest["started_at_utc"] = datetime.now(timezone.utc).isoformat()
                    manifest["software_revision"] = subprocess.run(
                        ["git", "-C", str(PROJECT_ROOT), "rev-parse", "HEAD"],
                        check=False, capture_output=True, text=True,
                    ).stdout.strip() or None
                    manifest["software_source_hashes"] = _software_manifest()
                    _record_optimization_mode(
                        manifest, deterministic=deterministic, gemini_model=gemini_model
                    )
                    _write_json(manifest_path, manifest)
                else:
                    summary_source = workspace / "gli_flow_runs" / settings["top"] / "gli_flow_summary.json"
                    shutil.copy2(summary_source, run_root / "gli_flow_summary.json")
                    manifest["status"] = "completed"
                    manifest["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
                    manifest["physical_pnr_completed"] = summary.get("physical_pnr_completed")
                    manifest["physical_pnr_started"] = True
                    manifest["timing_closed_physical"] = summary.get("timing_closed_physical")
                    manifest["signoff_status"] = summary.get("signoff_status")
                    manifest["gds_output"] = summary.get("gds_output")
                    manifest["real_trajectory_count"] = len(summary.get("real_trajectory") or [])
                    manifest["llm_model"] = summary.get("llm_provider")
                    manifest["completion_recovered"] = True
                    _write_json(manifest_path, manifest)
                    print(
                        f"[RECOVERED] {run_name}: completed physical evidence validated; no rerun",
                        flush=True,
                    )
                    return run_root
            else:
                raise FileExistsError(
                    f"Run directory has status {manifest.get('status')!r}; only prepared or pre-physical failed runs can resume: {run_root}"
                )
            staged_rtl = input_root / "rtl"
            staged_sdc = input_root / "constraints.sdc"
            if (
                not staged_rtl.is_dir()
                or _source_manifest(staged_rtl) != manifest.get("source_inputs")
                or not staged_sdc.is_file()
                or _sha256(staged_sdc) != manifest.get("run_sdc_sha256")
            ):
                raise ValueError(f"Prepared input hashes changed; refusing to resume {run_root}")
            if not (workspace / ".gli_flow_config").is_file():
                raise FileNotFoundError(f"Prepared WSL flow config is missing: {workspace / '.gli_flow_config'}")
            manifest["software_revision"] = subprocess.run(
                ["git", "-C", str(PROJECT_ROOT), "rev-parse", "HEAD"],
                check=False, capture_output=True, text=True,
            ).stdout.strip() or None
            manifest["software_source_hashes"] = _software_manifest()
            _record_optimization_mode(
                manifest, deterministic=deterministic, gemini_model=gemini_model
            )
            if not dry_run:
                _write_json(manifest_path, manifest)
        else:
            raise FileExistsError(
                f"Run directory already exists and will not be overwritten: {run_root}. "
                "Use --resume for a prepared run or archive the incomplete directory first."
            )
    else:
        run_root.mkdir(parents=True)
        staged_rtl = input_root / "rtl"
        input_root.mkdir(parents=True)
        workspace.mkdir(parents=True)
        shutil.copytree(rtl_root, staged_rtl)
        staged_sdc = input_root / "constraints.sdc"
        _make_sdc(source_sdc, staged_sdc, settings["clock_port"], period_ns)
        shutil.copy2(PROJECT_ROOT / ".gli_flow_config", workspace / ".gli_flow_config")

        commit = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "rev-parse", "HEAD"],
            check=False, capture_output=True, text=True,
        )
        manifest = {
            "schema_version": 1,
            "status": "prepared" if dry_run else "running",
            "design": design,
            "top_module": settings["top"],
            "clock_port": settings["clock_port"],
            "frequency_mhz": frequency_mhz,
            "clock_period_ns": period_ns,
            "platform": "sky130hd",
            "max_optimization_iterations": 5,
            "fixed_iterations": True,
            "orfs_timeout_minutes": orfs_timeout_minutes,
            "run_tag": run_tag or None,
            "attempt_count": 0 if dry_run else 1,
            "docker_used": False,
            "backend": "WSL native OpenROAD-flow-scripts",
            "software_revision": commit.stdout.strip() if commit.returncode == 0 else None,
            "software_source_hashes": _software_manifest(),
            "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
            "source_inputs": _source_manifest(staged_rtl),
            "source_sdc_sha256": _sha256(source_sdc),
            "run_sdc_sha256": _sha256(staged_sdc),
            "generated_workspace": str(workspace),
        }
        _record_optimization_mode(
            manifest, deterministic=deterministic, gemini_model=gemini_model
        )
        _write_json(manifest_path, manifest)
    if dry_run:
        print(f"[READY] {run_name}: {len(manifest['source_inputs'])} RTL/header files; SDC {period_ns:.3f} ns", flush=True)
        return run_root

    command = [
        sys.executable,
        str(PROJECT_ROOT / "gli_flow.py"),
        str(staged_rtl),
        "--top", settings["top"],
        "--clock", f"{period_ns:.3f}",
        "--clock-port", settings["clock_port"],
        "--sdc", str(staged_sdc),
        "--platform", "sky130hd",
        "--max-iter", "5",
        "--fixed-iterations",
        "--work-root", str(workspace),
    ]
    command.append("--no-ai" if deterministic else "--require-llm")
    # The command and manifest contain paths only; credentials remain in the
    # ignored project .env and are loaded by the GLI LLM client.
    _write_json(run_root / "command.json", {
        "argv": command,
        "cwd": str(PROJECT_ROOT),
        "optimization_mode": "deterministic" if deterministic else "gemini",
        "proposal_source": "deterministic" if deterministic else f"gemini/{gemini_model}",
        "orfs_timeout_minutes": orfs_timeout_minutes,
    })
    log_path = run_root / "flow.log"
    print(
        f"[START] {run_name}: physical run at {period_ns:.3f} ns, five optimization iterations "
        f"({ 'deterministic' if deterministic else f'Gemini {gemini_model}' })",
        flush=True,
    )
    run_environment = os.environ.copy()
    if deterministic:
        run_environment.pop("GLI_LLM_PROVIDER", None)
        run_environment.pop("GLI_GEMINI_MODEL", None)
        run_environment.pop("AICREDITS_API_KEY", None)
        run_environment.pop("GEMINI_API_KEY", None)
    else:
        run_environment["GLI_LLM_PROVIDER"] = "gemini"
        run_environment["GLI_GEMINI_MODEL"] = gemini_model
    run_environment["GLI_ORFS_TIMEOUT_MINUTES"] = str(orfs_timeout_minutes)
    with log_path.open("w", encoding="utf-8", newline="") as log:
        process = subprocess.Popen(
            command,
            cwd=PROJECT_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=run_environment,
            bufsize=1,
        )
        assert process.stdout is not None
        for line in process.stdout:
            log.write(line)
            log.flush()
            if any(token in line for token in (
                "STEP 1", "STEP 2", "STEP 3", "STEP 4", "STEP 5",
                "Iteration ", "OpenROAD:", "WNS=", "TIMING CLOSED",
                "TIMING MET", "Final GDSII:", "Summary:", "Error:",
            )):
                print(line.rstrip(), flush=True)
        return_code = process.wait()
    if return_code != 0:
        manifest["status"] = "failed"
        manifest["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        manifest["process_exit_code"] = return_code
        manifest["physical_pnr_started"] = _physical_stage_started(
            run_root,
            {"physical_pnr_started": "STEP 4" in log_path.read_text(encoding="utf-8", errors="replace")},
        )
        _write_json(manifest_path, manifest)
        raise RuntimeError(f"{run_name} exited with status {return_code}; inspect {log_path}")

    summary = _completed_summary(run_root, settings["top"], period_ns)
    summary_source = workspace / "gli_flow_runs" / settings["top"] / "gli_flow_summary.json"
    shutil.copy2(summary_source, run_root / "gli_flow_summary.json")
    manifest["status"] = "completed"
    manifest["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    manifest["physical_pnr_completed"] = summary.get("physical_pnr_completed")
    manifest["physical_pnr_started"] = True
    manifest["timing_closed_physical"] = summary.get("timing_closed_physical")
    manifest["signoff_status"] = summary.get("signoff_status")
    manifest["gds_output"] = summary.get("gds_output")
    manifest["real_trajectory_count"] = len(summary.get("real_trajectory") or [])
    manifest["llm_model"] = summary.get("llm_provider")
    _write_json(manifest_path, manifest)
    print(
        f"[DONE] {run_name}: physical trajectory validated; "
        f"timing_closed={summary.get('timing_closed_physical')}; GDS recorded",
        flush=True,
    )
    return run_root


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--experiment-root", type=Path, required=True,
        help="Prepared experiment directory containing uart/, ibex/, and picorv32/ inputs",
    )
    parser.add_argument("--dry-run", action="store_true", help="Prepare and verify inputs without invoking tools")
    parser.add_argument("--resume", action="store_true", help="Skip completed, revalidated matrix entries")
    parser.add_argument(
        "--deterministic", action="store_true",
        help="Use GLI's deterministic proposal engine; no external model request is made",
    )
    parser.add_argument(
        "--run-tag", default="",
        help="Optional label appended to each output directory, useful for preserving earlier attempts",
    )
    parser.add_argument(
        "--gemini-model",
        choices=("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"),
        default="gemini-3.6-flash",
        help="Gemini model used consistently across all matrix runs",
    )
    parser.add_argument(
        "--orfs-timeout-minutes", type=int, default=90,
        help="Maximum wall time for each native ORFS PnR run (default: 90 minutes)",
    )
    parser.add_argument(
        "--design", choices=("uart", "ibex", "picorv32", "both", "all"), default="all",
        help="Select one design; both selects the original UART/Ibex pair and all selects all three",
    )
    parser.add_argument(
        "--frequency", choices=("50", "100", "both"), default="both",
        help="Run 50 MHz, 100 MHz, or both targets",
    )
    args = parser.parse_args()
    experiment_root = args.experiment_root.expanduser().resolve()
    if not experiment_root.is_dir():
        parser.error(f"experiment root does not exist: {experiment_root}")
    if args.design == "all":
        designs = list(DESIGNS)
    elif args.design == "both":
        designs = ["uart", "ibex"]
    else:
        designs = [args.design]
    frequencies = list(FREQUENCIES_MHZ) if args.frequency == "both" else [int(args.frequency)]
    runs = []
    for design in designs:
        for frequency in frequencies:
            runs.append(_run_one(
                experiment_root,
                design,
                frequency,
                dry_run=args.dry_run,
                resume=args.resume,
                deterministic=args.deterministic,
                gemini_model=args.gemini_model,
                run_tag=args.run_tag,
                orfs_timeout_minutes=args.orfs_timeout_minutes,
            ))

    if not args.dry_run:
        matrix_manifest = {
            "schema_version": 1,
            "status": "completed",
            "designs": designs,
            "frequencies_mhz": frequencies,
            "optimization_iterations_per_run": 5,
            "optimization_mode": "deterministic" if args.deterministic else "gemini",
            "run_tag": args.run_tag or None,
            "physical_runs": len(runs),
            "docker_used": False,
            "llm_model": None if args.deterministic else args.gemini_model,
            "run_directories": [str(path) for path in runs],
            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        _write_json(
            experiment_root / "outputs" / "paper_runs" / "matrix_manifest.json",
            matrix_manifest,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

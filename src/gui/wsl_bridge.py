"""Small JSON-lines bridge used by the Windows desktop client.

This module intentionally uses only the Python standard library so it can
start before the project's WSL dependencies have been installed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
REQUIRED_MODULES = {
    "yaml": "PyYAML",
    "networkx": "networkx",
    "numpy": "numpy",
    "click": "click",
}

_active_child: subprocess.Popen[str] | None = None
_cancel_requested = False


def _venv_directory() -> Path:
    return PROJECT_ROOT / ".venv"


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        # A Windows test or utility may inspect a WSL virtualenv symlink that
        # NTFS cannot resolve. Treat it as unavailable and keep searching.
        return False


def emit(event: str, **payload: Any) -> None:
    message = {"event": event, **payload}
    print(json.dumps(message, ensure_ascii=False, separators=(",", ":")), flush=True)


def _python_executable() -> str:
    project_python = _venv_directory() / "bin" / "python"
    if _is_file(project_python):
        return str(project_python)

    # A packaged app may be built inside the source checkout (for example,
    # dist/GLI-Flow). Reuse that checkout's ready WSL environment instead of
    # making the user install a second copy of the backend dependencies.
    for parent in PROJECT_ROOT.parents:
        parent_python = parent / ".venv" / "bin" / "python"
        if (
            _is_file(parent_python)
            and _is_file(parent / "pyproject.toml")
            and _is_file(parent / "gli_flow.py")
        ):
            return str(parent_python)

    return shutil.which("python3") or sys.executable


def _read_dotenv_configuration() -> dict[str, str]:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return {}
    settings: dict[str, str] = {}
    try:
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            name, _, value = stripped.partition("=")
            name = name.strip()
            value = value.strip().strip("'\"")
            if name in {"AICREDITS_API_KEY", "GEMINI_API_KEY", "GLI_LLM_PROVIDER"} and value:
                settings[name] = value
    except OSError:
        pass
    return settings


def _orfs_directory() -> Path | None:
    config = PROJECT_ROOT / ".gli_flow_config"
    if config.is_file():
        try:
            for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                key, value = (part.strip() for part in line.split("=", 1))
                if key == "ORFS_DIR" and value:
                    candidate = Path(value).expanduser()
                    if candidate.is_dir() and (candidate / "flow").is_dir():
                        return candidate
        except OSError:
            pass

    candidates = (
        Path("/mnt/d/vlsi_tools/OpenROAD-flow-scripts"),
        PROJECT_ROOT / "OpenROAD-flow-scripts",
        PROJECT_ROOT.parent / "OpenROAD-flow-scripts",
        Path.home() / "OpenROAD-flow-scripts",
        Path("/opt/OpenROAD-flow-scripts"),
    )
    return next((path for path in candidates if path.is_dir() and (path / "flow").is_dir()), None)


def _runner_settings() -> dict[str, str]:
    settings: dict[str, str] = {}
    config = PROJECT_ROOT / ".gli_flow_config"
    if not config.is_file():
        return settings
    try:
        for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            key, value = (part.strip() for part in line.split("=", 1))
            settings[key] = value
    except OSError:
        pass
    return settings


def _tool_path(name: str, override: str, fallback: str) -> str:
    fallback_path = Path(fallback).expanduser()
    candidate = override or (fallback if fallback_path.is_file() else shutil.which(name) or fallback)
    path = Path(candidate).expanduser()
    return str(path) if path.is_file() else ""


def _tool_version(command: list[str]) -> str:
    try:
        result = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = (result.stdout or result.stderr).strip().splitlines()
    return lines[0].strip() if result.returncode == 0 and lines else ""


def _probe() -> int:
    python = _python_executable()
    probe_code = r"""
import importlib.util, json, sys
modules = __MODULES__
missing = [name for name in modules if importlib.util.find_spec(name) is None]
print(json.dumps({"version": list(sys.version_info[:3]), "missing_modules": missing}))
""".replace("__MODULES__", repr(list(REQUIRED_MODULES)))

    try:
        result = subprocess.run(
            [python, "-c", probe_code],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        python_data = json.loads(result.stdout.strip().splitlines()[-1]) if result.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, IndexError):
        python_data = {}

    version = python_data.get("version", [])
    version_ok = len(version) >= 2 and tuple(version[:2]) >= (3, 10)
    missing_modules = python_data.get("missing_modules", list(REQUIRED_MODULES))

    orfs_dir = _orfs_directory()
    runner_settings = _runner_settings()
    openroad_override = runner_settings.get("OPENROAD_EXE", "")
    yosys_override = runner_settings.get("YOSYS_EXE", "")
    openroad_path = _tool_path("openroad", openroad_override, "/usr/local/bin/openroad")
    yosys_path = _tool_path("yosys", yosys_override, "/mnt/d/vlsi_tools/yosys/yosys")
    openroad_version = _tool_version([openroad_path, "-version"]) if openroad_path else ""
    yosys_version = _tool_version([yosys_path, "-V"]) if yosys_path else ""
    yosys_match = re.search(r"Yosys\s+(\d+)\.(\d+)", yosys_version)
    yosys_version_ok = bool(yosys_match and tuple(map(int, yosys_match.groups())) >= (0, 58))
    platform = runner_settings.get("PLATFORM", "sky130hd")
    platform_dir = orfs_dir / "flow" / "platforms" / platform if orfs_dir else Path()
    physical_missing = []
    if not orfs_dir:
        physical_missing.append("ORFS source tree")
    elif not platform_dir.is_dir():
        physical_missing.append(f"ORFS {platform} platform")
    if not openroad_version:
        physical_missing.append("runnable OpenROAD")
    if not yosys_path:
        physical_missing.append("Yosys")
    elif not yosys_version_ok:
        physical_missing.append("Yosys 0.58 or newer")
    if not shutil.which("make"):
        physical_missing.append("GNU Make")
    if platform.startswith("sky130"):
        platform_libs = list((platform_dir / "lib").glob("*.lib")) if platform_dir.is_dir() else []
        platform_lefs = (
            list((platform_dir / "lef").glob("*.lef"))
            + list((platform_dir / "lef").glob("*.tlef"))
            if platform_dir.is_dir() else []
        )
        platform_gds = list((platform_dir / "gds").glob("*.gds")) if platform_dir.is_dir() else []
        real_libs = [
            path for path in platform_libs
            if not any(token in path.name.lower() for token in ("dummy", "fakeram", "io"))
        ]
        pdk_ready = bool(
            (platform_dir / "config.mk").is_file()
            and real_libs
            and any(path.suffix.lower() == ".tlef" or "tech" in path.name.lower() for path in platform_lefs)
            and any("merged" in path.name.lower() for path in platform_lefs)
            and platform_gds
        )
    else:
        platform_libs = list((platform_dir / "lib").glob("*.lib")) if platform_dir.is_dir() else []
        platform_lefs = list((platform_dir / "lef").glob("*.lef")) if platform_dir.is_dir() else []
        pdk_ready = bool(
            (platform_dir / "config.mk").is_file()
            and any("fakeram" not in path.name.lower() for path in platform_libs)
            and any("tech" in path.name.lower() for path in platform_lefs)
            and any("macro" in path.name.lower() for path in platform_lefs)
        )
    if not pdk_ready:
        physical_missing.append(f"{platform} timing/physical library files")
    physical_ready = not physical_missing
    dotenv_settings = _read_dotenv_configuration()
    available_keys = {
        name
        for name in ("AICREDITS_API_KEY", "GEMINI_API_KEY")
        if os.environ.get(name) or dotenv_settings.get(name)
    }
    provider_preference = (
        os.environ.get("GLI_LLM_PROVIDER")
        or dotenv_settings.get("GLI_LLM_PROVIDER", "auto")
    ).strip().lower()
    if provider_preference in {"gemini", "google", "native_gemini"}:
        llm_provider = "Google Gemini"
        llm_configured = "GEMINI_API_KEY" in available_keys
    elif provider_preference in {"aicredits", "aicredits.in"}:
        llm_provider = "AICredits.in"
        llm_configured = "AICREDITS_API_KEY" in available_keys
    elif "AICREDITS_API_KEY" in available_keys:
        llm_provider = "AICredits.in"
        llm_configured = True
    elif "GEMINI_API_KEY" in available_keys:
        llm_provider = "Google Gemini"
        llm_configured = True
    else:
        llm_provider = "No provider configured"
        llm_configured = False

    emit(
        "probe",
        project_root=str(PROJECT_ROOT),
        python_executable=python,
        python_version=".".join(str(part) for part in version) if version else "unavailable",
        python_ready=bool(version_ok and not missing_modules),
        missing_modules=[REQUIRED_MODULES.get(name, name) for name in missing_modules],
        orfs_dir=str(orfs_dir) if orfs_dir else "",
        openroad_path=openroad_path,
        yosys_path=yosys_path,
        openroad_version=openroad_version,
        yosys_version=yosys_version,
        platform=platform,
        native_tools_available=bool(openroad_version and yosys_version_ok and shutil.which("make")),
        physical_missing=physical_missing,
        physical_ready=physical_ready,
        llm_configured=llm_configured,
        llm_provider=llm_provider,
    )
    return 0


def _forward_child(command: list[str], *, summary_before: dict[str, tuple[int, int]] | None = None) -> int:
    global _active_child

    try:
        child = subprocess.Popen(
            command,
            cwd=PROJECT_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except OSError as exc:
        emit("error", message=f"Could not start backend command: {exc}")
        return 1

    _active_child = child
    if _cancel_requested:
        _terminate_child(child)

    if child.stdout is not None:
        for line in child.stdout:
            emit("log", text=line.rstrip("\r\n"))

    return_code = child.wait()
    _active_child = None
    emit("child_finished", returncode=return_code)
    if summary_before is not None:
        _emit_new_summary(summary_before)
    return return_code


def _terminate_child(child: subprocess.Popen[str]) -> None:
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            child.terminate()
        except OSError:
            pass


def _handle_sigterm(_signum: int, _frame: Any) -> None:
    global _cancel_requested
    _cancel_requested = True
    if _active_child is not None:
        _terminate_child(_active_child)


def _summary_candidates() -> list[Path]:
    candidates: list[Path] = []
    run_root = PROJECT_ROOT / "gli_flow_runs"
    results_root = PROJECT_ROOT / "results"
    if run_root.is_dir():
        candidates.extend(run_root.glob("*/gli_flow_summary.json"))
    if results_root.is_dir():
        candidates.extend(results_root.glob("*_summary.json"))
    return candidates


def _summary_mtimes() -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    for path in _summary_candidates():
        try:
            stat = path.stat()
        except OSError:
            continue
        result[str(path)] = (stat.st_mtime_ns, stat.st_size)
    return result


def _timing_report_evidence(summary: dict[str, Any]) -> tuple[str, str]:
    """Read the report referenced by this run's summary for GUI visualization."""
    candidates: list[str] = []
    trajectory = summary.get("real_trajectory")
    if isinstance(trajectory, list):
        for record in reversed(trajectory):
            if not isinstance(record, dict):
                continue
            evidence = record.get("timing_report")
            if not isinstance(evidence, dict):
                continue
            for key in ("snapshot_path", "source_path"):
                value = evidence.get(key)
                if isinstance(value, str) and value.strip():
                    candidates.append(value.strip())
    input_report = summary.get("input_report")
    if isinstance(input_report, str) and input_report.strip():
        candidates.append(input_report.strip())

    for candidate in candidates:
        path = Path(candidate).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        try:
            if not path.is_file():
                continue
            with path.open("rb") as report_file:
                raw = report_file.read(2 * 1024 * 1024)
            return raw.decode("utf-8", errors="replace"), str(path.resolve())
        except OSError:
            continue
    return "", ""


def _emit_new_summary(previous: dict[str, tuple[int, int]]) -> None:
    changed: list[tuple[float, Path]] = []
    for path in _summary_candidates():
        try:
            stat = path.stat()
        except OSError:
            continue
        state = (stat.st_mtime_ns, stat.st_size)
        if previous.get(str(path)) != state:
            changed.append((stat.st_mtime, path))
    if not changed:
        return

    run_summaries = [item for item in changed if item[1].name == "gli_flow_summary.json"]
    _, path = max(run_summaries or changed, key=lambda item: item[0])
    try:
        summary = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        emit("warning", message=f"Run completed, but its summary could not be read: {exc}")
        return
    timing_report_text, timing_report_path = _timing_report_evidence(summary)

    artifacts: list[dict[str, str]] = []
    artifact_paths: set[str] = set()
    artifact_suffixes = {
        ".json", ".sdc", ".tcl", ".mk", ".txt", ".md", ".rpt", ".odb",
        ".def", ".gds", ".sdf", ".sh",
    }
    try:
        for item in path.parent.rglob("*"):
            if len(artifacts) >= 1500:
                break
            if not item.is_file() or item.suffix.lower() not in artifact_suffixes:
                continue
            resolved = str(item.resolve())
            artifact_paths.add(resolved)
            artifacts.append({"name": item.relative_to(path.parent).as_posix(), "path": resolved})
    except OSError:
        pass

    # ORFS keeps the final layout database and GDS outside the GLI snapshot
    # directory. Surface those real outputs in the desktop client's artifact
    # list when this run produced them.
    toolchain = summary.get("physical_toolchain")
    platform = summary.get("physical_platform")
    nickname = summary.get("orfs_design_nickname")
    if isinstance(toolchain, dict) and platform and nickname:
        orfs_root = toolchain.get("orfs_directory")
        if isinstance(orfs_root, str) and orfs_root:
            result_base = Path(orfs_root) / "flow" / "results" / str(platform) / str(nickname) / "base"
            for filename in ("6_final.gds", "6_final.def", "6_final.odb", "5_route.odb", "6_final.sdf"):
                candidate = result_base / filename
                try:
                    if candidate.is_file():
                        resolved = str(candidate.resolve())
                        if resolved not in artifact_paths:
                            artifacts.append({"name": f"ORFS results/{filename}", "path": resolved})
                            artifact_paths.add(resolved)
                except OSError:
                    continue

    artifacts.sort(key=lambda item: item["name"].lower())

    emit(
        "summary",
        summary=summary,
        summary_path=str(path.resolve()),
        artifacts=artifacts,
        timing_report_text=timing_report_text,
        timing_report_path=timing_report_path,
    )


def _run(args: list[str]) -> int:
    if len(args) < 2:
        emit("error", message="Run command requires an input kind and path.")
        return 2

    kind, input_path, *options = args
    if kind not in {"report", "rtl"}:
        emit("error", message=f"Unsupported input kind: {kind}")
        return 2

    cli = [str(PROJECT_ROOT / "gli_flow.py"), input_path]
    cli.extend(options)

    python = _python_executable()
    summary_before = _summary_mtimes()
    emit("started", pid=os.getpid(), mode=kind)
    return _forward_child([python, "-u", *cli], summary_before=summary_before)


def _setup() -> int:
    emit("started", pid=os.getpid(), mode="setup")
    venv = _venv_directory()
    try:
        venv.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        emit("error", message=f"Could not prepare the project environment directory: {exc}")
        return 1

    result = _forward_child(["python3", "-m", "venv", str(venv)])
    if result != 0:
        emit(
            "warning",
            message="WSL could not create a virtual environment. On Ubuntu, install python3-venv and retry.",
        )
        return result

    return _forward_child(
        [str(venv / "bin" / "python"), "-m", "pip", "install", "-e", "."]
    )


def main() -> int:
    if not PROJECT_ROOT.is_dir():
        emit("error", message=f"Project directory not found: {PROJECT_ROOT}")
        return 2

    signal.signal(signal.SIGTERM, _handle_sigterm)
    command, *args = sys.argv[1:]
    if command == "probe":
        return _probe()
    if command == "run":
        return _run(args)
    if command == "setup":
        return _setup()

    emit("error", message="Expected one of: probe, run, setup.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

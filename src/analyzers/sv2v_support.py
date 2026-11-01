"""Use sv2v for SystemVerilog package imports unsupported by the Yosys frontend."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


_PACKAGE_IMPORT = re.compile(r"\bimport\s+[A-Za-z_$][\w$]*\s*::\s*\*\s*;")


def has_wildcard_package_import(rtl_files: list[str | Path]) -> bool:
    """Return true when a source uses a package wildcard import."""
    for path in rtl_files:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        text = re.sub(r"(?m)//.*$", "", text)
        if _PACKAGE_IMPORT.search(text):
            return True
    return False


def _resolve_sv2v() -> str | None:
    explicit = os.environ.get("SV2V_EXE", "").strip()
    candidates = [explicit] if explicit else []
    config_path = Path(__file__).resolve().parents[2] / ".gli_flow_config"
    if config_path.is_file():
        for line in config_path.read_text(encoding="utf-8", errors="replace").splitlines():
            key, separator, value = line.strip().partition("=")
            if separator and key.strip() == "SV2V_EXE" and value.strip():
                candidates.append(value.strip())
                break
    candidates.append(shutil.which("sv2v") or "")
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(candidate) or candidate
        if Path(resolved).is_file():
            return str(Path(resolved).resolve())
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def convert_wildcard_package_rtl(
    rtl_files: list[str | Path],
    top_module: str,
    output_parent: str | Path,
) -> tuple[list[Path], dict[str, Any] | None]:
    """Convert a package-import design to per-module Verilog files with sv2v.

    ``output_parent`` is the caller-owned scratch/evidence directory. A unique
    subdirectory is created so existing run evidence is never overwritten.
    ``None`` metadata means the source set needs no conversion.
    """
    paths = [Path(path).resolve() for path in rtl_files]
    if not has_wildcard_package_import(paths):
        return paths, None

    executable = _resolve_sv2v()
    if not executable:
        raise RuntimeError(
            "SystemVerilog package wildcard imports require sv2v for Yosys. "
            "Install sv2v in the WSL environment or set SV2V_EXE."
        )

    parent = Path(output_parent).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    output_dir = Path(tempfile.mkdtemp(prefix="sv2v_", dir=parent))
    package_files = []
    other_files = []
    for path in paths:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RuntimeError(f"Cannot read SystemVerilog source {path}: {exc}") from exc
        (package_files if re.search(r"\bpackage\s+[A-Za-z_$][\w$]*\s*;", source) else other_files).append(path)
    ordered_inputs = [*package_files, *other_files]
    include_dirs = sorted({path.parent for path in paths}, key=lambda item: item.as_posix())
    command = [executable, "-D", "SYNTHESIS"]
    for include_dir in include_dirs:
        command.extend(["-I", str(include_dir)])
    command.extend([f"--top={top_module}", f"--write={output_dir}"])
    command.extend(str(path) for path in ordered_inputs)
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"sv2v conversion failed to run: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "no diagnostic returned").strip()
        raise RuntimeError(f"sv2v conversion failed: {detail[-4000:]}")

    converted = sorted(output_dir.glob("*.v"), key=lambda item: item.name.casefold())
    top_pattern = re.compile(rf"\bmodule\s+(?:automatic\s+)?{re.escape(top_module)}\b")
    if not converted or not any(top_pattern.search(path.read_text(encoding="utf-8", errors="replace")) for path in converted):
        raise RuntimeError(f"sv2v produced no Verilog module for top {top_module!r}")

    version = subprocess.run(
        [executable, "--version"], capture_output=True, text=True, timeout=15, check=False
    )
    metadata = {
        "tool": "sv2v",
        "executable": executable,
        "version": (version.stdout or version.stderr).strip() or "unknown",
        "defines": ["SYNTHESIS"],
        "top_module": top_module,
        "output_directory": str(output_dir),
        "source_files": [
            {"path": str(path), "size_bytes": path.stat().st_size, "sha256": _sha256(path)}
            for path in paths
        ],
        "converted_files": [
            {"path": str(path), "size_bytes": path.stat().st_size, "sha256": _sha256(path)}
            for path in converted
        ],
    }
    return converted, metadata

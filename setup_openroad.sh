#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VLSI_TOOLS_DIR="${GLI_VLSI_TOOLS_DIR:-/mnt/d/vlsi_tools}"
ORFS_DIR="${ORFS_DIR:-${VLSI_TOOLS_DIR}/OpenROAD-flow-scripts}"
OPENROAD_EXE="${OPENROAD_EXE:-}"
YOSYS_EXE="${YOSYS_EXE:-}"
PDK_ROOT="${PDK_ROOT:-}"
ORFS_PLATFORM="${ORFS_PLATFORM:-sky130hd}"

fail() {
  printf 'Setup failed: %s\n' "$1" >&2
  exit 1
}

if [[ -z "$OPENROAD_EXE" ]]; then
  OPENROAD_EXE="$(command -v openroad || true)"
fi
if [[ -z "$OPENROAD_EXE" && -x /usr/local/bin/openroad ]]; then
  OPENROAD_EXE=/usr/local/bin/openroad
fi
if [[ -z "$YOSYS_EXE" ]]; then
  YOSYS_EXE="$(command -v yosys || true)"
fi
if [[ -z "$YOSYS_EXE" && -x "${VLSI_TOOLS_DIR}/yosys/yosys" ]]; then
  YOSYS_EXE="${VLSI_TOOLS_DIR}/yosys/yosys"
fi
if [[ -z "$PDK_ROOT" && -d "${VLSI_TOOLS_DIR}/open_pdks/sky130" ]]; then
  PDK_ROOT="${VLSI_TOOLS_DIR}/open_pdks/sky130"
fi

[[ -n "$OPENROAD_EXE" && -x "$OPENROAD_EXE" ]] || fail "OpenROAD executable not found; set OPENROAD_EXE or add it to PATH."
[[ -n "$YOSYS_EXE" && -x "$YOSYS_EXE" ]] || fail "Yosys executable not found; set YOSYS_EXE or add it to PATH."
command -v make >/dev/null || fail "GNU Make is required in WSL."
command -v git >/dev/null || fail "Git is required in WSL."
command -v python3 >/dev/null || fail "Python 3 is required in WSL."

YOSYS_VERSION="$($YOSYS_EXE -V 2>&1 | head -n 1)"
if [[ ! "$YOSYS_VERSION" =~ Yosys[[:space:]]+([0-9]+)\.([0-9]+) ]] \
    || (( 10#${BASH_REMATCH[1]:-0} == 0 && 10#${BASH_REMATCH[2]:-0} < 67 )); then
  fail "Yosys >= 0.67 is required for the built-in Slang SystemVerilog frontend; found: $YOSYS_VERSION"
fi

if [[ ! -f "$ORFS_DIR/flow/Makefile" ]]; then
  mkdir -p "$(dirname "$ORFS_DIR")"
  git clone --depth 1 https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts.git "$ORFS_DIR"
fi

[[ -f "$ORFS_DIR/env.sh" ]] || fail "ORFS env.sh not found under $ORFS_DIR"
[[ -f "$ORFS_DIR/flow/Makefile" ]] || fail "ORFS flow Makefile not found under $ORFS_DIR"
PLATFORM_DIR="$ORFS_DIR/flow/platforms/$ORFS_PLATFORM"
[[ -d "$PLATFORM_DIR" ]] || fail "ORFS platform is missing: $ORFS_PLATFORM"
if [[ "$ORFS_PLATFORM" == sky130* ]]; then
  if [[ ! -f "$PLATFORM_DIR/config.mk" ]] \
      || ! compgen -G "$PLATFORM_DIR/lib/sky130_fd_sc_*__*.lib" >/dev/null \
      || ! compgen -G "$PLATFORM_DIR/lef/*.tlef" >/dev/null \
      || ! compgen -G "$PLATFORM_DIR/lef/*merged*.lef" >/dev/null \
      || ! compgen -G "$PLATFORM_DIR/gds/*.gds" >/dev/null; then
    printf 'Warning: ORFS %s timing/physical platform files are incomplete.\n' "$ORFS_PLATFORM"
  fi
else
  [[ -f "$PLATFORM_DIR/config.mk" ]] || fail "Platform config is missing: $PLATFORM_DIR/config.mk"
  compgen -G "$PLATFORM_DIR/lib/*.lib" >/dev/null || fail "Platform Liberty files are missing: $PLATFORM_DIR/lib"
  compgen -G "$PLATFORM_DIR/lef/*tech*.lef" >/dev/null || fail "Platform technology LEF is missing: $PLATFORM_DIR/lef"
  compgen -G "$PLATFORM_DIR/lef/*macro*.lef" >/dev/null || fail "Platform cell LEF is missing: $PLATFORM_DIR/lef"
fi

printf 'OpenROAD: '
"$OPENROAD_EXE" -version 2>&1 | head -n 1
printf 'Yosys: '
printf '%s\n' "$YOSYS_VERSION"
printf 'ORFS: %s\n' "$ORFS_DIR"
printf 'Platform: %s\n' "$ORFS_PLATFORM"
printf 'PDK root: %s\n' "$PDK_ROOT"

python3 - "$PROJECT_ROOT/.gli_flow_config" "$ORFS_DIR" "$OPENROAD_EXE" "$YOSYS_EXE" "$PDK_ROOT" "$ORFS_PLATFORM" <<'PY'
from pathlib import Path
import sys

config_path = Path(sys.argv[1])
updates = {
    "ORFS_DIR": sys.argv[2],
    "OPENROAD_EXE": sys.argv[3],
    "YOSYS_EXE": sys.argv[4],
    "PDK_ROOT": sys.argv[5],
    "PLATFORM": sys.argv[6],
}
lines = config_path.read_text(encoding="utf-8").splitlines() if config_path.exists() else []
kept = [
    line for line in lines
    if not ("=" in line and line.split("=", 1)[0].strip() in updates)
]
kept.extend(f"{key}={value}" for key, value in updates.items())
config_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
PY

if [[ ! -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
  python3 -m venv "$PROJECT_ROOT/.venv"
fi
"$PROJECT_ROOT/.venv/bin/python" -m pip install -e "$PROJECT_ROOT"

printf '\nNative WSL setup is ready.\n'
printf 'Run: %s/.venv/bin/python %s/gli_flow.py %s/examples/rtl/demo_counter.sv --top demo_counter --clock 10 --no-ai\n' \
  "$PROJECT_ROOT" "$PROJECT_ROOT" "$PROJECT_ROOT"

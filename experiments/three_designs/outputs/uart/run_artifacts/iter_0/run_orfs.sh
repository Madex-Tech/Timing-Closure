#!/bin/bash
# GLI-FLOW v2 — Manual run for iteration 0
set -e

# Tool paths
export YOSYS_EXE=/home/eashw/.local/gli-yosys-0.69/bin/yosys
export OPENROAD_EXE=/mnt/d/Projects/Timing-Closure/tools/openroad_local.sh
export QT_QPA_PLATFORM=offscreen

# Copy modified files to ORFS
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/designs/src/gli_uart_f7fc5feb73 /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/designs/sky130hd/gli_uart_f7fc5feb73
for source in "$SCRIPT_DIR"/src/*.sv "$SCRIPT_DIR"/src/*.v "$SCRIPT_DIR"/src/*.svh "$SCRIPT_DIR"/src/*.vh; do
  [ -f "$source" ] || continue
  cp "$source" /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/designs/src/gli_uart_f7fc5feb73/
done
cp "$SCRIPT_DIR"/config.mk /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/designs/sky130hd/gli_uart_f7fc5feb73/
cp "$SCRIPT_DIR"/constraint.sdc /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/designs/sky130hd/gli_uart_f7fc5feb73/

cd /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow
make DESIGN_CONFIG=designs/sky130hd/gli_uart_f7fc5feb73/config.mk clean_all
make DESIGN_CONFIG=designs/sky130hd/gli_uart_f7fc5feb73/config.mk

REPORT=reports/sky130hd/gli_uart_f7fc5feb73/base/6_finish.rpt
if [ -f "$REPORT" ]; then cat "$REPORT"; else echo "Final timing report not found: $REPORT"; fi
echo 'Final GDS: /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/results/sky130hd/gli_uart_f7fc5feb73/base/6_final.gds'
echo 'Routed ODB: /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/results/sky130hd/gli_uart_f7fc5feb73/base/5_route.odb'

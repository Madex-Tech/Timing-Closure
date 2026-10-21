export DESIGN_NAME = uart
export DESIGN_NICKNAME = gli_uart_f7fc5feb73
export PLATFORM    = sky130hd
export VERILOG_FILES = $(sort $(wildcard $(DESIGN_HOME)/src/$(DESIGN_NICKNAME)/*.sv)) $(sort $(wildcard $(DESIGN_HOME)/src/$(DESIGN_NICKNAME)/*.v))
export VERILOG_INCLUDE_DIRS = $(DESIGN_HOME)/src/$(DESIGN_NICKNAME)
export SDC_FILE      = $(DESIGN_HOME)/$(PLATFORM)/$(DESIGN_NICKNAME)/constraint.sdc

export CORE_UTILIZATION = 40
export TNS_END_PERCENT  = 100
export PLACE_DENSITY_LB_ADDON = 0.2

# GLI-Timing Closure project SDC
export SDC_FILE = /mnt/d/vlsi_tools/OpenROAD-flow-scripts-2024-12-15-pinned/flow/designs/sky130hd/gli_uart_f7fc5feb73/constraint.sdc
export SYNTH_MAX_FANOUT = 12
export SYNTH_STRATEGY = DELAY 0

# GLI-Flow comparison constraint set: 100 MHz nominal target.
current_design picorv32

create_clock -name core_clock -period 10.000 [get_ports clk]
set_clock_uncertainty -setup 0.200 [get_clocks core_clock]
set_clock_uncertainty -hold 0.100 [get_clocks core_clock]
set_clock_transition 0.100 [get_clocks core_clock]

set non_clock_inputs [all_inputs -no_clocks]
set_input_delay -max 1.000 -clock core_clock $non_clock_inputs
set_input_delay -min 0.200 -clock core_clock $non_clock_inputs
set_output_delay -max 1.000 -clock core_clock [all_outputs]
set_output_delay -min 0.200 -clock core_clock [all_outputs]
set_input_transition 0.100 $non_clock_inputs
set_load 0.050 [all_outputs]

# Reset is an operating-mode control, not a functional data path.
set_false_path -from [get_ports resetn]

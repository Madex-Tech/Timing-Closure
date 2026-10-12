create_clock -name core_clock -period 10.0 [get_ports clk]
set_input_delay 0.0 -clock core_clock [get_ports enable]
set_output_delay 0.0 -clock core_clock [get_ports {count[*]}]
set_false_path -from [get_ports rst_n]

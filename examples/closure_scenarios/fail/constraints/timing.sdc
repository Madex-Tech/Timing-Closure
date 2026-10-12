create_clock -name core_clock -period 1.0 [get_ports clk]
set_input_delay 0.0 -clock core_clock [get_ports {data_a[*] data_b[*]}]
set_output_delay 0.0 -clock core_clock [get_ports {result[*]}]

/* verilator lint_off UNUSEDSIGNAL */
/* verilator lint_off UNUSEDPARAM */
/* verilator lint_off VARHIDDEN */
/* verilator lint_off IMPORTSTAR */
/* verilator lint_off PINMISSING */

/* verilator lint_off UNUSEDSIGNAL */
/* verilator lint_off UNUSEDPARAM */
/* verilator lint_off VARHIDDEN */
/* verilator lint_off IMPORTSTAR */
/* verilator lint_off PINMISSING */`timescale 1ns / 1ps
module uart_top (
    input  logic        clk,
    input  logic        rst_n,
    input  logic        wb_cyc_i,
    input  logic        wb_stb_i,
    input  logic        wb_we_i,
    input  logic [3:0]  wb_sel_i,
    input  logic [31:0] wb_addr_i,
    input  logic [31:0] wb_wdata_i,
    output logic [31:0] wb_rdata_o,
    output logic        wb_ack_o,
    
    output logic        uart_tx_pin,
    input  logic        uart_rx_pin,
    output logic        uart_irq_o
);
    logic [31:0] UART_TX, UART_RX, UART_STATUS, UART_CONTROL, UART_BAUD;
    logic tx_start, tx_start_q, tx_busy;
    logic rx_done;
    logic tx_busy_q;
    logic [31:0] wb_wdata_masked;

    wb_wstrb_mask u_mask (.wdata_i(wb_wdata_i), .sel_i(wb_sel_i), .wdata_o(wb_wdata_masked));

    uart_regs regs_inst (
        .clk(clk), .rst_n(rst_n),
        .wb_addr_i(wb_addr_i), .wb_we_i(wb_we_i & wb_cyc_i & wb_stb_i), .wb_wdata_i(wb_wdata_masked), .wb_rdata_o(wb_rdata_o),
        .UART_TX(UART_TX), .UART_RX(UART_RX), .UART_STATUS(UART_STATUS),
        .UART_CONTROL(UART_CONTROL), .UART_BAUD(UART_BAUD), .uart_tx_start(tx_start)
    );

    // tx_start (uart_regs.sv) and the tx_reg write it accompanies are both
    // clocked by the same posedge; uart_tx.sv's IDLE state would otherwise
    // sample UART_TX (=tx_reg) one cycle too early and capture the byte
    // that was there *before* this write, not the one just written (see
    // uart_regs.sv's write always_ff vs uart_tx.sv's IDLE-state capture).
    // Delaying start by one cycle lets tx_reg's new value land first.
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) tx_start_q <= 1'b0;
        else        tx_start_q <= tx_start;
    end

    uart_tx tx_inst (
        .clk(clk), .rst_n(rst_n), .start(tx_start_q), .UART_TX(UART_TX), .UART_BAUD(UART_BAUD), .tx_pin(uart_tx_pin), .busy(tx_busy)
    );

    uart_rx rx_inst (
        .clk(clk), .rst_n(rst_n), .rx_pin(uart_rx_pin), .UART_BAUD(UART_BAUD), .UART_RX(UART_RX), .done(rx_done)
    );

    assign UART_STATUS = {31'h0, tx_busy};
    assign wb_ack_o = wb_cyc_i && wb_stb_i;

    // UART IRQ: control[0]=TX done irq enable, control[1]=RX done irq enable.
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) tx_busy_q <= 1'b0;
        else        tx_busy_q <= tx_busy;
    end

    logic tx_done_pulse;
    assign tx_done_pulse = tx_busy_q & ~tx_busy;
    assign uart_irq_o = (UART_CONTROL[0] & tx_done_pulse) | (UART_CONTROL[1] & rx_done);
endmodule

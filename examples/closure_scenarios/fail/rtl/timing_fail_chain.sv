module timing_fail_chain (
    input  logic        clk,
    input  logic [31:0] data_a,
    input  logic [31:0] data_b,
    output logic [31:0] result
);
    logic [31:0] stage_0;
    logic [31:0] stage_1;
    logic [31:0] stage_2;
    logic [31:0] stage_3;
    logic [31:0] stage_4;
    logic [31:0] stage_5;
    logic [31:0] stage_6;

    always_ff @(posedge clk) begin
        stage_0 <= data_a + data_b;
        stage_1 <= stage_0 + data_b;
        stage_2 <= stage_1 + data_a;
        stage_3 <= stage_2 + data_b;
        stage_4 <= stage_3 + data_a;
        stage_5 <= stage_4 + data_b;
        stage_6 <= stage_5 + data_a;
        result  <= stage_6 + data_b;
    end
endmodule

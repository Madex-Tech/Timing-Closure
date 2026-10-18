# Three-design GLI-Flow experiment

This directory contains the reproducible inputs and generated evidence for the
UART, PicoRV32, and Ibex timing-closure comparison. All measured values must be
read from GLI-Flow/OpenROAD artifacts; the reporting script refuses simulated
or incomplete physical trajectories.

## Common experiment settings

- Platform: `sky130hd`, typical `tt_025C_1v80` view supplied by ORFS.
- Clock target: 10.000 ns (100 MHz) for all three designs.
- Maximum closure iterations: 5, after iteration 0 baseline.
- Input delay: 1.000 ns max, 0.200 ns min.
- Output delay: 1.000 ns max, 0.200 ns min.
- Clock uncertainty: 0.200 ns setup, 0.100 ns hold.
- Clock transition: 0.100 ns; output load: 0.050 pF.
- Reset/test-mode controls are false paths; functional interfaces remain timed.

The common clock and I/O budgets enable a controlled comparison, but the three
blocks have different interfaces and microarchitectures, so results should not
be interpreted as an intrinsic ranking of the upstream projects.

## Source provenance

| Design | Prepared top | Upstream repository | Pinned commit | Prepared files |
|---|---|---|---|---|
| UART | `uart` | `alexforencich/verilog-uart` | `1b867e53af738e4a8bc7c839ca2f1c07f40382dc` | `uart.v`, `uart_rx.v`, `uart_tx.v` |
| PicoRV32 | `picorv32` | `YosysHQ/picorv32` | `ef203c2b0a3fb793280f5114941416c425c5b461` | `picorv32.v` |
| Ibex | `ibex_core` | `lowRISC/ibex` | `77d801001554cce8fe69e742e96539eecbe74425` | ORFS-proven RV32IMC core subset plus generic register file, clock gate, and assertion headers |

`ibex_core` is the synthesis boundary used by ORFS for this pinned Ibex revision.
The package file is copied as `00_ibex_pkg.sv` so a plain ordered Verilog
frontend sees the package before importing modules; contents are unchanged.
All other prepared RTL files are byte-identical copies of the pinned upstream
files.

The downloaded upstream checkouts live under the ignored
`designs/upstream/` directory. The experiment inputs under this directory are
the exact sources passed to GLI-Flow and are retained with the results.

## LLM configuration

Create `.env` locally from the repository's `.env.example`, set
`GLI_LLM_PROVIDER=gemini`, and fill `GEMINI_API_KEY`. The real `.env` is ignored
by Git. The GUI's masked **Configure provider** dialog writes the same values.
Enable **LLM suggestions for the next run** before starting each GUI run.

## Expected outputs

After successful runs, `outputs/` contains per-design logs, copied GLI run
summaries, iteration timing reports, `summary.csv`, PNG comparison plots, and
the final technical report. Missing or failed physical evidence is recorded as
a blocker and is never replaced with estimated data.

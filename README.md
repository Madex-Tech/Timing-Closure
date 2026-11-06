# GLI-Flow

GLI-Flow is a project-based RTL-to-GDSII workbench. It takes RTL through synthesis and physical implementation to GDSII using OpenROAD-flow-scripts (ORFS) in WSL. Timing analysis, closure optimization, and LLM-assisted recommendations are features within that end-to-end flow.

## Backend status and result labels

Physical timing closure is reported only after a native ORFS run completes, a constrained timing path is found and parsed, WNS and TNS are nonnegative, and setup/hold violation counts are zero. Report analysis and deterministic RTL analysis are useful diagnostics, but they do not establish physical closure.

The current supported physical platform is `sky130hd`. The WSL environment needs native OpenROAD, Yosys, GNU Make, and the ORFS flow tree. ORFS supplies a Sky130HD typical Liberty corner (`tt_025C_1v80`) and the platform LEF/GDS files for flow validation. This supports a sample physical timing run, not multi-corner signoff; production closure needs the approved timing corners, RC data, and project SDC. The setup script places the ORFS checkout under `/mnt/d/vlsi_tools` and the Python environment in this project directory.

The Windows desktop client is a single-window project workbench with an RTL/SDC explorer, RTL-to-GDSII run configuration, streamed WSL logs, timing graphs, optimization proposals, SEG/CCR physical-run diagnosis, and generated-artifact access. It uses the native Tk interface; the optional Monaco editor opens in a separate local app window. It does not use Docker. See [the desktop workspace guide](docs/GLI-Timing-Closure-Desktop.md) for the project workflow.

RTL runs use a stable GLI-owned ORFS design nickname derived from the selected platform, RTL top, and source paths. This keeps staged RTL, constraints, and build outputs separate from stock ORFS examples and other source sets while preserving the real HDL top name in synthesis and reports.

## Setup

From the WSL Ubuntu shell:

```bash
cd /mnt/d/timing_closure-master
./setup_openroad.sh
```

The script checks the installed tools and required ORFS platform files, checks out ORFS if it is absent, writes native tool paths to `.gli_flow_config`, and installs Python dependencies in `.venv` on D.

Start the Windows client with:

```bat
Start_GLI_Flow.bat
```

To build a portable Windows `.exe` package without writing build dependencies
to C:, run the packaging script from PowerShell:

```powershell
.\packaging\build_windows.ps1
```

The output is `dist\GLI-Flow`. It contains the executable and its WSL backend
sources. When it remains inside this checkout, the app reuses the checkout's
WSL `.venv`; when moved elsewhere, run `Setup_GLI_WSL.bat` once before the
first physical design run. The package does not include `.env` credentials,
`.venv`, ORFS, or PDK files. See `packaging\GETTING_STARTED.md` for the
portable app workflow.

## Run the included RTL sample

```bash
.venv/bin/python gli_flow.py examples/rtl/demo_counter.sv \
  --top demo_counter --clock 10 --no-ai --max-iter 3
```

For a project run, pass the design's SDC explicitly so the physical flow uses
the same clock and I/O constraints as the design:

```bash
.venv/bin/python gli_flow.py /path/to/rtl/ \
  --top uart_top --sdc /path/to/constraints.sdc --no-ai --max-iter 3
```

The SDC must contain an active `create_clock` command. The supplied SDC is
copied into the ORFS design configuration, kept fixed across iterations, and
snapshotted with its SHA-256 in the run summary. AI-generated
SDC changes are not applied when a project SDC is supplied. The `--clock`
option remains an analysis hint; physical timing is governed by the SDC.

Select another installed ORFS platform with `--platform`. To load multiple
timing corners in OpenROAD, pass each corner and its complete Liberty view:

```bash
.venv/bin/python gli_flow.py /path/to/rtl/ --top uart_top \
  --platform sky130hd --pdk-root /mnt/d/vlsi_tools/open_pdks/sky130 \
  --sdc /path/to/constraints.sdc --no-ai \
  --corner slow=/path/to/slow.lib --corner fast=/path/to/fast.lib
```

Multi-corner configuration is recorded separately from signoff status. Confirm
the corner set and RC extraction requirements against the project PDK before
calling a run signoff.

The run summary is written under `gli_flow_runs/demo_counter/`. Check `execution_mode`, `physical_pnr_attempted`, `physical_pnr_completed`, `timing_closed_physical`, and the referenced timing report before treating a run as a physical result.
The summary keeps `signoff_status` as `not_verified` until the required timing and RC corners are confirmed against project signoff criteria.
After successful physical iterations, GLI preserves the selected best iteration's
`6_final.gds` under `gli_flow_runs/<top>/gdsii/` and records its path, size, and
SHA-256 in the run summary. Existing archived GDS files are never overwritten.

## Research manuscript and empirical evidence

The complete IEEE TCAD formatted GLI-FLOW research paper, publication-quality vector figures, and reproducible empirical evidence exports are located under [`paper/`](paper/README.md).

- **Rendered PDF manuscript**: [`gli_flow_tcad_draft.pdf`](paper/gli_flow_tcad_draft.pdf) (8-page double-column IEEE TCAD draft).
- **Physical Matrix Evidence**: 24 completed physical place-and-route points across UART and a prepared lowRISC Ibex subset on the SkyWater 130~nm (`sky130hd`) node at 50~MHz and 100~MHz, comprising a baseline and five physical iterations per case.
- **Evidence Datasets**: [`paper/data/`](paper/data/README.md) contains verified timing trajectories, SHA-256 GDSII digests, 60 extracted Semantic Execution Graph (SEG) path records, and 31 deterministic Constraint Causality Resolver (CCR) candidate records with 47 scored path edges.
- **Offline Figure Reproduction**: Run `python paper/render_figures.py` to regenerate all publication figures from the empirical CSV/JSON datasets.

## Desktop validation scenarios

The Windows app includes isolated passing and timing-stress sample projects under
`examples/closure_scenarios/`. The stress case uses an intentionally aggressive
1 ns clock constraint to exercise negative-slack handling and timing-focused AI
proposals. It is a validation candidate, not a claimed failing physical run:
run both cases in WSL before treating either result or the AI response as verified.

Analysis-only run:

```bash
.venv/bin/python gli_flow.py examples/rtl/demo_counter.sv \
  --top demo_counter --clock 10 --no-ai --save-only
```

## Command-line entry point

```bash
.venv/bin/python -m src.cli run examples/rtl/demo_counter.sv \
  --top demo_counter --clock 10 --max-iter 3 --no-ai
```

An LLM key is optional and is used for optimization proposals. In the Windows GUI, choose **Configure provider** in the LLM timing proposals card, select Google Gemini or AICredits.in, and enter its API key. The GUI stores the key and `GLI_LLM_PROVIDER` in the project `.env` file on D:, which is plain text and ignored by Git. The provider status confirms that a key was found; a request must complete before the provider is considered validated. Enable **LLM suggestions** for an RTL or timing-report run to request proposals. The AI and optimization tab records whether the result came from the LLM or deterministic fallback. Turning the option off passes `--no-ai` and uses deterministic planning. Physical implementation runs through local WSL tools and does not require an LLM key.

## Project structure

- `gli_flow.py`: report and RTL analysis, proposal loop, and physical-run orchestration.
- `src/runners/orfs_runner.py`: native ORFS execution and timing-report parsing.
- `src/runners/physical_feedback.py`: builds SEG snapshots and CCR diagnoses from successive real OpenROAD timing reports; validates optimizer-proposed ORFS overrides.
- `src/gui/wsl_bridge.py`: Windows-to-WSL JSON-lines bridge and environment probe.
- `gli_timing_closure_gui.py`: Windows desktop interface.
- `examples/`: sample RTL and timing reports.
- `tests/`: backend unit tests.

Generated physical-design files and the ORFS checkout are kept outside versioned source. Physical results must be tied to the actual RTL, SDC, PDK, and tool versions used for the run.

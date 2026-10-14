# GLI-Flow desktop workspace

The Windows desktop client is a single-window, project-based RTL-to-GDSII
workbench. Open an
RTL project in the left explorer, choose its RTL source directory and SDC,
configure the run, then review progress, timing graphs, optimization proposals,
timing evidence, iteration comparisons, and generated artifacts in the same
window. It does not embed a code editor. The Python backend and physical design
tools run in the default WSL distribution; Docker is not used.

The main workspace scrolls vertically with the mouse wheel or its scrollbar.
Long timing details, optimization proposals, logs, and artifact lists have
their own scrollbars.

The notebook uses a fixed results viewport so switching between the log,
timing, graph, optimization, SEG/CCR, and artifact pages does not collapse the
work area. The `SEG / CCR` page is populated from real OpenROAD reports and
shows the parser's detailed critical-path sample separately from ORFS's
full-design WNS/TNS summary. CCR recommendations are limited to supported
ORFS physical settings and checked against conservative value ranges before
they can affect a later iteration.

## Start

1. Install Python 3.10 or newer for Windows with Tk support.
2. Enable WSL 2 and install Ubuntu.
3. In Ubuntu, run `cd /mnt/d/timing_closure-master && ./setup_openroad.sh`.
4. Start `Start_GLI_Flow.bat` from Windows.
5. Open the design project folder. Choose the RTL source directory in the
   explorer or in the source field. Select the project SDC if it is not
   discovered automatically, confirm the top module and clock port, then run
   **Run RTL to GDSII**.

The selected RTL directory is scanned recursively for `.sv` and `.v` files;
common build, dependency, and prior-run folders are excluded. Top-module
inference is used only when the selected RTL makes one top unambiguous. If
source files share a basename or use filenames that are unsafe for Yosys/ORFS
staging, the GUI and backend stop with an input error instead of silently
overwriting a file.

The LLM timing proposals card is visible near the top of the main workspace.
Choose **Configure provider** to save a Google Gemini or AICredits.in API key in
the project's ignored, plain-text `.env` file on D:. The status card only
confirms that a key was found; a completed request is needed to validate the
provider. Turn on **Enable LLM suggestions for the next run** to request model
proposals. The run's **AI and optimization** tab shows the proposal and whether
it came from the LLM or deterministic fallback. With the option off, both RTL
and timing-report runs use deterministic planning.

The **Pass candidate** button loads the isolated `demo_counter` project. The
**Fail candidate** button loads a 32-bit adder pipeline with an intentionally
aggressive 1 ns constraint. Both sample projects still need physical WSL runs
to confirm their pass/fail outcomes. Switching the flow to **Timing report** and selecting **Pass candidate** loads
`timing_critical.rpt`. Report analysis does not run
physical implementation. RTL results count as physical only when ORFS completes
and a timing report is successfully parsed. GLI archives the selected best
successful iteration's final GDSII under `gli_flow_runs/<top>/gdsii/` without
overwriting an existing artifact, and records its SHA-256 and size in the run
summary. Timing closure and signoff are shown as separate states. A single SDC
in the project is selected automatically;
when the project contains multiple SDC files, choose the intended file in the
explorer. The form reads the first `create_clock` period and port for its
analysis hints; the SDC remains authoritative for physical timing. Advanced
multi-corner inputs require at least two named Liberty corner libraries.

## Pass/fail evidence to capture

- Accept the pass case only when the physical run completes with complete timing
  evidence, nonnegative WNS and TNS, zero setup and hold violations, and a final
  GDS file. A single typical-corner run still does not establish signoff.
- Accept the fail case only when the physical run completes and the measured
  setup timing is negative. A synthesis, routing, or tool failure is not a
  timing-fail result.
- For the LLM demonstration, confirm the optimization panel records an LLM
  provider, the measured critical-path slack supplied to the targeted LLM step,
  the returned patch count, and the RTL checker outcome. A proposed or accepted
  RTL patch does not count as timing closure until a later physical run passes.

## Compare iterations

Open **Compare iterations** after the backend has loaded its saved run history.
Select the same physical run on both sides to compare two iterations within
that run, including its baseline at iteration 0. Select different runs to
compare jobs that used different user-requested iteration limits. The table
shows requested limits, iterations attempted and completed, measured WNS/TNS,
violations, runtime, timing status, applied changes, and the top recorded CCR
cause. Its change column reports the compared value minus the reference value.

Only saved physical PnR trajectories with measured timing evidence appear in
this view; simulated estimates and analysis-only runs are excluded. The status
line flags differences in design, RTL, SDC, or clock hints. When a project SDC
is supplied, it remains authoritative for physical timing; the CLI clock is an
analysis hint. Older saved runs that predate the requested-limit field remain
selectable, but their missing limit is shown as unavailable.

## WSL setup

`setup_openroad.sh` checks native OpenROAD, Yosys, GNU Make, the ORFS flow,
and the SkyWater `sky130hd` platform. If ORFS is absent, it checks out the flow
under `/mnt/d/vlsi_tools/OpenROAD-flow-scripts`. Python dependencies are
installed in the project `.venv` under `/mnt/d/timing_closure-master`.

The preflight checks the WSL Python environment, AI key presence, and native
physical-design readiness. A package inside its matching source checkout can
reuse that checkout's `.venv`. Otherwise, if Python dependencies are missing,
use **Set up WSL dependencies** to install them into the app's `.venv` on D.
RTL-to-GDSII stays disabled until both Python and native physical tools are
ready; timing-report analysis only requires Python.

## Result labels

- **Physical WNS** is shown only when a native ORFS run completed and its timing
  report was parsed.
- **Simulated WNS estimate** is a heuristic and is not a routed or sign-off
  timing result.
- RTL analysis without successful physical implementation is labeled
  **analysis only**.

The LLM key is optional and only affects optimization suggestions. Keep it in a
local `.env` file or WSL environment variable. The application does not need an
LLM key to run synthesis, place and route, or static timing analysis.

The **Optimization plan** panel records whether the plan came from an LLM,
deterministic rules, or a deterministic fallback. It keeps proposals and
estimated improvements separate from measured STA values. The **Timing graphs**
panel plots the physical WNS trajectory when present and draws the worst setup
path from the report evidence. These views remain empty when the run did not
produce the required evidence.

## Scope

This is the GLI-Flow Windows Python/Tkinter desktop client, not a packaged installer. It
translates project, SDC, PDK, and Liberty paths and launches commands in WSL.
The left project explorer filters out common generated and dependency folders;
RTL, SDC, reports, and physical design outputs can be selected. The optional
Monaco editor opens a selected project text file in a separate local app window.
Run summaries and iteration snapshots are stored under
`gli_flow_runs` in this application checkout. ORFS keeps final physical outputs
under its configured tool directory, and the output list links to those files.

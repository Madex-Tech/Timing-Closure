# GLI-Flow portable Windows package

`GLI-Flow.exe` starts the single-window desktop workbench. The portable folder
also includes the WSL bridge, backend sources, sample projects, and setup script.
The app does not use Docker. It still requires WSL 2 and native ORFS tools in
WSL for RTL-to-GDSII runs.

## First use

1. Install and start WSL 2 with Ubuntu.
2. If this package is outside a checkout with an existing WSL `.venv`, run
   `Setup_GLI_WSL.bat` once to install the Python backend in this package
   folder and check the native OpenROAD, Yosys, ORFS, and PDK dependencies.
3. Start the GUI with `GLI-Flow.exe` or `Start_GLI_Flow.bat`.
4. Open a project, choose its RTL and SDC, then run **Run RTL to GDSII**.

The package intentionally excludes `.env`, API credentials, Python virtual
environments, physical run outputs, and the ORFS/PDK installations. Configure
an LLM provider inside the app if model suggestions are wanted. Physical timing
results remain separate from multi-corner signoff status.

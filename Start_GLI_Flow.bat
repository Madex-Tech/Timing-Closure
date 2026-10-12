@echo off
setlocal
pushd "%~dp0"
where pythonw >nul 2>nul
if errorlevel 1 (
    python gli_timing_closure_gui.py
) else (
    start "" pythonw gli_timing_closure_gui.py
)
popd
endlocal

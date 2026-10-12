from __future__ import annotations

from gli_timing_closure_gui import GLITimingClosureApp


class _Value:
    def __init__(self, value: str):
        self.value = value

    def get(self) -> str:
        return self.value


class _Button:
    def __init__(self):
        self.options = {}

    def configure(self, **options):
        self.options.update(options)


def _run_button_state(mode: str, probe: dict[str, object]) -> str:
    app = GLITimingClosureApp.__new__(GLITimingClosureApp)
    app.input_mode = _Value(mode)
    app._probe = probe
    app._wsl = "wsl.exe"
    app._linux_root = "/mnt/d/project"
    app._job_running = False
    app._project_scanning = False
    app.run_button = _Button()

    app._update_run_button()
    return app.run_button.options["state"]


def test_rtl_to_gdsii_requires_physical_readiness():
    probe = {"python_ready": True, "physical_ready": False}

    assert _run_button_state("RTL to GDSII", probe) == "disabled"


def test_timing_report_analysis_only_requires_python_readiness():
    probe = {"python_ready": True, "physical_ready": False}

    assert _run_button_state("Timing report", probe) == "normal"


def test_all_modes_wait_for_python_backend():
    probe = {"python_ready": False, "physical_ready": True}

    assert _run_button_state("Timing report", probe) == "disabled"


def test_running_job_disables_run_button():
    app = GLITimingClosureApp.__new__(GLITimingClosureApp)
    app.input_mode = _Value("RTL to GDSII")
    app._probe = {"python_ready": True, "physical_ready": True}
    app._wsl = "wsl.exe"
    app._linux_root = "/mnt/d/project"
    app._job_running = True
    app._project_scanning = False
    app.run_button = _Button()

    app._update_run_button()

    assert app.run_button.options["state"] == "disabled"

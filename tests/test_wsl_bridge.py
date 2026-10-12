from __future__ import annotations

from pathlib import Path

from src.gui import wsl_bridge


def _install_venv(root: Path) -> Path:
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    return python


def test_python_executable_prefers_package_local_environment(monkeypatch, tmp_path):
    project = tmp_path / "package"
    local_python = _install_venv(project)
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", project)

    assert wsl_bridge._python_executable() == str(local_python)


def test_python_executable_reuses_parent_checkout_environment(monkeypatch, tmp_path):
    checkout = tmp_path / "checkout"
    package = checkout / "dist" / "GLI-Flow"
    package.mkdir(parents=True)
    parent_python = _install_venv(checkout)
    (checkout / "pyproject.toml").touch()
    (checkout / "gli_flow.py").touch()
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", package)

    assert wsl_bridge._python_executable() == str(parent_python)


def test_python_executable_ignores_unrelated_parent_environment(monkeypatch, tmp_path):
    parent = tmp_path / "unrelated"
    package = parent / "dist" / "GLI-Flow"
    package.mkdir(parents=True)
    _install_venv(parent)
    monkeypatch.setattr(wsl_bridge, "PROJECT_ROOT", package)
    monkeypatch.setattr(wsl_bridge.shutil, "which", lambda _name: "/usr/bin/python3")

    assert wsl_bridge._python_executable() == "/usr/bin/python3"

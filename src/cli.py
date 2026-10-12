"""Command-line entry point for the GLI timing-closure backend."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import click


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FLOW_SCRIPT = PROJECT_ROOT / "gli_flow.py"


def _run_flow(
    input_path: Path,
    *,
    top: str | None,
    clock: float | None,
    max_iter: int | None,
    save_only: bool,
    no_ai: bool,
) -> None:
    command = [sys.executable, "-u", str(FLOW_SCRIPT), str(input_path.resolve())]
    if top:
        command.extend(["--top", top])
    if clock is not None:
        command.extend(["--clock", str(clock)])
    if max_iter is not None:
        command.extend(["--max-iter", str(max_iter)])
    if save_only:
        command.append("--save-only")
    if no_ai:
        command.append("--no-ai")

    completed = subprocess.run(command, cwd=PROJECT_ROOT, check=False)
    if completed.returncode:
        raise click.ClickException(f"GLI-FLOW exited with status {completed.returncode}")


@click.group()
def main() -> None:
    """Run timing analysis and physical closure through GLI-FLOW."""


@main.command()
@click.argument("input_path", type=click.Path(exists=True, path_type=Path))
@click.option("--top", help="Top module name for RTL input")
@click.option("--clock", type=float, help="Clock period in nanoseconds")
@click.option("--max-iter", type=int, help="Maximum physical optimization iterations")
@click.option("--save-only", is_flag=True, help="Analyze and save proposals without running PnR")
@click.option("--no-ai", is_flag=True, help="Use deterministic proposals without an LLM")
def run(
    input_path: Path,
    top: str | None,
    clock: float | None,
    max_iter: int | None,
    save_only: bool,
    no_ai: bool,
) -> None:
    """Run a timing report or RTL input through the supported backend."""
    _run_flow(
        input_path,
        top=top,
        clock=clock,
        max_iter=max_iter,
        save_only=save_only,
        no_ai=no_ai,
    )


@main.command("dry-run")
@click.argument("input_path", type=click.Path(exists=True, path_type=Path))
@click.option("--top", help="Top module name for RTL input")
@click.option("--clock", type=float, help="Clock period in nanoseconds")
def dry_run(input_path: Path, top: str | None, clock: float | None) -> None:
    """Analyze inputs and save proposals without running physical PnR or an LLM."""
    _run_flow(
        input_path,
        top=top,
        clock=clock,
        max_iter=None,
        save_only=True,
        no_ai=True,
    )


if __name__ == "__main__":
    main()

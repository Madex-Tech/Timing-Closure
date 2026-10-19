#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$project_root"

.venv/bin/python -u -c '
from experiments.three_designs.run_experiments import DESIGNS, _run_one

_run_one("picorv32", **DESIGNS["picorv32"])
_run_one("ibex", **DESIGNS["ibex"])
'

.venv/bin/python -u experiments/three_designs/generate_report.py

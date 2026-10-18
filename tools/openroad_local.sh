#!/usr/bin/env bash
set -euo pipefail

# Compatibility wrapper for the locally extracted Ubuntu 22.04 OpenROAD
# package.  The package remains isolated under the WSL user's home directory;
# no system libraries or package-manager state are modified.
tool_root="${GLI_OPENROAD_ROOT:-${HOME}/.local/openroad-2024-12-14}"
openroad_root="${tool_root}/root"
dependency_root="${tool_root}/deps/root"

export LD_LIBRARY_PATH="${openroad_root}/opt/or-tools/lib:${dependency_root}/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
exec "${openroad_root}/usr/bin/openroad" "$@"

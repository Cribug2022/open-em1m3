#!/usr/bin/env bash
# Standalone Zero-Reflash Plugin Builder for E-M1 Mark III (SD:/PLUGINS/lut_plugin.bin)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/build/sd_clean}"
LD_FILE="${2:-${SCRIPT_DIR}/lut_plugin.ld}"

if command -v C:/Python314/python.exe >/dev/null 2>&1; then
    PY="C:/Python314/python.exe"
elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
else
    PY="python"
fi

echo "[build_plugin] LD=${LD_FILE} -> OUT=${OUT_DIR}/PLUGINS/lut_plugin.bin"
"${PY}" "${SCRIPT_DIR}/tools/build_plugin.py" --ld "${LD_FILE}" --out-dir "${OUT_DIR}"

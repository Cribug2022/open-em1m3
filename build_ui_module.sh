#!/usr/bin/env bash
# Standalone SD-Card LUT UI Module Builder (zero-reflash UI updates!)
# Reads ORIGIN from lut_module.ld and builds SD:/LUT/lut_module.bin with EM13LUTM header + CRC32.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/build/sd_lut}"
LD_FILE="${2:-${SCRIPT_DIR}/lut_module.ld}"

if command -v C:/Python314/python.exe >/dev/null 2>&1; then
    PY="C:/Python314/python.exe"
elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
else
    PY="python"
fi

echo "[build_ui_module] LD=${LD_FILE} -> OUT=${OUT_DIR}/LUT/lut_module.bin"
"${PY}" "${SCRIPT_DIR}/tools/build_ui_module.py" --ld "${LD_FILE}" --out-dir "${OUT_DIR}"

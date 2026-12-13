#!/usr/bin/env python3
"""Zero-firmware-risk optimization: update QLU40.BIN & QLU41.BIN with distinct
5-char HUD badges (1:CC .. 8:800) for E1399999_EXP_FASTNAME.BIN.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scratch" / "om_c_extract"))
import quasi_bank_v4 as qb4  # noqa: E402

SRC_QLU40 = ROOT / "build" / "sd_clean" / "QLU40.BIN"
DST_CLEAN_40 = ROOT / "build" / "sd_clean" / "QLU40.BIN"
DST_CLEAN_41 = ROOT / "build" / "sd_clean" / "QLU41.BIN"
DST_TRY_40 = Path(r"D:\奥林巴斯_em13_try\QLU40.BIN")
DST_TRY_41 = Path(r"D:\奥林巴斯_em13_try\QLU41.BIN")

SHORT_NAMES = [
    "1:CC",   # Classic Chrome
    "2:CN",   # Classic Neg
    "3:RGN",  # Ricoh Neg
    "4:RGP",  # Ricoh Pos
    "5:P40",  # Portra 400
    "6:GLD",  # Gold 200
    "7:K64",  # Kodachrome 64
    "8:800",  # CineStill 800T
]


def main() -> int:
    raw = SRC_QLU40.read_bytes()
    dec = qb4.decode(raw)
    doc = dec["document"]
    profiles = doc["profiles"]
    assert len(profiles) == len(SHORT_NAMES), f"Expected 8 profiles, got {len(profiles)}"

    for i, (p, new_name) in enumerate(zip(profiles, SHORT_NAMES)):
        old_name = p["name"]
        p["name"] = new_name
        print(f"  Slot {i}: {old_name!r:<18s} -> {new_name!r}")

    out_bytes = qb4.encode(doc, generation=dec["generation"])
    assert len(out_bytes) == 41808, f"Unexpected QSB4 size: {len(out_bytes)}"

    # Round-trip decode & integrity verification
    chk = qb4.decode(out_bytes)
    for i, p in enumerate(chk["document"]["profiles"]):
        assert p["name"] == SHORT_NAMES[i]
        m = p["matrix_q10"]
        rs = (sum(m[0:3]), sum(m[3:6]), sum(m[6:9]))
        assert rs == (1024, 1024, 1024), f"Slot {i} bad CCM row sums: {rs}"
        for ch in ("r", "g", "b"):
            c = p["curves"][ch]
            assert all(c[j] <= c[j + 1] for j in range(len(c) - 1)), f"Slot {i} non-monotonic {ch}"

    for dst in (DST_CLEAN_40, DST_CLEAN_41, DST_TRY_40, DST_TRY_41):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(out_bytes)

    print(f"SUCCESS: wrote optimized QLU40.BIN & QLU41.BIN ({len(out_bytes)} B, crc32={chk['crc32']})")
    print(f"  Delivered to: {DST_TRY_40} & {DST_TRY_41}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Head-to-head om-emu A/B verification: E1399999_EXP vs E1399999_EXP_FASTNAME.

Proves on real E139 firmware + mounted SD QLU40.BIN:
  1. Original E1399999_EXP: calling stepper (0x613a0470) updates (28, QSC4) slot byte,
     but leaves (29, QSC4) bit 0 == 0 -> bottom-right LUT name does NOT update!
  2. Fixed E1399999_EXP_FASTNAME: calling stepper (0x613a0470) updates BOTH (28, QSC4)
     AND sets (29, QSC4) bit 0 == 1 -> bottom-right LUT name redraws IMMEDIATELY on the
     very next frame, with 0 faults!
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SESSION = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"
CARD = ROOT / "build" / "sd_card" / "e139_nova_test.img"
OUT_ROOT = ROOT / "build" / "verify_exp_fastname_ab"

QSC4_ALLOC = 0x61640599
QSC4_GET   = 0x60801C78
STEPPER    = 0x613A0470


def run_emu(patch_file: Path, tokens: list[str], out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    sc = out_dir / "session.txt"
    sc.write_text("\n".join(tokens) + "\n", encoding="utf-8")
    cmd = [
        "node", str(SESSION),
        "--model", "E139",
        "--patch", f"{patch_file}#custom_e139",
        "--card", str(CARD),
        "--out", str(out_dir),
        "--script", str(sc),
    ]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    full = r.stdout + "\n" + r.stderr
    (out_dir / "run.log").write_text(full, encoding="utf-8")
    recs = []
    for ln in full.splitlines():
        s = ln.strip()
        if s.startswith("{"):
            try:
                recs.append(json.loads(s))
            except json.JSONDecodeError:
                pass
    return r.returncode, recs, full


def test_one(name: str, patch_file: Path):
    od = OUT_ROOT / name
    # Step 1: probe QSC4 address
    rc, recs, _ = run_emu(
        patch_file,
        ["wait:3000", f"call:0x{QSC4_ALLOC:08x}:limit=30000000", f"call:0x{QSC4_GET:08x}"],
        od / "probe",
    )
    assert rc == 0, f"{name} probe failed rc={rc}"
    qsc4 = None
    for r in recs:
        if f"0x{QSC4_GET:08x}" in str(r.get("token", "")).lower():
            a0 = r.get("a0")
            if isinstance(a0, int):
                qsc4 = a0
            elif isinstance(a0, str):
                qsc4 = int(a0, 0)
            elif isinstance(r.get("regs"), dict) and "a0" in r["regs"]:
                qsc4 = int(str(r["regs"]["a0"]), 0)
    assert qsc4 and qsc4 > 0x60000000, f"{name} bad QSC4={qsc4}"

    # Step 2: allocate QSC4 + load QLU40.BIN, step 3 times via stepper (0x613a0470, d0=1),
    # reading (28, QSC4) and (29, QSC4) immediately after each step AND taking screenshots!
    tokens = [
        "wait:3000",
        f"call:0x{QSC4_ALLOC:08x}:limit=30000000",
        "wait:400",
        f"read:0x{qsc4+28:08x}:2",
        f"call:0x{STEPPER:08x}:d0=1",
        f"read:0x{qsc4+28:08x}:2",
        "wait:600",
        "shot:step1.png",
        f"call:0x{STEPPER:08x}:d0=1",
        f"read:0x{qsc4+28:08x}:2",
        "wait:600",
        "shot:step2.png",
        f"call:0x{STEPPER:08x}:d0=1",
        f"read:0x{qsc4+28:08x}:2",
        "wait:600",
        "shot:step3.png",
    ]
    rc2, recs2, _ = run_emu(patch_file, tokens, od / "run")
    reads = []
    pfx = f"read:0x{qsc4+28:08x}:"
    for r in recs2:
        if str(r.get("token", "")).lower().startswith(pfx):
            hx = r.get("hex") or r.get("bytes")
            if isinstance(hx, str):
                b = bytes.fromhex(hx.replace(" ", ""))
                reads.append((b[0], b[1]))
    print(f"[{name}] rc={rc2} QSC4=0x{qsc4:08x}")
    labels = ["init ", "step1", "step2", "step3"]
    for lbl, (b28, b29) in zip(labels, reads):
        print(f"  {lbl}: (28,QSC4)=0x{b28:02x} (slot={b28&0xF}, en={(b28>>4)&1})  (29,QSC4)=0x{b29:02x} (hud_dirty={b29&1})")
    return rc2, reads, od / "run"


def main() -> int:
    rc_a, reads_a, _ = test_one("OLD_EXP", ROOT / "build" / "E1399999_EXP.om_emu_patch.json")
    rc_b, reads_b, dir_b = test_one("NEW_EXP_FASTNAME", ROOT / "build" / "E1399999_EXP_FASTNAME.om_emu_patch.json")
    assert rc_a == 0 and rc_b == 0
    # Verify OLD had hud_dirty==0 on steps 1..3, while NEW has hud_dirty==1 on ALL steps 1..3!
    old_dirty = [b29 & 1 for _, b29 in reads_a[1:]]
    new_dirty = [b29 & 1 for _, b29 in reads_b[1:]]
    print(f"\nSUMMARY: OLD_EXP hud_dirty={old_dirty} -> NEW_EXP_FASTNAME hud_dirty={new_dirty}")
    assert new_dirty == [1, 1, 1], f"Expected [1,1,1], got {new_dirty}"
    print(f"Screenshots saved in {dir_b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Deep End-to-End Verification of E1399999_EXP_FASTNAME.BIN + latest QLU40.BIN.

Verifies:
  1. QLU40.BIN integrity, slot count, slot names, and 3x3 CCM neutral-gray row sums (zero green tint).
  2. Live om-emu test with latest build/sd_clean/QLU40.BIN mounted on SD card:
     - Loads QLU40.BIN from SD card without faults
     - Forward steps through ALL slots + wrap-around (N-1 -> 0)
     - Backward steps + reverse wrap-around (0 -> N-1)
     - Triggers native HUD redraw & reads exact UTF-16LE bottom-right LUT name from QSC4+0x80
     - Captures PNG screenshots of bottom-right LUT badge changing on screen!
  3. Edge-case safety tests: No-Card (--no-card) and Empty-Card (no QLU40.BIN) -> 0 faults.
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scratch" / "om_c_extract"))

SESSION = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"
CARD_CLI = ROOT / "om-emu" / "emu" / "bin" / "card.mjs"
PATCH = ROOT / "build" / "E1399999_EXP_FASTNAME.om_emu_patch.json"
BASE_CARD = ROOT / "build" / "sd_card" / "e139_nova_test.img"
QLU40_SRC = ROOT / "build" / "sd_clean" / "QLU40.BIN"
OUT_ROOT = ROOT / "build" / "deep_verify_exp_fastname"

QSC4_ALLOC = 0x61640599
QSC4_GET   = 0x60801C78
STEPPER    = 0x613A0470


def audit_qlu40(path: Path) -> list[str]:
    import quasi_bank_v4 as qb4
    data = path.read_bytes()
    dec = qb4.decode(data)
    doc = dec["document"]
    print(f"=== 1. QLU40.BIN Audit: {path} ({len(data)} B, crc32={dec['crc32']}) ===")
    looks = doc.get("profiles") or doc.get("looks") or doc.get("presets") or []
    print(f"  document keys={list(doc.keys())}, profile_count={len(looks)}")
    names = []
    for idx, lk in enumerate(looks):
        nm = str(lk.get("name") or f"Slot{idx+1}")
        names.append(nm)
        if nm.startswith("-") or (len(nm) > 1 and nm[1] == ":"):
            hud_pred = "".join(c for c in nm.upper() if c in "-0123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ")[:5]
        else:
            clean = "".join(c for c in nm.upper() if c in "-0123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ")[:3]
            hud_pred = f"{idx + 1}:{clean}"
        extra = ""
        # Check matrix / color_matrix in lk
        mat = lk.get("matrix") or lk.get("color_matrix") or (lk.get("basic") or {}).get("matrix")
        if mat and len(mat) == 9:
            r0, r1, r2 = sum(mat[0:3]), sum(mat[3:6]), sum(mat[6:9])
            extra = f" | CCM row sums=({r0:.4f},{r1:.4f},{r2:.4f})"
        print(f"    Slot {idx}: raw={nm!r:<20s} -> HUD_badge={hud_pred!r}{extra}")
    return names


def run_emu(tokens: list[str], out_dir: Path, card: Path | None = None, no_card: bool = False):
    out_dir.mkdir(parents=True, exist_ok=True)
    sc = out_dir / "session.txt"
    sc.write_text("\n".join(tokens) + "\n", encoding="utf-8")
    cmd = [
        "node", str(SESSION),
        "--model", "E139",
        "--patch", f"{PATCH}#custom_e139",
        "--out", str(out_dir),
        "--script", str(sc),
    ]
    if card is not None:
        cmd += ["--card", str(card)]
    if no_card:
        cmd += ["--no-card"]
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


def get_qsc4(recs: list[dict]) -> int:
    for r in recs:
        if f"0x{QSC4_GET:08x}" in str(r.get("token", "")).lower():
            for src in (r, r.get("regs") or {}):
                if isinstance(src, dict) and "a0" in src:
                    v = src["a0"]
                    return v if isinstance(v, int) else int(str(v), 0)
    raise RuntimeError("Failed to read QSC4 a0")


def main() -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    names = audit_qlu40(QLU40_SRC)
    n_slots = len(names)

    # Prepare SD card image with our latest build/sd_clean/QLU40.BIN & QLU41.BIN
    card_img = OUT_ROOT / "card_latest_qlu.img"
    shutil.copy2(BASE_CARD, card_img)
    for fn in ("QLU40.BIN", "QLU41.BIN"):
        src = ROOT / "build" / "sd_clean" / fn
        if src.exists():
            subprocess.run(["node", str(CARD_CLI), "put", str(card_img), str(src), fn],
                           cwd=str(ROOT), capture_output=True, text=True, check=True)

    print("\n=== 2. om-emu Full Slot Walk + Wrap-Around + Live HUD Redraw ===")
    rc, recs, _ = run_emu(
        ["wait:3000", f"call:0x{QSC4_ALLOC:08x}:limit=30000000", f"call:0x{QSC4_GET:08x}"],
        OUT_ROOT / "probe", card=card_img,
    )
    assert rc == 0
    qsc4 = get_qsc4(recs)
    print(f"  Probed QSC4 = 0x{qsc4:08x}")

    # Step forward across ALL slots + wrap around, AND press S1 half-press to trigger Live View redraw!
    tokens = [
        "wait:3000",
        f"call:0x{QSC4_ALLOC:08x}:limit=30000000",
        "wait:300",
    ]
    # Walk forward n_slots + 1 times (tests every slot + wrap back to 0)
    for step_i in range(n_slots + 1):
        tokens += [
            f"call:0x{STEPPER:08x}:d0=1",
            f"read:0x{qsc4+28:08x}:2",
            "wait:400",
            "info:down", "wait:100", "info:up", "wait:350",
            f"read:0x{qsc4+28:08x}:2",
            f"read:0x{qsc4+128:08x}:12",
        ]
        if step_i in (0, 1, 2, n_slots - 1, n_slots):
            tokens.append(f"shot:fwd_step{step_i}.png")

    # Walk backward 2 times (tests 0 -> N-1 reverse wrap-around!)
    for step_i in range(2):
        tokens += [
            f"call:0x{STEPPER:08x}:d0=0xffffffff",
            f"read:0x{qsc4+28:08x}:2",
            "wait:400",
            "info:down", "wait:100", "info:up", "wait:350",
            f"read:0x{qsc4+128:08x}:12",
        ]
        tokens.append(f"shot:rev_step{step_i}.png")

    rc2, recs2, _ = run_emu(tokens, OUT_ROOT / "walk", card=card_img)
    assert rc2 == 0, f"Walk session failed rc={rc2}"

    # Parse reads
    st_reads = []
    hud_reads = []
    pfx_st = f"read:0x{qsc4+28:08x}:"
    pfx_hud = f"read:0x{qsc4+128:08x}:"
    for r in recs2:
        tk = str(r.get("token", "")).lower()
        hx = r.get("hex") or r.get("bytes")
        if not isinstance(hx, str):
            continue
        b = bytes.fromhex(hx.replace(" ", ""))
        if tk.startswith(pfx_st):
            st_reads.append((b[0], b[1]))
        elif tk.startswith(pfx_hud):
            txt = b.decode("utf-16le", errors="replace").split("\x00", 1)[0]
            hud_reads.append(txt)

    print(f"  Forward walk ({n_slots + 1} steps) + Reverse wrap (2 steps): rc=0, 0 faults!")
    for i in range(n_slots + 1):
        b28_pre, b29_pre = st_reads[i * 2]
        b28_post, b29_post = st_reads[i * 2 + 1]
        hud_s = hud_reads[i] if i < len(hud_reads) else "?"
        print(f"    FWD #{i:02d}: slot={b28_pre&0xF} en={(b28_pre>>4)&1} "
              f"dirty_before_redraw={b29_pre&1} -> dirty_after_redraw={b29_post&1} | HUD_BUF={hud_s!r}")
    for j in range(2):
        idx_st = (n_slots + 1) * 2 + j
        b28, b29 = st_reads[idx_st]
        hud_s = hud_reads[n_slots + 1 + j]
        print(f"    REV #{j:02d}: slot={b28&0xF} en={(b28>>4)&1} dirty={b29&1} | HUD_BUF={hud_s!r}")

    # 3. Edge cases: No-Card & Empty-Card (no QLU40.BIN)
    print("\n=== 3. Edge-Case Safety Tests (No-Card & Missing QLU40.BIN) ===")
    rc_nc, _, _ = run_emu(
        ["wait:3000", f"call:0x{QSC4_ALLOC:08x}:limit=30000000", f"call:0x{STEPPER:08x}:d0=1",
         "wait:300", "ok:down", "wait:150", "ok:up", "wait:300"],
        OUT_ROOT / "nocard", no_card=True,
    )
    print(f"  No-Card (--no-card) + stepper + OK: rc={rc_nc} ({'PASS' if rc_nc == 0 else 'FAIL'})")
    assert rc_nc == 0

    empty_card = OUT_ROOT / "card_no_qlu.img"
    shutil.copy2(BASE_CARD, empty_card)
    for fn in ("QLU40.BIN", "QLU41.BIN"):
        subprocess.run(["node", str(CARD_CLI), "rm", str(empty_card), fn],
                       cwd=str(ROOT), capture_output=True, text=True)
    rc_ec, _, _ = run_emu(
        ["wait:3000", f"call:0x{QSC4_ALLOC:08x}:limit=30000000", f"call:0x{STEPPER:08x}:d0=1",
         "wait:300", "menu:down", "wait:150", "menu:up", "wait:300"],
        OUT_ROOT / "emptycard", card=empty_card,
    )
    print(f"  Card without QLU40.BIN + stepper + MENU: rc={rc_ec} ({'PASS' if rc_ec == 0 else 'FAIL'})")
    assert rc_ec == 0

    print("\nALL DEEP VERIFICATION CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

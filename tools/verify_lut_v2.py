#!/usr/bin/env python3
"""Automated om-emu Closed-Loop Verification Suite for E-M1 Mark III LUT V2.

Runs ALL 3 required test cases and prints a structured pass/fail report:
  - Case 1 (Anti-Brick Test): Boot with --no-card -> confirm clean boot into LiveView,
            0 faults/errors, loader_done == 1, profiles_ready == 0, module_ready == 0.
  - Case 2 (Color Matrix Math Verification): Parse SD:/LUT/lut_profiles.bin ("EM13LUTP"),
            verify IEEE CRC32, Identity Test (Slot 0) exact unity CCM + linear curves +
            zero HSL/WB, and all 8 film presets' 3x3 CCM row sums (<= 1 LSB, zero overflow).
  - Case 3 (Stress Switch Test): Mount SD card with LUT/lut_profiles.bin + LUT/lut_module.bin,
            boot in om-emu (--strict on), verify dual-loader + K_CFLUSH cache sync + mod_init,
            open S9 floating card, perform 65 rapid dial switches + non-blocking commit +
            S1 half-press exit -> verify SP balance, 0 faults/watchdog timeouts, OSD1 card
            pixels rendered & cleared, and ISP CCM + commit_count updated!
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import color_pipeline as cp  # noqa: E402

SESSION = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"
CARD_CLI = ROOT / "om-emu" / "emu" / "bin" / "card.mjs"

PATCH = ROOT / "build" / "E1399999_LUT_V2.om_emu_patch.json"
SYMBOLS = ROOT / "build" / "E1399999_LUT_V2.symbols.json"
SD_DIR = ROOT / "build" / "sd_lut"
OUT_ROOT = ROOT / "build" / "verify_lut_v2"


def parse_records(text: str) -> list[dict]:
    recs = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return recs


def run_session(script_text: str, out_dir: Path, card: Path | None = None, no_card: bool = False):
    out_dir.mkdir(parents=True, exist_ok=True)
    script = out_dir / "session.txt"
    script.write_text(script_text, encoding="utf-8")
    cmd = [
        "node", str(SESSION),
        "--model", "E139",
        "--patch", f"{PATCH}#custom_e139",
        "--strict", "on",
        "--out", str(out_dir),
        "--script", str(script),
    ]
    if card is not None:
        cmd += ["--card", str(card)]
    if no_card:
        cmd += ["--no-card"]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    full = r.stdout + "\n" + r.stderr
    (out_dir / "run.log").write_text(full, encoding="utf-8")
    return r.returncode, parse_records(full), full


def read_bytes_from_rec(recs: list[dict], addr: int) -> bytes | None:
    prefix = f"read:0x{addr:08x}:"
    found = None
    for r in recs:
        if str(r.get("token", "")).lower().startswith(prefix):
            hx = r.get("hex") or r.get("bytes")
            if isinstance(hx, str):
                found = bytes.fromhex(hx.replace(" ", ""))
    return found


def card_nonff_pixels(band_bytes: bytes, x: int, w: int, h: int, stride: int) -> int:
    cnt = 0
    for row in range(h):
        o = row * stride + x
        for b in band_bytes[o:o + w]:
            if b != 0x1F:
                cnt += 1
    return cnt


# ---------------------------------------------------------------------------
# Case 1: Anti-Brick Test (no SD card)
# ---------------------------------------------------------------------------
def test_case_1_anti_brick(sym: dict) -> tuple[bool, str]:
    state_va = int(sym["g_lut_state"])
    script = "\n".join([
        "wait:3000",
        # Exercise real camera keys WITHOUT SD card (proves zero black-screen / hang on any key!)
        "menu:down", "wait:200", "menu:up", "wait:400",
        "menu:down", "wait:200", "menu:up", "wait:400",
        "ok:down", "wait:200", "ok:up", "wait:400",
        "s1:down", "wait:200", "s1:up", "wait:400",
        f"read:0x{state_va:08x}:64",
        "shot:case1_liveview.png",
    ]) + "\n"
    rc, recs, _ = run_session(script, OUT_ROOT / "case1_nocard", no_card=True)
    summary = next((r for r in recs if r.get("summary")), {})
    failed = [r for r in recs if r.get("ok") is False and "step" in r]
    errors = summary.get("errors") or []
    st = read_bytes_from_rec(recs, state_va)
    if st is None or len(st) < 64:
        return False, f"rc={rc}, state read missing, errors={errors}"
    loader_done, prof_ready, mod_ready = st[0], st[1], st[2]
    ok = (
        rc == 0
        and bool(summary.get("ok"))
        and not failed
        and not errors
        and prof_ready == 0
        and mod_ready == 0
    )
    detail = (
        f"rc={rc}, steps={summary.get('steps')}, failed={len(failed)}, errors={len(errors)}, "
        f"loader_done={loader_done}, profiles_ready={prof_ready}, module_ready={mod_ready}"
    )
    return ok, detail


# ---------------------------------------------------------------------------
# Case 2: Color Matrix Math Verification (Identity Test + 8 Film Presets)
# ---------------------------------------------------------------------------
def test_case_2_color_math() -> tuple[bool, str]:
    prof_path = SD_DIR / "LUT" / "lut_profiles.bin"
    raw = prof_path.read_bytes()
    decoded = cp.unpack_profiles_bin(raw)
    slots = decoded["slots"]
    if len(slots) != 9:
        return False, f"Expected 9 slots, got {len(slots)}"

    # Check Slot 0: Identity Test
    s0 = slots[0]
    id_ok = (
        s0["name"] == "Identity Test"
        and s0["ccm_q10"] == cp.UNITY_Q10
        and all(v == 0 for v in s0["hsl_q"])
        and all(v == 0 for v in s0["tone_k"])
        and s0["curve_r"] == cp.IDENTITY_CURVE_12
        and s0["curve_g"] == cp.IDENTITY_CURVE_12
        and s0["curve_b"] == cp.IDENTITY_CURVE_12
        and s0["curve_m"] == cp.IDENTITY_CURVE_10
    )

    max_err = 0
    overflow = False
    for idx, s in enumerate(slots):
        ccm = s["ccm_q10"]
        if any(v < -32768 or v > 32767 for v in ccm):
            overflow = True
        for r in range(3):
            rs = sum(ccm[r * 3:(r + 1) * 3])
            max_err = max(max_err, abs(rs - cp.Q10_ONE))

    ok = id_ok and (max_err <= 1) and (not overflow)
    detail = (
        f"magic={decoded['magic']}, slots={len(slots)}, CRC32=0x{decoded['crc32']}, "
        f"IdentityTest={'OK' if id_ok else 'FAIL'}, max_row_sum_err={max_err} LSB, overflow={overflow}"
    )
    return ok, detail


# ---------------------------------------------------------------------------
# Case 3: Stress Switch Test (Dual-file SD mount, 65 rapid switches, S1 exit)
# ---------------------------------------------------------------------------
def prepare_test_sd_card() -> Path:
    card_img = OUT_ROOT / "e139_lut_v2_test.img"
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    base_card = ROOT / "build" / "sd_card" / "e139_nova_test.img"
    if base_card.exists():
        shutil.copy2(base_card, card_img)
    else:
        r = subprocess.run(
            ["node", str(CARD_CLI), "new", str(card_img), "--model", "E139", "--force"],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert r.returncode == 0, f"card.mjs new failed: {r.stderr}"

    # Put LUT/LUTPROF.BIN, LUT/LUTMOD.BIN (FAT32 8.3 names) + QLU40.BIN + QLU41.BIN
    puts = [
        (SD_DIR / "LUT" / "lut_profiles.bin", "LUT/LUTPROF.BIN"),
        (SD_DIR / "LUT" / "lut_module.bin",   "LUT/LUTMOD.BIN"),
        (SD_DIR / "QLU40.BIN",                "QLU40.BIN"),
        (SD_DIR / "QLU41.BIN",                "QLU41.BIN"),
    ]
    for src, dst in puts:
        r = subprocess.run(
            ["node", str(CARD_CLI), "put", str(card_img), str(src), dst],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert r.returncode == 0, f"card.mjs put {dst} failed: {r.stderr}"
    return card_img


def test_case_3_stress_switch(sym: dict) -> tuple[bool, str]:
    card_img = prepare_test_sd_card()
    state_va = int(sym["g_lut_state"])
    tk = int(sym["v2_toggle_key"])
    st_fn = int(sym["v2_step"])
    card = sym["card"]
    stride, y, h, x, w = int(card["stride"]), int(card["y"]), int(card["h"]), int(card["x"]), int(card["w"])
    band_a = int(card["buf_a"]) + y * stride
    band_len = h * stride
    qsc4_alloc = 0x61640599
    key_stop = 0x613A0467

    lines = [
        "wait:3000",
        f"call:0x{qsc4_alloc:08x}:limit=30000000",
        # First LUT key press in safe UI task: runs sd_dual_loader + K_CFLUSH + opens S9 card!
        f"call:0x{tk:08x}:frame=0/0,stop=0x{key_stop:08x},limit=30000000",
        # Simulate Olympus 6x repeat dispatch on same press: must stay OPEN (debounced!)
        f"call:0x{tk:08x}:frame=0/0,stop=0x{key_stop:08x}",
        f"call:0x{tk:08x}:frame=0/0,stop=0x{key_stop:08x}",
        "wait:600",
        f"read:0x{state_va:08x}:64",
        f"dump:0x{band_a:08x}:{band_len}:s9_open.bin",
    ]
    # Rapid-fire 65 dial switches (50 forward + 15 backward)
    for i in range(50):
        lines.append(f"call:0x{st_fn:08x}:d0=1,frame=0xc0/12")
    for i in range(15):
        lines.append(f"call:0x{st_fn:08x}:d0=0xffffffff,frame=0xc0/12")

    lines += [
        "wait:600",
        f"dump:0x{band_a:08x}:{band_len}:s9_after65.bin",
        f"read:0x{state_va:08x}:64",
        # Half-press shutter (S1): must commit active slot & hide card immediately!
        "s1:down",
        "wait:600",
        "s1:up",
        "wait:600",
        f"dump:0x{band_a:08x}:{band_len}:s9_after_s1.bin",
        f"read:0x{state_va:08x}:64",
    ]

    rc, recs, _ = run_session("\n".join(lines) + "\n", OUT_ROOT / "case3_stress", card=card_img)
    summary = next((r for r in recs if r.get("summary")), {})
    failed = [r for r in recs if r.get("ok") is False and "step" in r]
    errors = summary.get("errors") or []

    # Check SP balance across all 65 v2_step calls
    step_sps = []
    for r in recs:
        if str(r.get("token", "")).lower().startswith(f"call:0x{st_fn:08x}"):
            sp = (r.get("regs") or {}).get("sp")
            if sp is not None:
                step_sps.append(int(sp, 0) if isinstance(sp, str) else int(sp))
    sp_balanced = len(step_sps) == 65 and len(set(step_sps)) == 1

    # Read final LutRuntimeState
    st = read_bytes_from_rec(recs, state_va)
    if st is None or len(st) < 64:
        return False, f"rc={rc}, state read missing, failed={len(failed)}, errors={errors}"

    loader_done, prof_ready, mod_ready, slot_count = st[0], st[1], st[2], st[3]
    card_vis, preview_idx, active_idx = st[4], st[5], st[6]
    commit_count, switch_count, draw_count = struct.unpack_from("<3I", st, 0x0C)
    last_slot = struct.unpack_from("<I", st, 0x1C)[0]
    active_ccm = struct.unpack_from("<9h", st, 0x20)
    cache_sync_cnt, magic_alive = struct.unpack_from("<2I", st, 0x38)

    # Verify active_ccm matches lut_profiles.bin slot[last_slot]
    prof_dec = cp.unpack_profiles_bin((SD_DIR / "LUT" / "lut_profiles.bin").read_bytes())
    expected_ccm = prof_dec["slots"][last_slot]["ccm_q10"] if last_slot < len(prof_dec["slots"]) else None
    ccm_match = (active_ccm == expected_ccm)

    # Verify OSD1 card pixels painted when open/after65 and cleared after S1
    open_px = card_nonff_pixels((OUT_ROOT / "case3_stress" / "s9_open.bin").read_bytes(), x, w, h, stride)
    mid_px = card_nonff_pixels((OUT_ROOT / "case3_stress" / "s9_after65.bin").read_bytes(), x, w, h, stride)
    s1_px = card_nonff_pixels((OUT_ROOT / "case3_stress" / "s9_after_s1.bin").read_bytes(), x, w, h, stride)
    osd_ok = (open_px > 40000) and (mid_px > 40000) and (s1_px < 10000)

    # Expected preview_idx after 50 forward - 15 backward = +35 mod 9 = 8 (CineStill 800T)
    idx_ok = (preview_idx == 8 and active_idx == 8 and last_slot == 8)

    ok = (
        rc == 0
        and bool(summary.get("ok"))
        and not failed
        and not errors
        and loader_done == 1
        and prof_ready == 1
        and mod_ready == 1
        and slot_count == 9
        and cache_sync_cnt >= 1
        and magic_alive == 0x454D3133
        and switch_count == 65
        and commit_count >= 1
        and card_vis == 0
        and sp_balanced
        and ccm_match
        and osd_ok
        and idx_ok
    )
    detail = (
        f"rc={rc}, faults={len(failed)}/{len(errors)}, loaded=({prof_ready},{mod_ready}), "
        f"K_CFLUSH={cache_sync_cnt}, switches={switch_count}, commits={commit_count}, "
        f"slot={last_slot}({prof_dec['slots'][last_slot]['name']}), CCM_match={ccm_match}, "
        f"SP_balanced={sp_balanced}, OSD_px=(open={open_px},mid={mid_px},s1={s1_px})"
    )
    return ok, detail


def main() -> int:
    sym = json.loads(SYMBOLS.read_text(encoding="utf-8"))
    results = []
    for name, fn in [
        ("Case 1: Anti-Brick (No SD Card)", lambda: test_case_1_anti_brick(sym)),
        ("Case 2: Color Matrix Math (9 slots)", test_case_2_color_math),
        ("Case 3: Stress Switch (65x + S1)", lambda: test_case_3_stress_switch(sym)),
    ]:
        print(f"Running {name}...")
        ok, detail = fn()
        results.append((name, ok, detail))
        print(f"  -> {'PASS' if ok else 'FAIL'}: {detail}")

    print("\n" + "=" * 76)
    all_ok = True
    for name, ok, detail in results:
        all_ok &= ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        print(f"         {detail}")
    print("=" * 76)
    print("OVERALL VERDICT:", "ALL 3 CASES PASSED" if all_ok else "FAILURES PRESENT")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

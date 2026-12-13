#!/usr/bin/env python3
"""Automated om-emu Regression Suite for Zero-LUT Clean Base + SD Plugin (Stages 1..4).

Tests ALL 6 scenarios with real physical E139 UI_IN keys (zero synthetic key workarounds):
  1. No SD Card (--no-card) + MENU / OK / S1 -> 0 faults, pure stock behavior
  2. Physical Anti-Brick Bypass (MENU pressed first with SD card) -> safe_mode_bypass=1, plugin skipped
  3. debug_stage=1 -> Loader alive, K_CFLUSH=1, 12x12 warm amber square @ (16,16), no LUT/ISP
  4. debug_stage=2 -> Pure Carousel HUD (432x58) + 3 dummy names + keys, ISP strictly blocked
  5. debug_stage=3 -> Preloads lut_profiles.bin (9 slots + CRC32) + Carousel HUD, ISP strictly blocked
  6. debug_stage=4 -> Full operation: real 9 LUTs + rapid switches + S1 exit + ISP CCM commit!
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

SESSION  = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"
CARD_CLI = ROOT / "om-emu" / "emu" / "bin" / "card.mjs"

PATCH    = ROOT / "build" / "E1399999_CLEAN_BASE.om_emu_patch.json"
SYMBOLS  = ROOT / "build" / "E1399999_CLEAN_BASE.symbols.json"
SD_DIR   = ROOT / "build" / "sd_clean"
OUT_ROOT = ROOT / "build" / "verify_clean_plugin"


def parse_records(text: str) -> list[dict]:
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    return out


def run_session(script_text: str, out_dir: Path, card: Path | None = None, no_card: bool = False):
    out_dir.mkdir(parents=True, exist_ok=True)
    script = out_dir / "session.txt"
    script.write_text(script_text, encoding="utf-8")
    cmd = [
        "node", str(SESSION),
        "--model", "E139",
        "--patch", f"{PATCH}#custom_e139",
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


def read_last(recs: list[dict], addr: int) -> bytes | None:
    pfx = f"read:0x{addr:08x}:"
    found = None
    for r in recs:
        if str(r.get("token", "")).lower().startswith(pfx):
            hx = r.get("hex") or r.get("bytes")
            if isinstance(hx, str):
                found = bytes.fromhex(hx.replace(" ", ""))
    return found


def make_sd_card(stage: int, tag: str) -> Path:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    card_img = OUT_ROOT / f"card_{tag}.img"
    base_card = ROOT / "build" / "sd_card" / "e139_nova_test.img"
    shutil.copy2(base_card, card_img)
    cfg_tmp = OUT_ROOT / f"config_s{stage}.ini"
    cfg_tmp.write_text(f"debug_stage={stage}\n", encoding="ascii")
    for src, dst in [
        (SD_DIR / "PLUGINS" / "lut_plugin.bin", "PLUGINS/LUTPLG.BIN"),
        (SD_DIR / "LUT" / "lut_profiles.bin",   "LUT/LUTPROF.BIN"),
        (cfg_tmp,                               "LUT/CONFIG.INI"),
    ]:
        r = subprocess.run(
            ["node", str(CARD_CLI), "put", str(card_img), str(src), dst],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert r.returncode == 0, f"card put {dst} failed: {r.stderr}"
    return card_img


def rect_count(band: bytes, x: int, w: int, h: int, stride: int, match_val: int | None = None) -> int:
    cnt = 0
    for r in range(h):
        o = r * stride + x
        for b in band[o:o + w]:
            if match_val is None:
                if b != 0x1F:
                    cnt += 1
            elif b == match_val:
                cnt += 1
    return cnt


def parse_state(st: bytes) -> dict:
    return {
        "loader_done": st[0],
        "bypass": st[1],
        "plugin_ready": st[2],
        "stage": st[3],
        "prof_ready": st[4],
        "slot_count": st[5],
        "hud_vis": st[6],
        "prev_idx": st[7],
        "act_idx": st[8],
        "pending": st[9],
        "sw_cnt": struct.unpack_from("<I", st, 0x10)[0],
        "cm_cnt": struct.unpack_from("<I", st, 0x14)[0],
        "dr_cnt": struct.unpack_from("<I", st, 0x18)[0],
        "cflush": struct.unpack_from("<I", st, 0x1C)[0],
        "last_slot": struct.unpack_from("<I", st, 0x20)[0],
        "trace": struct.unpack_from("<I", st, 0x24)[0],
        "isp_cnt": struct.unpack_from("<I", st, 0x2C)[0],
        "magic": struct.unpack_from("<I", st, 0x3C)[0],
    }


def main() -> int:
    sym = json.loads(SYMBOLS.read_text(encoding="utf-8"))
    st_va = int(sym["g_core_state"])
    ccm_va = int(sym["g_ccm_mirror"])
    hud = sym["hud"]
    hx, hy, hw, hh, stride = int(hud["x"]), int(hud["y"]), int(hud["w"]), int(hud["h"]), int(hud["stride"])
    buf_a, buf_b = int(hud["buf_a"]), int(hud["buf_b"])
    hud_band_a = buf_a + hy * stride
    hud_band_b = buf_b + hy * stride
    hud_band_len = hh * stride
    s1_band_a = buf_a + 16 * stride
    s1_band_b = buf_b + 16 * stride
    s1_band_len = 12 * stride

    results = []

    # 1. No SD card boot + real keys
    rc, recs, _ = run_session("\n".join([
        "wait:3000",
        "delete:down", "wait:200", "delete:up", "wait:300",
        "menu:down", "wait:200", "menu:up", "wait:300",
        "ok:down", "wait:200", "ok:up", "wait:300",
        f"read:0x{st_va:08x}:64",
    ]) + "\n", OUT_ROOT / "t1_nocard", no_card=True)
    s = parse_state(read_last(recs, st_va))
    ok = rc == 0 and s["loader_done"] == 1 and s["plugin_ready"] == 0 and s["bypass"] == 0
    results.append(("1. No-Card Anti-Brick", ok, f"rc={rc} loaded={s['plugin_ready']} bypass={s['bypass']}"))

    # 2. Physical MENU bypass fuse with SD card mounted (press MENU first, then DELETE!)
    c_byp = make_sd_card(4, "bypass")
    rc, recs, _ = run_session("\n".join([
        "wait:3000",
        "menu:down", "wait:200", "menu:up", "wait:300",
        "delete:down", "wait:200", "delete:up", "wait:400",
        f"read:0x{st_va:08x}:64",
    ]) + "\n", OUT_ROOT / "t2_bypass", card=c_byp)
    s = parse_state(read_last(recs, st_va))
    ok = rc == 0 and s["bypass"] == 1 and s["plugin_ready"] == 0
    results.append(("2. MENU Physical Bypass", ok, f"rc={rc} bypass={s['bypass']} plugin_ready={s['plugin_ready']}"))

    # 3. debug_stage=1 (Loader alive: 12x12 warm amber square @ (16,16), no keys/LUT/ISP)
    c_s1 = make_sd_card(1, "stage1")
    rc, recs, _ = run_session("\n".join([
        "wait:3000",
        "delete:down", "wait:200", "delete:up", "wait:600",
        "ok:down", "wait:200", "ok:up", "wait:600",
        f"read:0x{st_va:08x}:64",
        f"dump:0x{s1_band_a:08x}:{s1_band_len}:s1_sq_a.bin",
        f"dump:0x{s1_band_b:08x}:{s1_band_len}:s1_sq_b.bin",
    ]) + "\n", OUT_ROOT / "t3_stage1", card=c_s1)
    s = parse_state(read_last(recs, st_va))
    sq_px = max(
        rect_count((OUT_ROOT / "t3_stage1" / f"s1_sq_{ab}.bin").read_bytes(), 16, 12, 12, stride, match_val=0x14)
        for ab in ("a", "b")
    )
    ok = (rc == 0 and s["plugin_ready"] == 1 and s["stage"] == 1 and s["cflush"] == 1
          and s["prof_ready"] == 0 and s["isp_cnt"] == 0 and s["magic"] == 0x31474C50 and sq_px == 144)
    results.append(("3. Stage 1 (Loader Alive)", ok,
                    f"rc={rc} K_CFLUSH={s['cflush']} trace=0x{s['trace']:x} amber_12x12={sq_px}/144 isp={s['isp_cnt']}"))

    # 4. debug_stage=2 (Pure Carousel HUD + 3 dummy names, ISP blocked)
    c_s2 = make_sd_card(2, "stage2")
    rc, recs, _ = run_session("\n".join([
        "wait:3000",
        "delete:down", "wait:200", "delete:up", "wait:600",  # 1st DELETE: manual-arm & load plugin
        "delete:down", "wait:200", "delete:up", "wait:1000", # 2nd DELETE: open Carousel HUD
        f"dump:0x{hud_band_a:08x}:{hud_band_len}:s2_open_a.bin",
        f"dump:0x{hud_band_b:08x}:{hud_band_len}:s2_open_b.bin",
        "right:down", "wait:100", "right:up", "wait:200",
        "right:down", "wait:100", "right:up", "wait:1000",
        f"dump:0x{hud_band_a:08x}:{hud_band_len}:s2_step_a.bin",
        f"dump:0x{hud_band_b:08x}:{hud_band_len}:s2_step_b.bin",
        "ok:down", "wait:200", "ok:up", "wait:800",
        f"dump:0x{hud_band_a:08x}:{hud_band_len}:s2_ok_a.bin",
        f"dump:0x{hud_band_b:08x}:{hud_band_len}:s2_ok_b.bin",
        f"read:0x{st_va:08x}:64",
    ]) + "\n", OUT_ROOT / "t4_stage2", card=c_s2)
    s = parse_state(read_last(recs, st_va))
    p_open = max(rect_count((OUT_ROOT / "t4_stage2" / f"s2_open_{ab}.bin").read_bytes(), hx, hw, hh, stride) for ab in ("a", "b"))
    p_step = max(rect_count((OUT_ROOT / "t4_stage2" / f"s2_step_{ab}.bin").read_bytes(), hx, hw, hh, stride) for ab in ("a", "b"))
    p_ok = max(rect_count((OUT_ROOT / "t4_stage2" / f"s2_ok_{ab}.bin").read_bytes(), hx, hw, hh, stride) for ab in ("a", "b"))
    ok = (rc == 0 and s["stage"] == 2 and s["slot_count"] == 3 and s["prof_ready"] == 0
          and s["sw_cnt"] >= 2 and s["isp_cnt"] == 0 and p_open == hw * hh and p_step == hw * hh and p_ok < 5000)
    results.append(("4. Stage 2 (Carousel UI Only)", ok,
                    f"rc={rc} slots={s['slot_count']} sw={s['sw_cnt']} dr={s['dr_cnt']} isp={s['isp_cnt']} px=({p_open},{p_step},{p_ok})"))

    # 5. debug_stage=3 (Real 9 LUT names preloaded + CRC32, ISP still blocked)
    c_s3 = make_sd_card(3, "stage3")
    rc, recs, _ = run_session("\n".join([
        "wait:3000",
        "delete:down", "wait:200", "delete:up", "wait:600",  # 1st DELETE: manual-arm & load plugin
        "delete:down", "wait:200", "delete:up", "wait:600",  # 2nd DELETE: open Carousel HUD
        "right:down", "wait:100", "right:up", "wait:100",
        "right:down", "wait:100", "right:up", "wait:100",
        "right:down", "wait:100", "right:up", "wait:1000",
        f"dump:0x{hud_band_a:08x}:{hud_band_len}:s3_hud_a.bin",
        f"dump:0x{hud_band_b:08x}:{hud_band_len}:s3_hud_b.bin",
        "ok:down", "wait:200", "ok:up", "wait:400",
        f"read:0x{st_va:08x}:64",
    ]) + "\n", OUT_ROOT / "t5_stage3", card=c_s3)
    s = parse_state(read_last(recs, st_va))
    p_s3 = max(rect_count((OUT_ROOT / "t5_stage3" / f"s3_hud_{ab}.bin").read_bytes(), hx, hw, hh, stride) for ab in ("a", "b"))
    ok = (rc == 0 and s["stage"] == 3 and s["prof_ready"] == 1 and s["slot_count"] == 9
          and s["trace"] == 0xF and s["isp_cnt"] == 0 and p_s3 == hw * hh)
    results.append(("5. Stage 3 (9 LUTs, No ISP)", ok,
                    f"rc={rc} prof={s['prof_ready']} slots={s['slot_count']} trace=0x{s['trace']:x} isp={s['isp_cnt']} px={p_s3}"))

    # 6. debug_stage=4 (Full operation + rapid switches + S1 half-press commit & hide!)
    c_s4 = make_sd_card(4, "stage4")
    lines = [
        "wait:3000",
        "delete:down", "wait:200", "delete:up", "wait:600",  # 1st DELETE: manual-arm & load plugin
        "delete:down", "wait:200", "delete:up", "wait:600",  # 2nd DELETE: open Carousel HUD
    ]
    for _ in range(12):
        lines += ["right:down", "wait:40", "right:up", "wait:40"]
    for _ in range(4):
        lines += ["left:down", "wait:40", "left:up", "wait:40"]
    lines += [
        "wait:1000",
        f"dump:0x{hud_band_a:08x}:{hud_band_len}:s4_hud_a.bin",
        f"dump:0x{hud_band_b:08x}:{hud_band_len}:s4_hud_b.bin",
        "s1:down", "wait:200", "s1:up", "wait:600",
        f"dump:0x{hud_band_a:08x}:{hud_band_len}:s4_s1_a.bin",
        f"dump:0x{hud_band_b:08x}:{hud_band_len}:s4_s1_b.bin",
        f"read:0x{st_va:08x}:64",
        f"read:0x{ccm_va:08x}:18",
    ]
    rc, recs, _ = run_session("\n".join(lines) + "\n", OUT_ROOT / "t6_stage4", card=c_s4)
    s = parse_state(read_last(recs, st_va))
    ccm_got = struct.unpack("<9h", read_last(recs, ccm_va))
    prof_dec = cp.unpack_profiles_bin((SD_DIR / "LUT" / "lut_profiles.bin").read_bytes())
    ccm_exp = prof_dec["slots"][s["last_slot"]]["ccm_q10"]
    p_s4 = max(rect_count((OUT_ROOT / "t6_stage4" / f"s4_hud_{ab}.bin").read_bytes(), hx, hw, hh, stride) for ab in ("a", "b"))
    p_s1 = max(rect_count((OUT_ROOT / "t6_stage4" / f"s4_s1_{ab}.bin").read_bytes(), hx, hw, hh, stride) for ab in ("a", "b"))
    ok = (rc == 0 and s["stage"] == 4 and s["prof_ready"] == 1 and s["isp_cnt"] >= 1
          and s["hud_vis"] == 0 and ccm_got == ccm_exp and p_s4 == hw * hh and p_s1 < 5000)
    results.append(("6. Stage 4 (Full + ISP + S1)", ok,
                    f"rc={rc} sw={s['sw_cnt']} isp={s['isp_cnt']} slot={s['last_slot']}({prof_dec['slots'][s['last_slot']]['name']}) "
                    f"CCM_match={ccm_got==ccm_exp} px=({p_s4},{p_s1})"))

    print("\n" + "=" * 82)
    all_ok = True
    for name, ok, detail in results:
        all_ok &= ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:<30s} {detail}")
    print("=" * 82)
    print("OVERALL VERDICT:", "ALL 6 REGRESSION SCENARIOS PASSED" if all_ok else "FAILURES PRESENT")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

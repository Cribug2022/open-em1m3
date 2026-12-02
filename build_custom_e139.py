#!/usr/bin/env python3
"""Unified custom firmware builder for Olympus E-M1 Mark III (E139, base v1.6).

Merges 5 core features cleanly without conflicts + Simplified Chinese UI localization:
  1. Auto-ISO lower limit down to ISO 64       (Source A: E-M1-Miii/iso_auto_low)
  2. Focus Stacking with any lens              (Source A: E-M1-Miii/stack_any_lens)
  3. Quasi LUT (SD QSB4 + built-in PT + menu)  (Source B: om-c-firmware/quasi-lut-em1iii)
  4. 5 GHz Wi-Fi Hotspot (Channel 36)          (Source B: om-c-firmware/wifi-5ghz)
  5. Panasonic Leica Aperture Ring support     (Source B: om-c-firmware/ring-native)

Conflict resolutions implemented:
  - C1 (0x60046584 loader_bank1): merged to max(0x60240000, 0x602474c0) = 0x602474c0.
  - C2 (Block 0 Blob A/B compression): expanded via olycompress, patched in one pass,
    recompressed and round-trip verified.
  - C3 (Block 2 initramfs): SD-card QSB4 Quasi LUT + 5 GHz Wi-Fi initramfs (zero overlap).

Usage:
  python build_custom_e139.py
  python build_custom_e139.py --cube lut1.cube lut2.cube --sd-bank-out build/sd_card
"""
import argparse
import base64
import hashlib
import json
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
sys.path.insert(0, str(ROOT / "scratch" / "om_c_extract"))

import olyfw  # noqa: E402
import modcore  # noqa: E402

BASE = modcore.BASE  # 0x60021020
B1_FLASH = 0x42400000
B1_RAM = 0xa402b560
STOCK_DEFAULT = ROOT / "stock" / "OLY_E_139_1600_0000_0000.BIN"
MODS_JSON = ROOT / "E-M1-Miii" / "builder" / "mods.json"
PROFILE_JSON = ROOT / "scratch" / "em1iii_profile.json"
QUASI_ASSET_JSON = ROOT / "scratch" / "om_c_extract" / "assets" / "quasi-lut-em1iii.json"

# Custom Ricoh GR recipes (12-sector Olympus HSL wheel:
# yellow, orange, orange-red, red, magenta, violet, blue, blue-cyan, cyan, green-cyan, green, yellow-green)
CUSTOM_RECIPES = {
    "ricoh_neg": {
        # Ricoh GR Negative Film: soft matte shadows, muted cool-teal greens/blues, gentle warm highlights
        "hue":        [0, 1, 0, -1, 0, 0, -2, -2, 1, 2, 1, -1],
        "light":      [1, 1, 0, 0, 0, 0, 1, 1, 0, -1, -1, 0],
        "sat":        [-2, -1, -1, -1, -2, -3, -2, -2, -2, -3, -3, -2],
        "shadows":    {"color": "green-cyan", "strength": 1},
        "highlights": {"color": "yellow", "strength": 1},
        "blacks":     2,
        "whites":     -1,
    },
    "ricoh_pos": {
        # Ricoh GR Positive Film: punchy contrast, deep cyan-blues, rich reds/yellows, restrained olive greens
        "hue":        [0, 0, 0, -1, 0, -1, -1, -2, -1, 1, -1, -2],
        "light":      [0, 0, -1, -1, 0, -1, -2, -2, -1, -1, -2, -1],
        "sat":        [2, 1, 2, 3, 1, 1, 3, 3, 2, -1, -1, 0],
        "shadows":    {"color": "blue", "strength": 1},
        "blacks":     -2,
        "whites":     1,
    },
}

# Curated 8-film simulation pack (Q1..Q8), calibrated for Olympus 12-sector HSL + film toning
CURATED_FILM_SPEC = [
    # (recipe key, display name, menu label <=19B, HUD normal <=5, HUD select <=5, extra toning/contrast)
    ("cl_chrome", "Classic Chrome", "1. Classic Chrome", "1:CC",  "-1CC-", {"shadows": {"color": "blue-cyan", "strength": 1}, "blacks": -1}),
    ("cl_neg",    "Classic Neg",    "2. Classic Neg",    "2:NC",  "-2NC-", {"shadows": {"color": "green-cyan", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": -1}),
    ("ricoh_neg", "Ricoh Neg",      "3. Ricoh GR-Neg",   "3:GRN", "-3GN-", {}),
    ("ricoh_pos", "Ricoh Pos",      "4. Ricoh GR-Pos",   "4:GRP", "-4GP-", {}),
    ("portra",    "Portra 400",     "5. Portra 400",     "5:POR", "-5PR-", {"highlights": {"color": "yellow", "strength": 1}, "blacks": 1, "whites": -1}),
    ("gold",      "Gold 200",       "6. Gold 200",       "6:GLD", "-6GD-", {"shadows": {"color": "orange-red", "strength": 1}, "highlights": {"color": "yellow", "strength": 2}, "blacks": 1}),
    ("kchrome",   "Kodachrome 64",  "7. Kodachrome 64",  "7:K64", "-7K6-", {"shadows": {"color": "blue", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": -2, "whites": 1}),
    ("cinestill", "CineStill 800T", "8. CineStill 800T", "8:80T", "-80T-", {"shadows": {"color": "blue", "strength": 2}, "highlights": {"color": "orange-red", "strength": 2}}),
]

# Phase 3 Chinese UI strings (all characters verified against stock E139 Simplified Chinese font!)
ZH_STRINGS = {
    # (VA, byte_slot_len, expected_stock_utf16_prefix, new_zh_text)
    "0x7f10_badge": (0x613a0610, 12,  "Q-LUT",     "Q-LUT"),
    "0x7f11_title": (0x613a061c, 20,  "Quasi LUT", "自定义LUT"),
    "0x7f12_help":  (0x613a0630, 124, "Press: Quasi LUT on / off.\nHold + dial: next / previous look.",
                     "短按: 选片/开关(转拨盘切换)。\n半按快门或3秒后自动退出。"),
}

# Verified fid=17 Live View bitmap font character set (0x61171d38)
HUD_FID17_CHARS = set("0123456789-:ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def check(cond, msg):
    if not cond:
        raise RuntimeError(f"[BUILD ERROR] {msg}")


def load_stock_chs_charset(blk1):
    """Extract the set of Unicode characters guaranteed present in E139 stock Simplified Chinese font."""
    addr, size = struct.unpack_from("<II", blk1, 2 * 16)  # entry 2 = OlympusLanguage_chstft
    sec = blk1[addr - B1_FLASH:addr - B1_FLASH + size]
    t = sec.find("OlympusLanguage_chstft".encode("utf-16le"))
    check(t > 0, "OlympusLanguage_chstft not found in Block 1")
    end = (t // 4) * 4
    while end > 4:
        v = struct.unpack_from("<I", sec, end - 4)[0]
        if B1_RAM <= v < B1_RAM + size:
            break
        end -= 4
    start = end - 3929 * 4
    chars = set()
    for i in range(3929):
        p = struct.unpack_from("<I", sec, start + i * 4)[0]
        o = p - B1_RAM
        e = o
        while e + 1 < len(sec) and sec[e:e + 2] != b"\x00\x00":
            e += 2
        chars.update(sec[o:e].decode("utf-16le", errors="ignore"))
    return chars


def apply_zh_localization(img, plains, log=print):
    """Inject Simplified Chinese UTF-16LE strings for Quasi LUT menu & button function."""
    chs_chars = load_stock_chs_charset(plains[1])

    # 1. Verify every character exists in the stock Simplified Chinese font (zero tofu!)
    for name, (va, slot_len, old_txt, new_txt) in ZH_STRINGS.items():
        missing = [c for c in new_txt if c not in chs_chars and c != "\n"]
        check(not missing, f"Glyph(s) not in stock CHS font for {name}: {''.join(missing)}")
        enc_old = old_txt.encode("utf-16le") + b"\x00\x00"
        enc_new = new_txt.encode("utf-16le") + b"\x00\x00"
        check(len(enc_new) <= slot_len, f"{name} encoded length {len(enc_new)} > slot {slot_len}")
        off = va - BASE
        actual = bytes(img[off:off + len(enc_old)])
        check(actual == enc_old, f"Unexpected English UTF-16 string at 0x{va:08x} ({name})")
        padded = enc_new + b"\x00" * (slot_len - len(enc_new))
        img[off:off + slot_len] = padded
        log(f"  [ZH] {name} @ 0x{va:08x}: {old_txt!r} -> {new_txt!r} ({len(enc_new)}/{slot_len}B, glyphs OK)")

    # 2. Switch BOTH Quasi LUT menu title descriptors (0x602459c0 submenu header & 0x60245a94 H1 list row)
    #    from ASCII type=5 to UTF-16 StringID 0x7f11 (type=4, ptr=0x61297348 "")
    old_title_desc = bytes.fromhex("05000000c0582460")
    new_title_desc = bytes.fromhex("0400117f48732961")  # type=4, string_id=0x7f11 ("自定义LUT"), ptr=0x61297348 ("")
    for label, va in (("submenu_header", 0x602459c0), ("H1_list_row", 0x60245a94)):
        off = va - BASE
        check(bytes(img[off:off + 8]) == old_title_desc, f"Quasi LUT {label} descriptor mismatch @ 0x{va:08x}")
        img[off:off + 8] = new_title_desc
        log(f"  [ZH] {label} @ 0x{va:08x}: type=5 'Quasi LUT' -> type=4 sid=0x7f11 ('自定义LUT')")

    # 3. Switch Quasi LUT Option 0 ('Off' at 0x602458e8) from ASCII type=5 to native StringID 0x00bf ('关'/'Off')
    opt0_off = 0x602458e8 - BASE
    old_opt0_desc = bytes.fromhex("0000000005000000ca582460")
    new_opt0_desc = bytes.fromhex("000000000400bf0048732961")  # val=0, type=4, sid=0x00bf ('关'/'Off'), ptr=0x61297348 ("")
    check(bytes(img[opt0_off:opt0_off + 12]) == old_opt0_desc, "Quasi LUT option 0 descriptor mismatch")
    img[opt0_off:opt0_off + 12] = new_opt0_desc
    log("  [ZH] H1 Menu option 0 @ 0x602458e8: type=5 'Off' -> type=4 sid=0x00bf (native '关'/'Off')")

    # 4. Set H1 Quasi LUT row help text (+0x10 @ 0x60245a9c) to StringID 0x7f12
    help_off = 0x60245a9c - BASE
    old_help_desc = bytes.fromhex("05000000e6582460")
    new_help_desc = bytes.fromhex("0400127f48732961")
    check(bytes(img[help_off:help_off + 8]) == old_help_desc, "Quasi LUT H1 help descriptor mismatch")
    img[help_off:help_off + 8] = new_help_desc
    log("  [ZH] H1 Menu row help @ 0x60245a9c: type=5 '' -> type=4 sid=0x7f12")


def _jmp32(pc, target):
    return b"\xdc" + struct.pack("<i", target - pc)


def _call32(pc, target, regs, imm):
    return b"\xdd" + struct.pack("<i", target - pc) + bytes([regs, imm])


def _derive_slot_labels(quasi_cfg):
    """Return 8 (menu_ascii_label, hud_normal_label, hud_select_label) triples for slots 1..8."""
    defaults = [(spec[2], spec[3], spec[4]) for spec in CURATED_FILM_SPEC]
    profiles = quasi_cfg.get("profiles") or []
    by_title = {spec[1]: (spec[2], spec[3], spec[4]) for spec in CURATED_FILM_SPEC}
    labels = []
    for i in range(8):
        if i < len(profiles):
            title = str(profiles[i].get("name", "")).strip()
            if title in by_title:
                labels.append(by_title[title])
                continue
            clean_menu = "".join(c for c in title if 32 <= ord(c) < 127)[:15] or f"LUT {i+1}"
            clean_hud = "".join(c for c in title.upper() if c in HUD_FID17_CHARS)[:3] or f"L{i+1}"
            clean_sel = clean_hud[:2]
            labels.append((f"{i+1}. {clean_menu}", f"{i+1}:{clean_hud}", f"-{i+1}{clean_sel}-"))
        else:
            labels.append(defaults[i])
    return labels


def apply_lut_ux_enhancements(img, quasi_cfg, log=print):
    """Apply Quasi LUT Mode 3 UX & polished UI (verified in om-emu):
      1. Fix H1 left-tab preview blank row (sibling 0x13ce descriptors 0x611b3aac & 0x6120b17c).
      2. Full film names in H1 menu ('1. Classic Chrome'..'8. CineStill 800T').
      3. Fix missing slot 6/8 & yellow tofu in EVF/LCD HUD (fid=25->17, width=48->112px) with
         distinct normal ('1:CC'..'8:80T') vs select-mode ('-OFF-', '-1CC-'..'-80T-') styling.
      4. Mode 3 (Olympus-ISO-style) switching:
         - Short-press custom button: enter 3s select mode (no holding needed!).
         - Turn front/rear dial in select mode: freely step OFF <-> 1..8 <-> OFF, resets 3s timer.
         - Short-press again in select mode: 1-click ON/OFF toggle (preserves last slot).
         - Half-press shutter (S1) / any other key / 3s timeout: immediately exits select mode
           and restores 100% stock dial control with zero lockup.
    """
    SYSTIM_PTR = 0x60041ae8   # E139 uITRON KCB[0]+36 -> pointer to live 1ms SYSTIM_LO
    DEADLINE_OFF = 124        # 0x7c: unused 4B-aligned slot inside 16KB uncached QSC4 RAM struct (0xa1xxxxxx)
    TIMEOUT_MS = 3000         # 3.0s auto-exit timeout

    # --- 1. Fix H1 left-tab preview blank row (sibling 0x13ce H1 group descriptors) ---
    sibling_h1 = [
        (0x611b3aac, bytes.fromhex("ce13060004007d0b38c51a6154341b6190fd1a61"),
                     bytes.fromhex("ce13070004007d0b38c51a61d859246090fd1a61")),
        (0x6120b17c, bytes.fromhex("ce13060004007d0b5858206124ab206140742061"),
                     bytes.fromhex("ce13070004007d0b58582061d859246040742061")),
    ]
    for va, old_b, new_b in sibling_h1:
        off = va - BASE
        check(bytes(img[off:off + len(old_b)]) == old_b, f"H1 sibling group mismatch @ 0x{va:08x}")
        img[off:off + len(new_b)] = new_b
    log("  [UX] H1 left-tab preview fixed (patched sibling 0x13ce descriptors 0x611b3aac & 0x6120b17c)")

    # --- Verify free string/RAM cave (0x60247220..0x60247490) and code cave (0x607f1b00..0x607f1d60) ---
    str_cave_off = 0x60247220 - BASE
    check(all(b == 0xFF for b in img[str_cave_off:str_cave_off + 0x270]),
          "String/RAM cave 0x60247220..0x60247490 is not free 0xFF")
    code_cave_off = 0x607f1b00 - BASE
    check(all(b == 0xFF for b in img[code_cave_off:code_cave_off + 0x260]),
          "PRE_BLOB_A code cave 0x607f1b00..0x607f1d60 is not free 0xFF")

    labels = _derive_slot_labels(quasi_cfg)

    # --- 2. Full menu ASCII labels @ 0x60247220 (8 x 20B) & opt[1..8] descriptors @ 0x602458f4 ---
    menu_str_base = 0x60247220
    for i, (menu_lbl, _, _) in enumerate(labels):
        enc = menu_lbl.encode("ascii") + b"\x00"
        check(len(enc) <= 20, f"Menu label too long (>19 chars): {menu_lbl!r}")
        str_va = menu_str_base + i * 20
        img[str_va - BASE:str_va - BASE + len(enc)] = enc
        desc_off = (0x602458e8 + (i + 1) * 12) - BASE
        val, typ, _old_ptr = struct.unpack_from("<3I", img, desc_off)
        check(val == i + 1 and typ == 5, f"Unexpected opt[{i+1}] descriptor: val={val} typ={typ}")
        struct.pack_into("<I", img, desc_off + 8, str_va)
    log(f"  [UX] H1 Menu full names @ 0x{menu_str_base:08x}: {', '.join(m for m, _, _ in labels)}")

    # --- 3. EVF/LCD HUD UTF-16LE labels @ 0x602472c0 (17 x 16B: 0..7 normal, 8..15 select, 16 '-OFF-') ---
    hud_str_base = 0x602472c0
    hud_all = [h for _, h, _ in labels] + [s for _, _, s in labels] + ["-OFF-"]
    for idx, hud_lbl in enumerate(hud_all):
        check(1 <= len(hud_lbl) <= 5, f"HUD label must be 1..5 chars: {hud_lbl!r}")
        check(all(c in HUD_FID17_CHARS for c in hud_lbl), f"Invalid fid=17 char in HUD label: {hud_lbl!r}")
        enc = hud_lbl.encode("utf-16le") + b"\x00\x00"
        str_va = hud_str_base + idx * 16
        img[str_va - BASE:str_va - BASE + len(enc)] = enc

    # --- 4. Assemble Mode 3 + HUD stubs in PRE_BLOB_A (0x607f1b00..0x607f1d00) ---
    def place_stub(va, data, max_len):
        check(len(data) <= max_len, f"Stub @ 0x{va:08x} size {len(data)} > {max_len}")
        img[va - BASE:va - BASE + len(data)] = data

    # (a) other_key_exit @ 0x607f1b00 (S1/MENU/OK exits select mode & refreshes HUD)
    va_exit = 0x607f1b00
    s_exit = bytearray()
    s_exit += b"\xf8\xe1\x9f"                               # AND -97, d1
    s_exit += b"\xf8\x54\x1c"                               # MOVBU d1, (28, a0)
    s_exit += b"\xf8\x44\x1d"                               # MOVBU (29, a0), d1
    s_exit += b"\xf8\xe5\x01"                               # OR 1, d1
    s_exit += b"\xf8\x54\x1d"                               # MOVBU d1, (29, a0)
    s_exit += _jmp32(va_exit + len(s_exit), 0x613a03dc)
    place_stub(va_exit, s_exit, 0x20)

    # (b) key_down_select @ 0x607f1b20 (S9-style: press enters 3s select & auto-ON if OFF; press again toggles ON/OFF)
    va_kdn = 0x607f1b20
    s_kdn = bytearray()
    s_kdn += b"\xf8\x40\x1c"                                # MOVBU (28, a0), d0
    s_kdn += b"\xf8\xec\x20"                                # BTST 32, d0 (already physically held?)
    b_ign = len(s_kdn); s_kdn += b"\xc9\x00"                # BNE ignore_repeat
    s_kdn += b"\xfc\xa1" + struct.pack("<I", SYSTIM_PTR)    # MOV (0x60041ae8), a1
    s_kdn += b"\x79"                                        # MOV (a1), d2 (now_ms)
    s_kdn += bytes([0xf8, 0x04, DEADLINE_OFF])              # MOV (124, a0), d1 (deadline in uncached QSC4 RAM)
    s_kdn += b"\x88"                                        # MOV d2, d0
    s_kdn += b"\xf1\x04"                                    # SUB d1, d0 (now_ms - deadline)
    bge_pos = len(s_kdn); s_kdn += b"\xc2\x00"              # BGE enter_select (expired -> enter select)
    s_kdn += b"\xf8\x40\x1c"                                # MOVBU (28, a0), d0
    s_kdn += b"\xf8\xec\x40"                                # BTST 64, d0 (already in select mode?)
    beq_pos = len(s_kdn); s_kdn += b"\xc8\x00"              # BEQ enter_select
    # Already in select mode: toggle ON/OFF (force OFF if bank has 0 looks)
    s_kdn += b"\xf8\x24\x08"                                # MOV (8, a0), a1
    s_kdn += b"\xf8\x45\x24"                                # MOVBU (36, a1), d1
    s_kdn += b"\xa5\x00"                                    # CMP 0, d1
    beq_f0 = len(s_kdn); s_kdn += b"\xc8\x00"               # BEQ force_off
    s_kdn += b"\xfa\xe8\x10\x00"                            # XOR 0x10, d0
    bra_f1 = len(s_kdn); s_kdn += b"\xca\x00"               # BRA finish_select
    force_off = len(s_kdn)
    s_kdn += b"\xf8\xe0\xef"                                # AND -17, d0
    bra_f2 = len(s_kdn); s_kdn += b"\xca\x00"               # BRA finish_select
    enter_select = len(s_kdn)
    # S9-style entry: if bank has looks, auto-enable LUT (restores last slot / slot 1) so user sees film live!
    s_kdn += b"\xf8\x40\x1c"                                # MOVBU (28, a0), d0
    s_kdn += b"\xf8\x24\x08"                                # MOV (8, a0), a1
    s_kdn += b"\xf8\x45\x24"                                # MOVBU (36, a1), d1
    s_kdn += b"\xa5\x00"                                    # CMP 0, d1
    beq_f3 = len(s_kdn); s_kdn += b"\xc8\x00"               # BEQ finish_select (0 looks -> stay OFF)
    s_kdn += b"\xf8\xe4\x10"                                # OR 16, d0 (auto-ON!)
    finish_select = len(s_kdn)
    s_kdn += b"\xf8\xe4\xe0"                                # OR -32, d0 (0xE0 = init + select + held)
    s_kdn += b"\xf8\x50\x1c"                                # MOVBU d0, (28, a0)
    s_kdn += b"\xfa\xc2" + struct.pack("<H", TIMEOUT_MS)    # ADD 3000, d2
    s_kdn += bytes([0xf8, 0x18, DEADLINE_OFF])              # MOV d2, (124, a0) (uncached QSC4 RAM)
    s_kdn += b"\xf8\x44\x1d"                                # MOVBU (29, a0), d1
    s_kdn += b"\xf8\xe5\x01"                                # OR 1, d1
    s_kdn += b"\xf8\x54\x1d"                                # MOVBU d1, (29, a0)
    ignore_repeat = len(s_kdn)
    s_kdn += _jmp32(va_kdn + len(s_kdn), 0x613a0467)
    s_kdn[b_ign + 1] = ignore_repeat - b_ign
    s_kdn[bge_pos + 1] = enter_select - bge_pos
    s_kdn[beq_pos + 1] = enter_select - beq_pos
    s_kdn[beq_f0 + 1] = force_off - beq_f0
    s_kdn[bra_f1 + 1] = finish_select - bra_f1
    s_kdn[bra_f2 + 1] = finish_select - bra_f2
    s_kdn[beq_f3 + 1] = finish_select - beq_f3
    place_stub(va_kdn, s_kdn, 0x60)

    # (b2) key_up_clear @ 0x607f1d38 (clears ONLY bit5 physical held flag, keeps bit6 select mode)
    va_kup = 0x607f1d38
    s_kup = bytearray()
    s_kup += _call32(va_kup + len(s_kup), 0x60801c78, 0x00, 0x00)
    s_kup += b"\xb0\x00"                                    # CMP 0, a0
    b_kup_end = len(s_kup); s_kup += b"\xc8\x00"            # BEQ end
    s_kup += b"\xf8\x40\x1c"                                # MOVBU (28, a0), d0
    s_kup += b"\xf8\xe0\xdf"                                # AND -33, d0 (clear bit5 only!)
    s_kup += b"\xf8\x50\x1c"                                # MOVBU d0, (28, a0)
    kup_end = len(s_kup)
    s_kup += _jmp32(va_kup + len(s_kup), 0x613a0467)
    s_kup[b_kup_end + 1] = kup_end - b_kup_end
    place_stub(va_kup, s_kup, 0x28)

    # (c) dial_gate_ab @ 0x607f1b80 & dial_gate_c @ 0x607f1bc0 (auto-expire after 3s -> stock dial)
    def build_dial_gate(va, ok_target, stock_target):
        g = bytearray()
        g += b"\xf8\x44\x1c"                                # MOVBU (28, a0), d1
        g += b"\xf8\xed\x40"                                # BTST 64, d1
        b_st = len(g); g += b"\xc8\x00"                     # BEQ to_stock
        g += b"\xfc\xa1" + struct.pack("<I", SYSTIM_PTR)    # MOV (0x60041ae8), a1
        g += b"\x71"                                        # MOV (a1), d0
        g += bytes([0xf8, 0x04, DEADLINE_OFF])              # MOV (124, a0), d1 (uncached QSC4 RAM)
        g += b"\xf1\x04"                                    # SUB d1, d0
        b_ok = len(g); g += b"\xc0\x00"                     # BLT is_active
        g += b"\xf8\x44\x1c"                                # MOVBU (28, a0), d1
        g += b"\xf8\xe1\x9f"                                # AND -97, d1
        g += b"\xf8\x54\x1c"                                # MOVBU d1, (28, a0)
        g += b"\xf8\x44\x1d"                                # MOVBU (29, a0), d1
        g += b"\xf8\xe5\x01"                                # OR 1, d1
        g += b"\xf8\x54\x1d"                                # MOVBU d1, (29, a0)
        to_stock = len(g)
        g += _jmp32(va + len(g), stock_target)
        is_active = len(g)
        g += _jmp32(va + len(g), ok_target)
        g[b_st + 1] = to_stock - b_st
        g[b_ok + 1] = is_active - b_ok
        return g

    va_dg_ab = 0x607f1b80
    va_dg_c = 0x607f1bc0
    place_stub(va_dg_ab, build_dial_gate(va_dg_ab, 0x613a04f7, 0x613a0519), 0x40)
    place_stub(va_dg_c, build_dial_gate(va_dg_c, 0x613a0547, 0x613a056f), 0x40)

    # (d) dial_step_9state @ 0x607f1c00 (bidirectional OFF <-> 1..8 <-> OFF + refresh 3s deadline)
    va_step = 0x607f1c00
    s_st = bytearray()
    s_st += b"\xf8\x44\x1c"                                 # MOVBU (28, a0), d1
    s_st += b"\xf8\xed\x10"                                 # BTST 16, d1
    b_on = len(s_st); s_st += b"\xc9\x00"                   # BNE cur_on
    s_st += b"\x00"                                         # CLR d0 (idx = 0 = OFF)
    b_go = len(s_st); s_st += b"\xca\x00"                   # BRA do_step
    cur_on = len(s_st)
    s_st += b"\x84"                                         # MOV d1, d0
    s_st += b"\xf8\xe0\x0f"                                 # AND 15, d0
    s_st += b"\x40"                                         # INC d0 (idx = 1..count)
    do_step = len(s_st)
    s_st += b"\xaa\x00"                                     # CMP 0, d2
    b_bk = len(s_st); s_st += b"\xc0\x00"                   # BLT step_back
    s_st += b"\x40"                                         # INC d0
    s_st += b"\xac"                                         # CMP d3, d0
    b_w1 = len(s_st); s_st += b"\xc3\x00"                   # BLE write_state
    s_st += b"\x00"                                         # CLR d0
    b_w2 = len(s_st); s_st += b"\xca\x00"                   # BRA write_state
    step_back = len(s_st)
    s_st += b"\x28\xff"                                     # ADD -1, d0
    b_w3 = len(s_st); s_st += b"\xc2\x00"                   # BGE write_state
    s_st += b"\x8c"                                         # MOV d3, d0
    write_state = len(s_st)
    s_st += b"\xa0\x00"                                     # CMP 0, d0
    b_son = len(s_st); s_st += b"\xc9\x00"                  # BNE set_on
    s_st += b"\xf8\xe1\xcf"                                 # AND -49, d1 (OFF, keep last slot)
    s_st += b"\xf8\xe5\xc0"                                 # OR -64, d1 (init + select)
    b_sv = len(s_st); s_st += b"\xca\x00"                   # BRA save_state
    set_on = len(s_st)
    s_st += b"\x28\xff"                                     # ADD -1, d0
    s_st += b"\xf8\xe1\xc0"                                 # AND -64, d1
    s_st += b"\xf8\xe5\xd0"                                 # OR -48, d1 (init + select + ON)
    s_st += b"\xf2\x11"                                     # OR d0, d1
    save_state = len(s_st)
    s_st += b"\xf8\x54\x1c"                                 # MOVBU d1, (28, a0)
    s_st += b"\xfc\xa1" + struct.pack("<I", SYSTIM_PTR)     # MOV (0x60041ae8), a1
    s_st += b"\x71"                                         # MOV (a1), d0
    s_st += b"\xfa\xc0" + struct.pack("<H", TIMEOUT_MS)     # ADD 3000, d0
    s_st += bytes([0xf8, 0x10, DEADLINE_OFF])               # MOV d0, (124, a0) (uncached QSC4 RAM)
    s_st += b"\xf8\x44\x1d"                                 # MOVBU (29, a0), d1
    s_st += b"\xf8\xe5\x01"                                 # OR 1, d1
    s_st += b"\xf8\x54\x1d"                                 # MOVBU d1, (29, a0)
    s_st += _jmp32(va_step + len(s_st), 0x613a04aa)
    s_st[b_on + 1] = cur_on - b_on
    s_st[b_go + 1] = do_step - b_go
    s_st[b_bk + 1] = step_back - b_bk
    s_st[b_w1 + 1] = write_state - b_w1
    s_st[b_w2 + 1] = write_state - b_w2
    s_st[b_w3 + 1] = write_state - b_w3
    s_st[b_son + 1] = set_on - b_son
    s_st[b_sv + 1] = save_state - b_sv
    place_stub(va_step, s_st, 0x60)

    # (e) hud_check @ 0x607f1c60 (select mode -> '-OFF-' / '-1CC-'..'-80T-', normal -> hide / '1:CC'..'8:80T')
    va_hchk = 0x607f1c60
    s_hc = bytearray()
    s_hc += b"\xf8\xee\x40"                                 # BTST 64, d2
    b_nm1 = len(s_hc); s_hc += b"\xc8\x00"                  # BEQ normal_mode
    s_hc += b"\xfc\xa1" + struct.pack("<I", SYSTIM_PTR)     # MOV (0x60041ae8), a1
    s_hc += b"\x71"                                         # MOV (a1), d0
    s_hc += bytes([0xf8, 0x06, DEADLINE_OFF])               # MOV (124, a2), d1 (uncached QSC4 RAM)
    s_hc += b"\xf1\x04"                                     # SUB d1, d0
    b_sa = len(s_hc); s_hc += b"\xc0\x00"                   # BLT select_active
    s_hc += b"\xf8\xe2\x9f"                                 # AND -97, d2
    s_hc += b"\xf8\x5a\x1c"                                 # MOVBU d2, (28, a2)
    b_nm2 = len(s_hc); s_hc += b"\xca\x00"                  # BRA normal_mode
    select_active = len(s_hc)
    s_hc += b"\xf8\xee\x10"                                 # BTST 16, d2
    b_son2 = len(s_hc); s_hc += b"\xc9\x00"                 # BNE select_on
    s_hc += b"\x8a\x10"                                     # MOV 16, d2 ('-OFF-')
    s_hc += _jmp32(va_hchk + len(s_hc), 0x6164071c)
    select_on = len(s_hc)
    s_hc += b"\x88"                                         # MOV d2, d0
    s_hc += b"\xf8\xe0\x0f"                                 # AND 15, d0
    s_hc += b"\xac"                                         # CMP d3, d0
    b_hd1 = len(s_hc); s_hc += b"\xc6\x00"                  # BCC to_hide
    s_hc += b"\x28\x08"                                     # ADD 8, d0 (8..15 -> '-1CC-'..'-80T-')
    s_hc += b"\x82"                                         # MOV d0, d2
    s_hc += _jmp32(va_hchk + len(s_hc), 0x6164071c)
    normal_mode = len(s_hc)
    s_hc += b"\xf8\xee\x10"                                 # BTST 16, d2
    b_hd2 = len(s_hc); s_hc += b"\xc8\x00"                  # BEQ to_hide
    s_hc += b"\x88"                                         # MOV d2, d0
    s_hc += b"\xf8\xe0\x0f"                                 # AND 15, d0
    s_hc += b"\xac"                                         # CMP d3, d0
    b_hd3 = len(s_hc); s_hc += b"\xc6\x00"                  # BCC to_hide
    s_hc += b"\x82"                                         # MOV d0, d2 (0..7 -> '1:CC'..'8:80T')
    s_hc += _jmp32(va_hchk + len(s_hc), 0x6164071c)
    to_hide = len(s_hc)
    s_hc += _jmp32(va_hchk + len(s_hc), 0x616407b9)
    s_hc[b_nm1 + 1] = normal_mode - b_nm1
    s_hc[b_sa + 1] = select_active - b_sa
    s_hc[b_nm2 + 1] = normal_mode - b_nm2
    s_hc[b_son2 + 1] = select_on - b_son2
    s_hc[b_hd1 + 1] = to_hide - b_hd1
    s_hc[b_hd2 + 1] = to_hide - b_hd2
    s_hc[b_hd3 + 1] = to_hide - b_hd3
    place_stub(va_hchk, s_hc, 0x60)

    # (f) hud_set @ 0x607f1cc0 & hud_rst @ 0x607f1ce0
    va_hset = 0x607f1cc0
    s_hs = bytearray()
    s_hs += b"\x80\x11"                                     # MOV 17, d0
    s_hs += b"\xfa\x73\x80\x00"                             # MOVHU d0, (128, a3)
    s_hs += b"\x88"                                         # MOV d2, d0
    s_hs += b"\xf8\xc0\x04"                                 # ASL 4, d0
    s_hs += b"\xfc\xdc" + struct.pack("<I", hud_str_base)   # MOV hud_str_base, a0
    s_hs += b"\xf1\x50"                                     # ADD a0, d0
    s_hs += b"\x42\x0c"                                     # MOV d0, (12, SP)
    s_hs += _jmp32(va_hset + len(s_hs), 0x61640776)
    place_stub(va_hset, s_hs, 0x20)

    va_hrst = 0x607f1ce0
    s_hr = bytearray()
    s_hr += b"\x80\x19"                                     # MOV 25, d0
    s_hr += b"\xfa\x73\x80\x00"                             # MOVHU d0, (128, a3)
    s_hr += b"\x00"                                         # CLR d0
    s_hr += b"\x9c"                                         # MOV a3, a0
    s_hr += _call32(va_hrst + len(s_hr), 0x60ead618, 0xE0, 0x10)
    s_hr += _jmp32(va_hrst + len(s_hr), 0x616407ee)
    place_stub(va_hrst, s_hr, 0x20)

    # (g) s1_exit_hook @ 0x607f1d00 (hooked at 0x60ce59cb after obs-dispatch; msg 0x971e = S1 half-press -> instant exit!)
    va_s1 = 0x607f1d00
    s_s1 = bytearray()
    s_s1 += b"\xfa\xb4\x8c\x01"                             # MOV (396, SP), d0
    s_s1 += b"\xfc\xc8\x1e\x97\x00\x00"                     # CMP 0x0000971e, d0 (S1 half-press shutter, imm32!)
    b_s1_no = len(s_s1); s_s1 += b"\xc9\x00"                # BNE do_cmp
    s_s1 += _call32(va_s1 + len(s_s1), 0x60801c78, 0x00, 0x00)
    s_s1 += b"\xb0\x00"                                     # CMP 0, a0
    b_s1_r1 = len(s_s1); s_s1 += b"\xc8\x00"                # BEQ restore_d0
    s_s1 += b"\xf8\x44\x1c"                                 # MOVBU (28, a0), d1
    s_s1 += b"\xf8\xed\x40"                                 # BTST 64, d1
    b_s1_r2 = len(s_s1); s_s1 += b"\xc8\x00"                # BEQ restore_d0
    s_s1 += b"\xf8\xe1\x9f"                                 # AND -97, d1 (clear select & held)
    s_s1 += b"\xf8\x54\x1c"                                 # MOVBU d1, (28, a0)
    s_s1 += b"\xf8\x44\x1d"                                 # MOVBU (29, a0), d1
    s_s1 += b"\xf8\xe5\x01"                                 # OR 1, d1 (redraw HUD)
    s_s1 += b"\xf8\x54\x1d"                                 # MOVBU d1, (29, a0)
    s1_rest = len(s_s1)
    s_s1 += b"\xfa\xb4\x8c\x01"                             # MOV (396, SP), d0 (exact restore)
    s1_cmp = len(s_s1)
    s_s1 += b"\xac"                                         # CMP d3, d0 (original @ 0x60ce59cf)
    s_s1 += _jmp32(va_s1 + len(s_s1), 0x60ce59d0)
    s_s1[b_s1_no + 1] = s1_cmp - b_s1_no
    s_s1[b_s1_r1 + 1] = s1_rest - b_s1_r1
    s_s1[b_s1_r2 + 1] = s1_rest - b_s1_r2
    place_stub(va_s1, s_s1, 0x38)

    # --- 5. Patch ui_cave, GUI S1 dispatch & sd_ind hook sites (with exact before-byte checks) ---
    def patch_site(va, old_hex, new_bytes, name):
        old_b = bytes.fromhex(old_hex)
        check(len(new_bytes) == len(old_b), f"Site {name} len mismatch")
        off = va - BASE
        check(bytes(img[off:off + len(old_b)]) == old_b, f"Site {name} before-bytes mismatch @ 0x{va:08x}")
        img[off:off + len(new_bytes)] = new_bytes

    # ui_cave & S1 hooks:
    patch_site(0x613a03d6, "f8e19ff8541c", _jmp32(0x613a03d6, va_exit) + b"\xcb", "ui_other_key_exit")
    patch_site(0x613a0400, "f8401cf8ec40c961", _jmp32(0x613a0400, va_kdn) + b"\xcb" * 3, "ui_key_down_loaded")
    patch_site(0x613a041a, "f8401cf8ec40c947", _jmp32(0x613a041a, va_kdn) + b"\xcb" * 3, "ui_key_down_fresh")
    patch_site(0x613a042d, "dd4b1846ff0000", _jmp32(0x613a042d, va_kup) + b"\xcb" * 2, "ui_key_up_clear_held")
    patch_site(0x613a0486, "f8441c84f8e00f", _jmp32(0x613a0486, va_step) + b"\xcb" * 2, "ui_dial_step_9state")
    patch_site(0x613a04ef, "f8441cf8ed40c824", _jmp32(0x613a04ef, va_dg_ab) + b"\xcb" * 3, "ui_dial_gate_ab")
    patch_site(0x613a053f, "f8441cf8ed40c82a", _jmp32(0x613a053f, va_dg_c) + b"\xcb" * 3, "ui_dial_gate_c")
    patch_site(0x60ce59cb, "fab48c01ac", _jmp32(0x60ce59cb, va_s1), "gui_s1_instant_exit")

    # sd_ind hooks:
    patch_site(0x61640709, "f8ee10c905ccab00", _jmp32(0x61640709, va_hchk) + b"\xcb" * 3, "sd_ind_check")
    patch_site(0x61640752, "8f30", b"\x8f\x70", "sd_ind_width_tft")
    patch_site(0x6164075d, "8f30", b"\x8f\x70", "sd_ind_width_evf")
    patch_site(0x61640767, "8051f8930c882831f8930e00f89310", _jmp32(0x61640767, va_hset) + b"\xcb" * 10, "sd_ind_set")
    patch_site(0x61640796, "3d210c", b"\x5d\x0c\xcb", "sd_ind_str_load")
    patch_site(0x616407e5, "009cdd31ce86ffe010", _jmp32(0x616407e5, va_hrst) + b"\xcb" * 4, "sd_ind_rst")

    log(f"  [UX] EVF/LCD HUD fixed (fid=25->17, width=112px): normal={', '.join(h for _, h, _ in labels)}")
    log("  [UX] Mode 3 active: Short-press=3s Select/Toggle, Dial=OFF<->1..8, S1/3s=Instant Exit")


def write_om_emu_patch_json(stock_bytes, stock_img, patched_img, out_path, log=print):
    """Export expanded runtime diff as om-emu format-1 mods.json for simulator verification."""
    edits = []
    raw_edits = []
    n = len(stock_img)
    i = 0
    while i < n:
        if stock_img[i] != patched_img[i]:
            j = i + 1
            while j < n and patched_img[j] != stock_img[j]:
                j += 1
            va = BASE + i
            chunk = bytes(patched_img[i:j])
            edits.append([0, f"0x{va:08x}", chunk.hex()])
            raw_edits.append((0, va, chunk))
            i = j
        else:
            i += 1
    patch_doc = {
        "format": 1,
        "firmware": {
            "name": "OLY_E_139_1600_0000_0000.BIN",
            "sha256": hashlib.sha256(stock_bytes).hexdigest(),
            "size": len(stock_bytes),
        },
        "mods": [{
            "id": "custom_e139",
            "stock_sha256": modcore.stock_digest(stock_img, raw_edits),
            "edits": edits,
        }],
    }
    Path(out_path).write_text(json.dumps(patch_doc), encoding="utf-8")
    log(f"  Exported om-emu overlay ({len(edits)} edits) to {out_path}")


def load_source_a_edits(mods_path, ids=("iso_auto_low", "stack_any_lens")):
    """Load pre-assembled, camera-verified Source A edits from E-M1-Miii/builder/mods.json."""
    pack = modcore.load_pack(str(mods_path))
    by_id = {m["id"]: m for m in pack["mods"]}
    records = []
    for mid in ids:
        m = by_id[mid]
        records.append((mid, m["stock_sha256"], m["edits"]))
    return records


def build_curated_film_cfg(log=print):
    """Build the curated 8-film Quasi LUT config (CC, NC, Ricoh Neg, Ricoh Pos, Portra, Gold, Kodachrome, CineStill)."""
    import quasi_lut
    import looks_library

    profiles = []
    for key, title, _menu_lbl, _hud_lbl, _sel_lbl, extra in CURATED_FILM_SPEC:
        if key in CUSTOM_RECIPES:
            lk = CUSTOM_RECIPES[key]
            rec = {
                "name": title,
                "modes": list(quasi_lut.DEFAULT_MODES),
                "art": True,
                "hue": list(lk["hue"]),
                "light": list(lk["light"]),
                "sat_native": [int(s * 200) for s in lk["sat"]],
            }
            for opt in ("shadows", "highlights", "blacks", "whites", "matrix"):
                if opt in lk:
                    rec[opt] = lk[opt]
        else:
            lk = looks_library.LOOKS[key]
            rec = {
                "name": title,
                "modes": list(quasi_lut.DEFAULT_MODES),
                "art": True,
                "hue": list(lk["hue"]),
                "light": list(lk["light"]),
                "sat_native": [int(s * 200) for s in lk["sat"]],
            }
        rec.update(extra)
        profiles.append(rec)
    log(f"  [LUT] Loaded curated 8-film pack: {', '.join(p['name'] for p in profiles)}")
    return quasi_lut.normalise({"profiles": profiles, "default": {"on": False, "profile": 1}}, allow_empty=True)


def build_quasi_cfg(cube_paths, quality="fast", use_film_pack=True, log=print):
    """Build Quasi LUT config dict from 0..8 .cube/.xmp/.lrtemplate files or curated film pack."""
    import quasi_lut
    if not cube_paths:
        if use_film_pack:
            return build_curated_film_cfg(log=log)
        return quasi_lut.normalise({"profiles": [], "default": {"on": False, "profile": 1}}, allow_empty=True)

    check(len(cube_paths) <= 8, f"At most 8 LUT files supported (got {len(cube_paths)})")
    import quasi_fit
    profiles = []
    for i, p in enumerate(cube_paths, 1):
        lp = Path(p)
        check(lp.is_file(), f"LUT file not found: {lp}")
        log(f"  [LUT {i}/{len(cube_paths)}] Fitting {lp.name} (quality={quality})...")
        grade = quasi_fit.load_grade(str(lp))
        res = quasi_fit.fit(grade, level="full", quality=quality)
        rec = dict(res["recipe"])
        rec["name"] = lp.stem[:18]
        profiles.append(rec)
    return quasi_lut.normalise({"profiles": profiles, "default": {"on": False, "profile": 1}}, allow_empty=True)


def collect_source_b_patches(profile_path, quasi_asset_path, quasi_cfg):
    """Collect Source B patches (ring-native, wifi-5ghz, quasi-lut) with C1 loader_bank1 merge."""
    import quasi_lut

    em1 = json.loads(Path(profile_path).read_text(encoding="utf-8"))
    qlut = json.loads(Path(quasi_asset_path).read_text(encoding="utf-8"))

    entries = []
    loader_bank1_off = qlut["menu"]["loader_bank1"]["address"] - BASE
    loader_bank1_stock = b"\xfc\xcc" + struct.pack("<I", qlut["menu"]["loader_bank1"]["stock"])
    loader_bank1_end = qlut["menu"]["loader_bank1"]["needed_at_least"]

    for fid in ("ring-native", "wifi-5ghz"):
        feat = next(f for f in em1["features"] if f["id"] == fid)
        for p in feat["patches"]:
            blk = p["block"]
            off = p["offset"]
            old = base64.b64decode(p["old"])
            new = base64.b64decode(p["new"])
            lbl = p.get("label", fid)
            if blk == 0 and off == loader_bank1_off:
                check(old == loader_bank1_stock, f"Unexpected stock loader_bank1 bytes in {fid}")
                check(len(new) == 6 and new[:2] == b"\xfc\xcc", f"Unexpected new loader_bank1 format in {fid}")
                ring_end = struct.unpack_from("<I", new, 2)[0]
                loader_bank1_end = max(loader_bank1_end, ring_end)
                continue
            entries.append((fid, blk, off, old, new, lbl))

    merged_loader = b"\xfc\xcc" + struct.pack("<I", loader_bank1_end)
    entries.append((
        "loader_bank1_merged", 0, loader_bank1_off,
        loader_bank1_stock, merged_loader,
        f"merged_loader_bank1(0x{loader_bank1_end:08x})"
    ))

    for s in qlut["sites"]:
        entries.append(("quasi-lut", 0, s["offset"], base64.b64decode(s["old"]),
                        base64.b64decode(s["new"]), "site_" + s["label"]))
    for s in qlut["ui"]["sites"]:
        entries.append(("quasi-lut", 0, s["offset"], base64.b64decode(s["old"]),
                        base64.b64decode(s["new"]), "ui_" + s["label"]))

    cave = base64.b64decode(qlut["cave"])
    entries.append(("quasi-lut", 0, qlut["cave_offset"], b"\xff" * len(cave), cave, "quasi_code"))

    ui_cave = base64.b64decode(qlut["ui"]["cave"])
    entries.append(("quasi-lut", 0, qlut["ui"]["cave_offset"], b"\xff" * len(ui_cave), ui_cave, "quasi_ui_code"))

    pt_table = quasi_lut.table(quasi_cfg, "em1iii-1.6")
    check(len(pt_table) == qlut["table_size"], f"PT table size mismatch: {len(pt_table)} vs {qlut['table_size']}")
    entries.append(("quasi-lut", 0, qlut["table_offset"], b"\xff" * len(pt_table), pt_table, "quasi_pt_table"))

    for p in qlut["sd_loader"]["patches"]:
        entries.append(("quasi-lut", p.get("block", 0), p["offset"],
                        base64.b64decode(p["old"]), base64.b64decode(p["new"]), p["label"]))

    menu = qlut["menu"]
    sb = base64.b64decode(menu["standalone_block"])
    check(hashlib.sha256(sb).hexdigest() == menu["standalone_block_sha256"], "quasi standalone_block hash mismatch")
    menu_off = menu["origin"] - menu["runtime_base"]
    entries.append(("quasi-lut", 0, menu_off, b"\xff" * len(sb), sb, "quasi_menu_block"))

    for e in menu["standalone_edits"]:
        entries.append(("quasi-lut", e.get("block", 0), e["offset"],
                        base64.b64decode(e["old"]), base64.b64decode(e["new"]), e["label"]))

    return entries, loader_bank1_end


def build_firmware(stock_path, output_path, version=0x1601, cube_paths=(), sd_bank_out=None,
                   quality="fast", zh_localize=True, use_film_pack=True, log=print):
    """Build the merged E-M1 Mark III custom firmware and verify all checksums."""
    stock_path = Path(stock_path).resolve()
    output_path = Path(output_path).resolve()
    check(stock_path != output_path, "Refusing to overwrite stock firmware!")

    log(f"1. Reading & verifying stock firmware: {stock_path}")
    stock_bytes = olyfw.read(str(stock_path))
    modcore.verify_stock(stock_bytes)
    blocks = olyfw.unpack_blocks(stock_bytes)
    check(all(b["stored"] == b["calc"] for b in blocks), "Stock firmware has a bad block checksum")

    main_raw = blocks[0]["plain"]
    stock_img = modcore.runtime_image(main_raw)
    img = bytearray(stock_img)
    plains = [bytearray(b["plain"]) for b in blocks]
    owner = {}

    def apply_patch(fid, blk, off, new_bytes, old_bytes=None, label=""):
        buf = img if blk == 0 else plains[blk]
        check(0 <= off and off + len(new_bytes) <= len(buf), f"Patch out of range: {fid}/{label} blk={blk} off=0x{off:x}")
        if old_bytes is not None:
            actual = bytes(buf[off:off + len(old_bytes)])
            check(actual == old_bytes, f"Stock byte mismatch at {fid}/{label} blk={blk} off=0x{off:x}")
        for pos in range(off, off + len(new_bytes)):
            prev = owner.get((blk, pos))
            check(prev is None or prev == fid,
                  f"BYTE OVERLAP at blk={blk} off=0x{pos:x} (VA 0x{BASE+pos:08x}): '{prev}' vs '{fid}' ({label})")
            owner[(blk, pos)] = fid
        buf[off:off + len(new_bytes)] = new_bytes

    log("2. Applying Source A patches (iso_auto_low, stack_any_lens)...")
    src_a = load_source_a_edits(MODS_JSON)
    for mid, stock_sha, edits in src_a:
        check(modcore.stock_digest(img, edits, plains) == stock_sha, f"Source A stock digest mismatch for {mid}")
        for blk, addr, new in edits:
            off = addr - BASE if blk == 0 else addr
            apply_patch(mid, blk, off, new, old_bytes=None, label=f"0x{addr:x}")
        log(f"  + {mid}: {len(edits)} edits applied")

    log("3. Preparing Quasi LUT & collecting Source B patches (ring-native, wifi-5ghz, quasi-lut)...")
    quasi_cfg = build_quasi_cfg(cube_paths, quality=quality, use_film_pack=use_film_pack, log=log)
    src_b, merged_end = collect_source_b_patches(PROFILE_JSON, QUASI_ASSET_JSON, quasi_cfg)
    log(f"  * Conflict C1 resolved: loader_bank1 (0x60046584) -> 0x{merged_end:08x}")

    counts = {}
    for fid, blk, off, old, new, lbl in src_b:
        apply_patch(fid, blk, off, new, old_bytes=old, label=lbl)
        counts[fid] = counts.get(fid, 0) + 1
    for fid, cnt in counts.items():
        log(f"  + {fid}: {cnt} patches applied (all before-bytes verified)")

    if zh_localize:
        log("4. Injecting Simplified Chinese UI localization (verified against stock CHS font)...")
        apply_zh_localization(img, plains, log=log)

    log("4b. Applying Quasi LUT UX enhancements (H1 preview, film names, HUD fid=17, 1-button cycle)...")
    apply_lut_ux_enhancements(img, quasi_cfg, log=log)

    log("5. Recompressing Block 0 (Blob A / Blob B) & verifying round-trip...")
    out_main = modcore.rebuild_main(main_raw, img)

    # Export om-emu expanded overlay JSON for direct simulator verification
    output_path.parent.mkdir(parents=True, exist_ok=True)
    write_om_emu_patch_json(stock_bytes, stock_img, img, output_path.with_suffix(".om_emu_patch.json"), log=log)

    log(f"6. Repacking 6 firmware blocks (version=0x{version:04x}) & computing checksums...")
    out = bytearray()
    for i, b in enumerate(blocks):
        head, tail = bytearray(b["head"]), bytearray(b["tail"])
        plain = out_main if i == 0 else bytes(plains[i])
        if i == 0:
            struct.pack_into("<H", head, 16, version)
            struct.pack_into("<H", tail, 16, version)
        out += olyfw.build_block(bytes(head), plain, bytes(tail))

    check(len(out) == len(stock_bytes), f"Output size changed: {len(out)} != {len(stock_bytes)}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(out)

    # Also write unpacked main block for direct om-emu testing
    main_dump = output_path.with_suffix(".main.bin")
    main_dump.write_bytes(out_main)

    again = olyfw.unpack_blocks(output_path.read_bytes())
    check(all(b["stored"] == b["calc"] for b in again), "Output block checksum verification FAILED")
    check(again[0]["info"]["model"] == modcore.MODEL_ID, "Model ID changed")
    out_sha = hashlib.sha256(out).hexdigest()
    log(f"SUCCESS: wrote {output_path} ({len(out)} bytes)")
    log(f"  SHA-256: {out_sha}")
    log(f"  Version: 0x{again[0]['info']['version']:04x}  All 6 block checksums: OK")

    if sd_bank_out is not None and quasi_cfg.get("profiles"):
        import quasi_bank_v4
        bank_bytes = quasi_bank_v4.encode(quasi_cfg, 1)
        sd_dir = Path(sd_bank_out)
        sd_dir.mkdir(parents=True, exist_ok=True)
        for fn in ("QLU40.BIN", "QLU41.BIN"):
            (sd_dir / fn).write_bytes(bank_bytes)
        log(f"  Exported QSB4 SD bank ({len(bank_bytes)} bytes, {len(quasi_cfg['profiles'])} looks) to {sd_dir / 'QLU40.BIN'} & QLU41.BIN")

    return output_path


def main():
    ap = argparse.ArgumentParser(description="Build merged Olympus E-M1 Mark III (E139 v1.6) custom firmware")
    ap.add_argument("--stock", default=str(STOCK_DEFAULT), help="Path to stock OLY_E_139_1600_0000_0000.BIN")
    ap.add_argument("--output", default=str(ROOT / "build" / "E1399999.BIN"), help="Output firmware path")
    ap.add_argument("--version", default="0x1601", help="Firmware version hex (e.g. 0x1601)")
    ap.add_argument("--cube", nargs="*", default=[], help="Up to 8 .cube / .xmp / .lrtemplate LUT files")
    ap.add_argument("--sd-bank-out", default=str(ROOT / "build" / "sd_card"), help="Output folder for SD card QLU40.BIN / QLU41.BIN")
    ap.add_argument("--quality", choices=("fast", "normal"), default="fast", help="LUT fitting quality")
    ap.add_argument("--no-zh-localize", action="store_true", help="Disable Chinese UI localization")
    ap.add_argument("--no-film-pack", action="store_true", help="Do not load curated 8-film pack when --cube is empty")
    args = ap.parse_args()
    build_firmware(
        stock_path=args.stock,
        output_path=args.output,
        version=int(args.version, 0),
        cube_paths=args.cube,
        sd_bank_out=args.sd_bank_out,
        quality=args.quality,
        zh_localize=not args.no_zh_localize,
        use_film_pack=not args.no_film_pack,
    )


if __name__ == "__main__":
    main()

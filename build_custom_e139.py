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
    ("cl_chrome", "Classic Chrome", "[1] Classic Chrome", "1:CC",  "1:CC",  {"shadows": {"color": "blue-cyan", "strength": 1}, "blacks": -1}),
    ("cl_neg",    "Classic Neg",    "[2] Classic Neg",    "2:NC",  "2:NC",  {"shadows": {"color": "green-cyan", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": -1}),
    ("ricoh_neg", "Ricoh Neg",      "[3] Ricoh GR-Neg",   "3:GRN", "3:GRN", {}),
    ("ricoh_pos", "Ricoh Pos",      "[4] Ricoh GR-Pos",   "4:GRP", "4:GRP", {}),
    ("portra",    "Portra 400",     "[5] Portra 400",     "5:POR", "5:POR", {"highlights": {"color": "yellow", "strength": 1}, "blacks": 1, "whites": -1}),
    ("gold",      "Gold 200",       "[6] Gold 200",       "6:GLD", "6:GLD", {"shadows": {"color": "orange-red", "strength": 1}, "highlights": {"color": "yellow", "strength": 2}, "blacks": 1}),
    ("kchrome",   "Kodachrome 64",  "[7] Kodachrome 64",  "7:K64", "7:K64", {"shadows": {"color": "blue", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": -2, "whites": 1}),
    ("cinestill", "CineStill 800T", "[8] CineStill 800T", "8:80T", "8:80T", {"shadows": {"color": "blue", "strength": 2}, "highlights": {"color": "orange-red", "strength": 2}}),
]

# Phase 3 Chinese UI strings (all characters verified against stock E139 Simplified Chinese font!)
ZH_STRINGS = {
    # (VA, byte_slot_len, expected_stock_utf16_prefix, new_zh_text)
    "0x7f10_badge": (0x613a0610, 12,  "Q-LUT",     "LUT"),
    "0x7f11_title": (0x613a061c, 20,  "Quasi LUT", "自定义LUT"),
    "0x7f12_help":  (0x613a0630, 124, "Press: Quasi LUT on / off.\nHold + dial: next / previous look.",
                     "短按: 开启/关闭自定义LUT。\n按住+拨盘或方向键左右: 切换LUT。"),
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


def apply_lut_ux_enhancements(img, quasi_cfg, nova_card=False, log=print):
    """Apply Quasi LUT UX & dynamic SD-name enhancements (strict-audited in om-emu):
      1. Fix H1 left-tab preview blank row (sibling 0x13ce descriptors 0x611b3aac & 0x6120b17c).
      2. Full film names in H1 menu ('1. Classic Chrome'..'8. CineStill 800T').
      3. Fix missing slot 6/8 & yellow tofu in EVF/LCD HUD (fid=25->17, width=48->112px),
         and read LIVE custom LUT names directly from SD card QLU40.BIN (chunk2 + 10400 + slot*20)
         with built-in fallback ('1:CC'..'8:80T') if empty.
      4. Keep 100% stock hardware-proven button logic (short-press = ON/OFF, hold + dial = prev/next)
         AND add hold + D-pad Left/Right (0x01000012 / 0x01000016) prev/next switching!
    """
    DPAD_HELD_OFF = 124       # 0x7c: 1B debounce flag inside 16KB uncached QSC4 RAM (0xa1xxxxxx)
    PREV_LUT_OFF = 125        # 0x7d: 1B saved prev_lut_idx (ON/OFF + slot) on Toggle open
    LUT_KEY_HELD_OFF = 126    # 0x7e: 1B edge-latch for LUT key Down/Up (Olympus dispatches key 6x!)
    OK_SWALLOW_OFF = 127      # 0x7f: 1B latch so all 6 OK:down hits are swallowed without opening SCP
    HUD_BUF_OFF = 128         # 0x80: 12B UTF-16LE dynamic HUD buffer inside uncached QSC4 RAM
    TOGGLE_COOLDOWN_OFF = 144 # 0x90: 1B anti-bounce / anti-async-reentry cooldown (in OSD1 flips)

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

    # --- Verify free string cave (0x60247220..0x60247400) and code cave (0x607f1b00..0x607f1d00) ---
    str_cave_off = 0x60247220 - BASE
    check(all(b == 0xFF for b in img[str_cave_off:str_cave_off + 0x1e0]),
          "String cave 0x60247220..0x60247400 is not free 0xFF")
    code_cave_off = 0x607f1b00 - BASE
    check(all(b == 0xFF for b in img[code_cave_off:code_cave_off + 0x200]),
          "PRE_BLOB_A code cave 0x607f1b00..0x607f1d00 is not free 0xFF")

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

    # --- 3. Fallback EVF/LCD HUD UTF-16LE labels @ 0x602472c0 (8 x 16B) ---
    hud_str_base = 0x602472c0
    for idx, (_, hud_lbl, _) in enumerate(labels):
        check(1 <= len(hud_lbl) <= 5, f"HUD label must be 1..5 chars: {hud_lbl!r}")
        check(all(c in HUD_FID17_CHARS for c in hud_lbl), f"Invalid fid=17 char in HUD label: {hud_lbl!r}")
        enc = hud_lbl.encode("utf-16le") + b"\x00\x00"
        str_va = hud_str_base + idx * 16
        img[str_va - BASE:str_va - BASE + len(enc)] = enc

    # --- 4. Assemble clean stubs in PRE_BLOB_A (0x607f1b00..0x607f1d00) ---
    def place_stub(va, data, max_len):
        check(len(data) <= max_len, f"Stub @ 0x{va:08x} size {len(data)} > {max_len}")
        img[va - BASE:va - BASE + len(data)] = data

    # (a) dpad_lr_hook @ 0x607f1b00 (hooked at 0x613a03d6 when lut_overlay_active / key-held bit6 == 1)
    #     d3 = raw key:
    #       0x01000012=LeftDn, 0x01000013=LeftUp, 0x01000016=RightDn, 0x01000017=RightUp -> step LUT & swallow!
    #       Other keys (MENU 0x0100001E, PLAY 0x01000022, Mode Dial 0x01000006, etc.):
    #         clear lut_overlay_active + clear OSD1 card + pass through to 0x613a03dc!
    #     (Note: OK key 0x02000004/0x02010004 and S1/S2 0x02000100/01 are handled atomically in va_s1_pass @ 0x600467f3!)
    va_card_draw = None
    va_card_clear = None
    va_card_draw_buf = None
    if nova_card:
        sys.path.insert(0, str(ROOT / "tools"))
        import nova_lut_card
        # Place NOVA OSD1 LUT Switcher Card inside REAL-HARDWARE-PROVEN Bank 1 (0x60247500..0x60248f00),
        # loaded cleanly by loader_bank1 (0x60046584 -> 0x60249100)! Never put code past Bank 3 0x607f2000!
        card_va = 0x60247500
        card_payload, va_card_draw, va_card_clear, va_card_draw_buf = nova_lut_card.assemble_nova_lut_card(card_va)
        c_off = card_va - BASE
        check(card_va + len(card_payload) <= 0x60248f00,
              f"NOVA card payload ({len(card_payload)}B) exceeds Bank 1 0x60248f00 limit")
        check(all(b == 0xFF for b in img[c_off:c_off + len(card_payload)]),
              f"Bank 1 cave 0x{card_va:08x}..0x{card_va+len(card_payload):08x} not free 0xFF")
        img[c_off:c_off + len(card_payload)] = card_payload
        log(f"  [NOVA-CARD] OSD1 LUT Switcher Card @ Bank1 0x{card_va:08x} ({len(card_payload)}B, draw=0x{va_card_draw:08x}, draw_buf=0x{va_card_draw_buf:08x}, clear=0x{va_card_clear:08x})")

    va_dpad = 0x607f1b00
    s_dp = bytearray()
    s_dp += b"\xfc\xcb\x12\x00\x00\x01"                     # CMP 0x01000012, d3 (Left Down?)
    b_ldn = len(s_dp); s_dp += b"\xc8\x00"                  # BEQ is_left_dn
    s_dp += b"\xfc\xcb\x16\x00\x00\x01"                     # CMP 0x01000016, d3 (Right Down?)
    b_rdn = len(s_dp); s_dp += b"\xc8\x00"                  # BEQ is_right_dn
    s_dp += b"\xfc\xcb\x13\x00\x00\x01"                     # CMP 0x01000013, d3 (Left Up?)
    b_lup = len(s_dp); s_dp += b"\xc8\x00"                  # BEQ is_lr_up
    s_dp += b"\xfc\xcb\x17\x00\x00\x01"                     # CMP 0x01000017, d3 (Right Up?)
    b_rup = len(s_dp); s_dp += b"\xc8\x00"                  # BEQ is_lr_up
    if nova_card and va_card_clear is not None:
        # In Toggle Mode, NEVER clear bit6 in va_dpad!
        # Real hardware sends idle/key-list events (e.g. 0x01000006) through ui_cave right after key release;
        # ALL real exit keys (S1, S2, OK, MENU, PLAY, Mode Dial) are handled atomically in va_s1_pass @ 0x600467f3!
        s_dp += _jmp32(va_dpad + len(s_dp), 0x613a03dc)
    else:
        # Hold mode: any other key clears debounce & bit6/5 and passes through
        s_dp += b"\x00"
        s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])
        s_dp += b"\xf8\xe1\x9f"
        s_dp += b"\xf8\x54\x1c"
        s_dp += _jmp32(va_dpad + len(s_dp), 0x613a03dc)
    is_lr_up = len(s_dp)
    s_dp += b"\x00"                                         # CLR d0
    s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])              # MOVBU d0, (124, a0)
    s_dp += _jmp32(va_dpad + len(s_dp), 0x613a0467)         # swallow key-up
    is_left_dn = len(s_dp)
    s_dp += bytes([0xf8, 0x40, DPAD_HELD_OFF])              # MOVBU (124, a0), d0
    s_dp += b"\xa0\x00"                                     # CMP 0, d0
    b_sw1 = len(s_dp); s_dp += b"\xc9\x00"                  # BNE swallow (debounce)
    s_dp += b"\x80\x01"                                     # MOV 1, d0
    s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])              # MOVBU d0, (124, a0)
    s_dp += b"\x80\xff"                                     # MOV -1, d0 (prev LUT)
    b_go = len(s_dp); s_dp += b"\xca\x00"                   # BRA do_step
    is_right_dn = len(s_dp)
    s_dp += bytes([0xf8, 0x40, DPAD_HELD_OFF])              # MOVBU (124, a0), d0
    s_dp += b"\xa0\x00"                                     # CMP 0, d0
    b_sw2 = len(s_dp); s_dp += b"\xc9\x00"                  # BNE swallow (debounce)
    s_dp += b"\x80\x01"                                     # MOV 1, d0
    s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])              # MOVBU d0, (124, a0)
    # d0 is already +1 (next LUT)!
    do_step = len(s_dp)
    s_dp += _call32(va_dpad + len(s_dp), 0x613a0470, 0xC0, 0x0C)  # CALL dial_step [d2,d3], 12
    s_dp += _call32(va_dpad + len(s_dp), 0x60801c78, 0x00, 0x00)  # reload a0 = QSC4
    s_dp += b"\xb0\x00"                                     # CMP 0, a0
    b_sw3 = len(s_dp); s_dp += b"\xc8\x00"                  # BEQ swallow
    s_dp += b"\xf8\x44\x1d"                                 # MOVBU (29, a0), d1
    s_dp += b"\xf8\xe5\x01"                                 # OR 1, d1 (redraw HUD)
    s_dp += b"\xf8\x54\x1d"                                 # MOVBU d1, (29, a0)
    swallow = len(s_dp)
    s_dp += _jmp32(va_dpad + len(s_dp), 0x613a0467)         # swallow key (no AF move!)
    for b_idx, tgt in [(b_ldn, is_left_dn), (b_rdn, is_right_dn), (b_lup, is_lr_up), (b_rup, is_lr_up),
                       (b_sw1, swallow), (b_go, do_step), (b_sw2, swallow), (b_sw3, swallow)]:
        check(0 < tgt - b_idx < 127, f"dpad branch overflow: {tgt - b_idx}")
        s_dp[b_idx + 1] = (tgt - b_idx) & 0xFF
    place_stub(va_dpad, s_dp, 0x100)

    # (b) hud_set_dynamic @ 0x607f1c00 (reads live ASCII name from SD QLU40.BIN chunk2+10400+slot*20 -> UTF-16LE @ a2+128)
    #     Preserves d3 (HUD width!), a2 (QSC4), a3 (widget); writes UTF-16LE ptr to (12, SP).
    #     When nova_ui=True and LUT key is HELD ((28, a2) & 0x60 != 0), expands width to 440px
    #     and displays FULL LUT name framed as '-1:CLASSIC-CHROME-' while switching!
    va_hset = 0x607f1c00
    s_hs = bytearray()
    s_hs += b"\x80\x11"                                     # MOV 17, d0
    s_hs += b"\xfa\x73\x80\x00"                             # MOVHU d0, (128, a3) (fid=17)
    s_hs += b"\xf8\x22\x08"                                 # MOV (8, a2), a0 (bank_ptr)
    s_hs += b"\xfa\x20\xfc\x3f"                             # MOV (16380, a0), a0 (chunk2)
    s_hs += b"\x88"                                         # MOV d2, d0 (slot 0..7)
    s_hs += b"\x85\x14"                                     # MOV 20, d1
    s_hs += b"\xf2\x44"                                     # MUL d1, d0 (slot * 20)
    s_hs += b"\xfa\xc0\xa0\x28"                             # ADD 10400, d0 (0x28a0 = NAMES offset in chunk2)
    s_hs += b"\xf1\x60"                                     # ADD d0, a0 (a0 = &NAMES[slot])
    s_hs += b"\xf0\x40"                                     # MOVBU (a0), d0
    s_hs += b"\xa0\x00"                                     # CMP 0, d0
    b_has_name = len(s_hs); s_hs += b"\xc9\x00"             # BNE has_name (skip inline fallback)
    # Inline fallback when SD NAMES[slot] is empty -> built-in label
    s_hs += b"\x88"                                         # MOV d2, d0
    s_hs += b"\xf8\xc0\x04"                                 # ASL 4, d0
    s_hs += b"\xfc\xdc" + struct.pack("<I", hud_str_base)   # MOV hud_str_base, a0
    s_hs += b"\xf1\x50"                                     # ADD a0, d0
    s_hs += b"\x42\x0c"                                     # MOV d0, (12, SP)
    s_hs += _jmp32(va_hset + len(s_hs), 0x61640776)
    has_name = len(s_hs)
    s_hs[b_has_name + 1] = (has_name - b_has_name) & 0xFF
    if nova_card and va_card_draw is not None:
        # In NOVA card Toggle mode, replace the old 4:RIC corner text completely:
        #   - lut_overlay_active (bit6) == 1 -> draw NOVA OSD1 Switcher Card & hide old a3 text widget
        #   - lut_overlay_active (bit6) == 0 -> clear NOVA card & hide old a3 text widget
        va_hrst = 0x607f1d40
        va_hrst_hide_only = 0x607f1d80
        s_hs += b"\xf8\x42\x1c"                             # MOVBU (28, a2), d0
        s_hs += b"\xf8\xe0\x40"                             # AND 0x40, d0 (lut_overlay_active?)
        s_hs += b"\xa0\x00"                                 # CMP 0, d0
        b_nc_clr = len(s_hs); s_hs += b"\xc8\x00"           # BEQ do_clear
        s_hs += b"\x88"                                     # MOV d2, d0 (slot 0..7; a0 = &NAMES[slot])
        s_hs += _call32(va_hset + len(s_hs), va_card_draw, 0x00, 0x00)
        s_hs += _jmp32(va_hset + len(s_hs), va_hrst_hide_only)
        do_clear = len(s_hs)
        s_hs[b_nc_clr + 1] = (do_clear - b_nc_clr) & 0xFF
        s_hs += _call32(va_hset + len(s_hs), va_card_clear, 0x00, 0x00)
        s_hs += _jmp32(va_hset + len(s_hs), va_hrst_hide_only)
    # Prepare destination buffer a1 = a2 + 128 (12B in uncached QSC4 RAM)
    s_hs += b"\x99"                                         # MOV a2, a1
    s_hs += b"\xfa\xd1" + struct.pack("<H", HUD_BUF_OFF)    # ADD 128, a1
    # Check if name starts with explicit '-' (e.g. "-6GD-") OR has ':' at [1] (e.g. "6:GLD") -> copy up to 5 verbatim!
    s_hs += b"\xf0\x40"                                     # MOVBU (a0), d0
    s_hs += b"\xa0\x2d"                                     # CMP '-', d0
    b_v1 = len(s_hs); s_hs += b"\xc8\x00"                   # BEQ verbatim_5
    s_hs += b"\xf8\x40\x01"                                 # MOVBU (1, a0), d0
    s_hs += b"\xa0\x3a"                                     # CMP ':', d0
    b_auto = len(s_hs); s_hs += b"\xc9\x00"                 # BNE auto_prefix
    verbatim_5 = len(s_hs)
    s_hs += b"\x85\x05"                                     # MOV 5, d1 (max 5 chars)
    b_lp0 = len(s_hs); s_hs += b"\xca\x00"                  # BRA copy_loop
    auto_prefix = len(s_hs)
    # Clean HUD format: ('1' + d2) + ':' + up to 3 valid fid=17 chars (e.g. 1:CLA, 6:GOL)
    s_hs += b"\x88"                                         # MOV d2, d0
    s_hs += b"\x28\x31"                                     # ADD '1', d0
    s_hs += b"\xf0\x71"                                     # MOVHU d0, (a1)
    s_hs += b"\x21\x02"                                     # ADD 2, a1
    s_hs += b"\x80\x3a"                                     # MOV ':', d0
    s_hs += b"\xf0\x71"                                     # MOVHU d0, (a1)
    s_hs += b"\x21\x02"                                     # ADD 2, a1
    s_hs += b"\x85\x03"                                     # MOV 3, d1 (max 3 more chars)
    copy_loop = len(s_hs)
    s_hs += b"\xa5\x00"                                     # CMP 0, d1
    b_dn1 = len(s_hs); s_hs += b"\xc8\x00"                  # BEQ finish_buf
    s_hs += b"\xf0\x40"                                     # MOVBU (a0), d0
    s_hs += b"\xa0\x00"                                     # CMP 0, d0
    b_dn2 = len(s_hs); s_hs += b"\xc8\x00"                  # BEQ finish_buf
    s_hs += b"\x20\x01"                                     # ADD 1, a0
    # Uppercase 'a'..'z' (0x61..0x7a) -> 'A'..'Z'
    s_hs += b"\xa0\x61"                                     # CMP 'a', d0
    b_chk = len(s_hs); s_hs += b"\xc0\x00"                  # BLT check_valid
    s_hs += b"\xa0\x7a"                                     # CMP 'z', d0
    b_sk1 = len(s_hs); s_hs += b"\xc1\x00"                  # BGT copy_loop (skip > 'z')
    s_hs += b"\x28\xe0"                                     # ADD -32, d0 (to upper)
    check_valid = len(s_hs)
    s_hs += b"\xa0\x2d"                                     # CMP '-', d0
    b_ok1 = len(s_hs); s_hs += b"\xc8\x00"                  # BEQ emit_ch
    s_hs += b"\xa0\x30"                                     # CMP '0', d0
    b_sk2 = len(s_hs); s_hs += b"\xc0\x00"                  # BLT copy_loop
    s_hs += b"\xa0\x3a"                                     # CMP ':', d0 ('0'..'9' and ':')
    b_ok2 = len(s_hs); s_hs += b"\xc3\x00"                  # BLE emit_ch
    s_hs += b"\xa0\x41"                                     # CMP 'A', d0
    b_sk3 = len(s_hs); s_hs += b"\xc0\x00"                  # BLT copy_loop
    s_hs += b"\xa0\x5a"                                     # CMP 'Z', d0
    b_sk4 = len(s_hs); s_hs += b"\xc1\x00"                  # BGT copy_loop
    emit_ch = len(s_hs)
    s_hs += b"\xf0\x71"                                     # MOVHU d0, (a1)
    s_hs += b"\x21\x02"                                     # ADD 2, a1
    s_hs += b"\x29\xff"                                     # ADD -1, d1
    s_hs += bytes([0xca, (copy_loop - len(s_hs)) & 0xFF])   # BRA copy_loop
    finish_buf = len(s_hs)
    s_hs += b"\x00"                                         # CLR d0
    s_hs += b"\xf0\x71"                                     # MOVHU d0, (a1) (NUL terminate)
    s_hs += b"\xf1\xd8"                                     # MOV a2, d0
    s_hs += b"\xfa\xc0" + struct.pack("<H", HUD_BUF_OFF)    # ADD 128, d0
    s_hs += b"\x42\x0c"                                     # MOV d0, (12, SP)
    s_hs += _jmp32(va_hset + len(s_hs), 0x61640776)
    s_hs[b_v1 + 1] = (verbatim_5 - b_v1) & 0xFF
    s_hs[b_auto + 1] = (auto_prefix - b_auto) & 0xFF
    s_hs[b_lp0 + 1] = (copy_loop - b_lp0) & 0xFF
    s_hs[b_dn1 + 1] = (finish_buf - b_dn1) & 0xFF
    s_hs[b_dn2 + 1] = (finish_buf - b_dn2) & 0xFF
    s_hs[b_chk + 1] = (check_valid - b_chk) & 0xFF
    s_hs[b_sk1 + 1] = (copy_loop - b_sk1) & 0xFF
    s_hs[b_ok1 + 1] = (emit_ch - b_ok1) & 0xFF
    s_hs[b_sk2 + 1] = (copy_loop - b_sk2) & 0xFF
    s_hs[b_ok2 + 1] = (emit_ch - b_ok2) & 0xFF
    s_hs[b_sk3 + 1] = (copy_loop - b_sk3) & 0xFF
    s_hs[b_sk4 + 1] = (copy_loop - b_sk4) & 0xFF
    place_stub(va_hset, s_hs, 0x140 if nova_card else 0xe0)

    # (c) hud_rst @ 0x607f1ce0 (or 0x607f1d40 in nova_card)
    #     In nova_card Toggle mode:
    #       - if lut_overlay_active (bit6 of (28, a2)) == 1 -> draw OFF (Stock) gray-badge card!
    #       - else -> clear card!
    #     va_hrst_hide_only @ 0x607f1d80 hides old a3 widget without touching OSD1 card.
    va_hrst = 0x607f1d40 if nova_card else 0x607f1ce0
    s_hr = bytearray()
    if nova_card and va_card_draw is not None:
        s_hr += b"\xf8\x42\x1c\xf8\xe0\x40\xa0\x00"         # MOVBU (28, a2), d0; AND 0x40, d0; CMP 0, d0
        b_hr_clr = len(s_hr); s_hr += b"\xc8\x00"           # BEQ do_hr_clr
        # Overlay active while LUT is OFF -> draw gray-badge OFF card (d0 = 0xFF)!
        s_hr += b"\x80\xff"                                 # MOV -1, d0 (slot >= 8 -> OFF!)
        s_hr += b"\xfa\xe0\xff\x00"                         # AND 0xFF, d0 (0x000000FF)
        s_hr += _call32(va_hrst + len(s_hr), va_card_draw, 0x00, 0x00)
        s_hr += _jmp32(va_hrst + len(s_hr), 0x607f1d80)
        do_hr_clr = len(s_hr)
        s_hr[b_hr_clr + 1] = (do_hr_clr - b_hr_clr) & 0xFF
        s_hr += _call32(va_hrst + len(s_hr), va_card_clear, 0x00, 0x00)
        s_hr += _jmp32(va_hrst + len(s_hr), 0x607f1d80)
        place_stub(va_hrst, s_hr, 0x40)
        # Hide-only entry @ 0x607f1d80
        va_hrst_hide = 0x607f1d80
        s_ho = bytearray()
        s_ho += b"\x80\x19\xfa\x73\x80\x00\x00\x9c"
        s_ho += _call32(va_hrst_hide + len(s_ho), 0x60ead618, 0xE0, 0x10)
        s_ho += _jmp32(va_hrst_hide + len(s_ho), 0x616407ee)
        place_stub(va_hrst_hide, s_ho, 0x30)
    else:
        s_hr += b"\x80\x19"                                 # MOV 25, d0
        s_hr += b"\xfa\x73\x80\x00"                         # MOVHU d0, (128, a3)
        s_hr += b"\x00"                                     # CLR d0
        s_hr += b"\x9c"                                     # MOV a3, a0
        s_hr += _call32(va_hrst + len(s_hr), 0x60ead618, 0xE0, 0x10)
        s_hr += _jmp32(va_hrst + len(s_hr), 0x616407ee)
        place_stub(va_hrst, s_hr, 0x20)

    # (d) LUMIX S9-style Toggle Mode stubs (only when nova_card=True):
    #     - va_toggle_key    @ 0x607f1db0 (Bank 3 < 0x607f2000; hooked at 0x613a03f5 LUT Key Down)
    #     - va_toggle_key_up @ 0x607f1e60 (Bank 3 < 0x607f2000; hooked at 0x613a042d LUT Key Up)
    #     - va_step9         @ 0x607f1e80 (Bank 3 < 0x607f2000; hooked at 0x613a0470 dial_step 9-state)
    #     - va_s1_pass       @ 0x60247380 (Bank 1 < 0x602474c0! ALWAYS loaded at early boot; hooked at 0x600467f3!)
    va_toggle_key = 0x607f1db0
    va_toggle_key_up = 0x607f1e80
    va_step9 = 0x607f1eb0
    va_s1_pass = 0x60247380
    if nova_card and va_card_draw is not None:
        # (d1) va_toggle_key @ 0x607f1db0
        s_tk = bytearray()
        s_tk += _call32(va_toggle_key + len(s_tk), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_tk += b"\xb0\x00"                                 # CMP 0, a0
        b_have_q = len(s_tk); s_tk += b"\xc9\x00"           # BNE have_qsc4
        # Lazy-load QSC4 + SD QLU40.BIN on first press after boot (matches stock 0x613a0408!)
        s_tk += _call32(va_toggle_key + len(s_tk), 0x61640599, 0xF0, 0x20)
        s_tk += _call32(va_toggle_key + len(s_tk), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_tk += b"\xb0\x00"                                 # CMP 0, a0
        s_tk += b"\xc9\x07"                                 # BNE +7 (skip 5B JMP)
        s_tk += _jmp32(va_toggle_key + len(s_tk), 0x613a0467)
        have_qsc4 = len(s_tk)
        s_tk[b_have_q + 1] = (have_qsc4 - b_have_q) & 0xFF
        # Edge-latch: Olympus dispatches a single key press to ~6 subscribers!
        # Only act on Hit 1 (LUT_KEY_HELD_OFF == 0); swallow hits 2..6 immediately.
        s_tk += bytes([0xf8, 0x40, LUT_KEY_HELD_OFF])       # MOVBU (126, a0), d0
        s_tk += b"\xa0\x00"                                 # CMP 0, d0
        s_tk += b"\xc8\x07"                                 # BEQ +7 (skip 5B JMP)
        s_tk += _jmp32(va_toggle_key + len(s_tk), 0x613a0467)
        s_tk += b"\x80\x01" + bytes([0xf8, 0x50, LUT_KEY_HELD_OFF])  # latch = 1
        s_tk += b"\xf8\x40\x1c"                             # MOVBU (28, a0), d0
        s_tk += b"\xf8\xec\x40"                             # BTST 0x40, d0 (already active?)
        b_tk_close = len(s_tk); s_tk += b"\xc9\x00"         # BNE tk_close
        # --- Idle -> Active: save prev_lut_idx, set bit6, clear bit5, trigger HUD & draw card! ---
        s_tk += b"\x81\xf8\xe1\x1f"                         # MOV d0, d1; AND 0x1F, d1
        s_tk += bytes([0xf8, 0x54, PREV_LUT_OFF])           # MOVBU d1, (125, a0) (prev_lut_idx)
        s_tk += b"\xf8\xe0\xdf\xf8\xe4\x40"                 # AND ~0x20, d0; OR 0x40, d0
        s_tk += b"\xf8\x50\x1c"                             # MOVBU d0, (28, a0)
        # Lock cooldown at 0xFF while opening key is held; va_toggle_key_up starts 30-flip (~0.5s)
        # post-release countdown so holding the key can NEVER drain the cooldown before release!
        s_tk += b"\x85\xff" + bytes([0xfa, 0x54, TOGGLE_COOLDOWN_OFF, 0x00])  # MOV -1 (0xFF), d1; MOVBU d1, (144, a0)
        s_tk += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1 (HUD redraw)
        # Immediate OSD1 card draw so card appears with 0ms latency!
        s_tk += b"\xf8\xec\x10"                             # BTST 0x10, d0 (LUT ON?)
        b_tk_off = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_draw_off
        # LUT ON -> d0 = slot (0..7), a0 = &NAMES[slot] (preserve callee-saved d2 using a1!)
        s_tk += b"\xf8\xe0\x0f"                             # d0 = slot 0..7
        s_tk += b"\xf1\xe1"                                 # MOV d0, a1 (save slot without clobbering d2!)
        s_tk += b"\xf8\x20\x08\xb0\x00"                     # a0 = bank_ptr; CMP 0, a0
        b_tk_np1 = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_draw_off
        s_tk += b"\xfa\x20\xfc\x3f\xb0\x00"                 # a0 = chunk2; CMP 0, a0
        b_tk_np2 = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_draw_off
        s_tk += b"\x85\x14\xf2\x44\xfa\xc0\xa0\x28\xf1\x60" # a0 = &NAMES[slot]
        s_tk += b"\xf1\xd4"                                 # MOV a1, d0 (restore slot)
        s_tk += _call32(va_toggle_key + len(s_tk), va_card_draw, 0x00, 0x00)
        s_tk += _jmp32(va_toggle_key + len(s_tk), 0x613a0467)
        tk_draw_off = len(s_tk)
        for b_o in (b_tk_off, b_tk_np1, b_tk_np2):
            check(0 < tk_draw_off - b_o < 127, f"tk_off branch overflow: {tk_draw_off - b_o}")
            s_tk[b_o + 1] = (tk_draw_off - b_o) & 0xFF
        s_tk += b"\x80\xff\xfa\xe0\xff\x00"                 # d0 = 0xFF (OFF)
        s_tk += _call32(va_toggle_key + len(s_tk), va_card_draw, 0x00, 0x00)
        s_tk += _jmp32(va_toggle_key + len(s_tk), 0x613a0467)
        # --- Active -> Idle (2nd press of LUT key): confirm & clear card (guarded by cooldown!) ---
        tk_close = len(s_tk)
        check(0 < tk_close - b_tk_close < 127, f"tk_close branch overflow: {tk_close - b_tk_close}")
        s_tk[b_tk_close + 1] = (tk_close - b_tk_close) & 0xFF
        # If cooldown != 0 (0xFF held or 1..30 post-release), swallow duplicate/bounced Down!
        s_tk += bytes([0xfa, 0x44, TOGGLE_COOLDOWN_OFF, 0x00])  # MOVBU (144, a0), d1
        s_tk += b"\xa5\x00"                                 # CMP 0, d1
        s_tk += b"\xc8\x07"                                 # BEQ +7 (cooldown expired -> close!)
        s_tk += _jmp32(va_toggle_key + len(s_tk), 0x613a0467)
        s_tk += b"\xf8\xe0\x9f\xf8\x50\x1c"                 # clear bit6 & bit5
        s_tk += b"\x00" + bytes([0xf8, 0x50, DPAD_HELD_OFF])
        s_tk += bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        s_tk += _call32(va_toggle_key + len(s_tk), va_card_clear, 0x00, 0x00)
        s_tk += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        s_tk += _jmp32(va_toggle_key + len(s_tk), 0x613a0467)
        place_stub(va_toggle_key, s_tk, 0xd0)

        # (d1b) va_toggle_key_up @ 0x607f1e70 (clear LUT_KEY_HELD_OFF, arm 30-flip post-release cooldown, swallow!)
        s_tku = bytearray()
        s_tku += _call32(va_toggle_key_up + len(s_tku), 0x60801c78, 0x00, 0x00)
        s_tku += b"\xb0\x00"
        b_tku_sw = len(s_tku); s_tku += b"\xc8\x00"
        s_tku += b"\x00" + bytes([0xf8, 0x50, LUT_KEY_HELD_OFF])
        # If cooldown == 0xFF (end of opening press), arm 30-flip (~0.5s) post-release cooldown!
        s_tku += bytes([0xfa, 0x44, TOGGLE_COOLDOWN_OFF, 0x00])  # MOVBU (144, a0), d1
        s_tku += b"\xfa\xc9\xff\x00"                        # CMP 255, d1
        b_tku_ncd = len(s_tku); s_tku += b"\xc9\x00"        # BNE tku_sw
        s_tku += b"\x85\x1e" + bytes([0xfa, 0x54, TOGGLE_COOLDOWN_OFF, 0x00])  # MOV 30, d1; MOVBU d1, (144, a0)
        tku_sw = len(s_tku)
        s_tku[b_tku_sw + 1] = (tku_sw - b_tku_sw) & 0xFF
        s_tku[b_tku_ncd + 1] = (tku_sw - b_tku_ncd) & 0xFF
        s_tku += _jmp32(va_toggle_key_up + len(s_tku), 0x613a0467)
        place_stub(va_toggle_key_up, s_tku, 0x30)

        # (d2) va_step9 @ 0x607f1e60 (9-state OFF <-> 1..8 cycle; ABI: d0=delta, RET [d2,d3], 12)
        s_s9 = bytearray()
        s_s9 += b"\x82"                                     # MOV d0, d2 (save delta +1 / -1)
        s_s9 += _call32(va_step9 + len(s_s9), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_s9 += b"\xb0\x00"                                 # CMP 0, a0
        b_s9_ret1 = len(s_s9); s_s9 += b"\xc8\x00"          # BEQ s9_ret
        s_s9 += b"\xf8\x24\x08"                             # MOV (8, a0), a1 (bank_ptr)
        s_s9 += b"\xf8\x4d\x24"                             # MOVBU (36, a1), d3 (count 1..8)
        s_s9 += b"\xaf\x00"                                 # CMP 0, d3
        b_s9_ret2 = len(s_s9); s_s9 += b"\xc8\x00"          # BEQ s9_ret
        s_s9 += b"\xf8\x44\x1c"                             # MOVBU (28, a0), d1 (state byte)
        # Clear toggle cooldown as soon as user turns dial / D-pad so 2nd LUT press closes immediately!
        s_s9 += b"\x00" + bytes([0xfa, 0x50, TOGGLE_COOLDOWN_OFF, 0x00])
        # cur_idx in d0: 0 if OFF (bit4==0), else (d1 & 0x0F) + 1 (1..count)
        s_s9 += b"\xf8\xed\x10"                             # BTST 0x10, d1
        b_s9_cur_on = len(s_s9); s_s9 += b"\xc9\x00"        # BNE cur_on
        s_s9 += b"\x00"                                     # CLR d0 (cur_idx = 0 = OFF)
        b_s9_add = len(s_s9); s_s9 += b"\xca\x00"           # BRA do_add
        cur_on = len(s_s9)
        s_s9[b_s9_cur_on + 1] = (cur_on - b_s9_cur_on) & 0xFF
        s_s9 += b"\x84\xf8\xe0\x0f\x28\x01"                 # MOV d1, d0; AND 0x0F, d0; ADD 1, d0
        do_add = len(s_s9)
        s_s9[b_s9_add + 1] = (do_add - b_s9_add) & 0xFF
        s_s9 += b"\xe8"                                     # ADD d2, d0 (new_idx = cur_idx + delta)
        s_s9 += b"\xa0\x00"                                 # CMP 0, d0
        b_s9_ge0 = len(s_s9); s_s9 += b"\xc2\x00"           # BGE chk_hi
        s_s9 += b"\x8c"                                     # MOV d3, d0 (wrap -1 -> count)
        b_s9_wr = len(s_s9); s_s9 += b"\xca\x00"            # BRA write_state
        chk_hi = len(s_s9)
        s_s9[b_s9_ge0 + 1] = (chk_hi - b_s9_ge0) & 0xFF
        s_s9 += b"\xac"                                     # CMP d3, d0 (d0 - count)
        b_s9_wr2 = len(s_s9); s_s9 += b"\xc3\x00"           # BLE write_state (<= count)
        s_s9 += b"\x00"                                     # CLR d0 (wrap count+1 -> 0 = OFF)
        write_state = len(s_s9)
        s_s9[b_s9_wr + 1] = (write_state - b_s9_wr) & 0xFF
        s_s9[b_s9_wr2 + 1] = (write_state - b_s9_wr2) & 0xFF
        # Store new state into (28, a0) preserving bit7..6 and setting bit5
        s_s9 += b"\xf8\xe1\xc0\xf8\xe5\x20"                 # d1 = (d1 & 0xC0) | 0x20
        s_s9 += b"\xa0\x00"                                 # CMP 0, d0 (new_idx == 0 -> OFF?)
        b_s9_off = len(s_s9); s_s9 += b"\xc8\x00"           # BEQ store_off
        # ON: d0 = slot = new_idx - 1; d1 |= 0x10 | slot
        s_s9 += b"\x28\xff\xf8\xe5\x10\xf2\x11"             # ADD -1, d0; OR 0x10, d1; OR d0, d1
        s_s9 += b"\xf8\x54\x1c"                             # MOVBU d1, (28, a0)
        s_s9 += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        # Immediately redraw card for slot d0!
        s_s9 += b"\x82"                                     # MOV d0, d2 (save slot)
        s_s9 += b"\xfa\x21\xfc\x3f"                         # MOV (16380, a1), a0 (chunk2; a1=bank_ptr!)
        s_s9 += b"\x85\x14\xf2\x44\xfa\xc0\xa0\x28\xf1\x60" # a0 = &NAMES[slot]
        s_s9 += b"\x88"                                     # MOV d2, d0 (slot)
        s_s9 += _call32(va_step9 + len(s_s9), va_card_draw, 0x00, 0x00)
        b_s9_ret3 = len(s_s9); s_s9 += b"\xca\x00"          # BRA s9_ret
        store_off = len(s_s9)
        s_s9[b_s9_off + 1] = (store_off - b_s9_off) & 0xFF
        s_s9 += b"\xf8\x54\x1c"                             # MOVBU d1, (28, a0) (OFF!)
        s_s9 += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        s_s9 += b"\x80\xff\xfa\xe0\xff\x00"                 # d0 = 0xFF (OFF)
        s_s9 += _call32(va_step9 + len(s_s9), va_card_draw, 0x00, 0x00)
        s9_ret = len(s_s9)
        s_s9[b_s9_ret1 + 1] = (s9_ret - b_s9_ret1) & 0xFF
        s_s9[b_s9_ret2 + 1] = (s9_ret - b_s9_ret2) & 0xFF
        s_s9[b_s9_ret3 + 1] = (s9_ret - b_s9_ret3) & 0xFF
        s_s9 += b"\xdf\xc0\x0c"                             # RET [d2, d3], 12
        place_stub(va_step9, s_s9, 0xb0)

        # (d3) va_s1_pass @ 0x60247380 (INSIDE Bank 1 < 0x602474c0! Loaded at early boot!)
        #      Hooked at 0x600467f3 in central UI_IN publisher (1 hit per event).
        #      Handles atomically:
        #        - S1 (0x02000100) / S2 (0x02000101): confirm + clear card + 100% PASS-THROUGH to AF!
        #        - MENU (0x02000089) / PLAY (0x02000087) / Mode Dial (0x020219xx): clear bit6 + clear card + PASS-THROUGH!
        #        - OK Down (0x02000004) / OK Up (0x02010004): confirm + clear card + 100% SWALLOW (no SCP!).
        #      CRITICAL REAL-HARDWARE BOOT GUARD:
        #        First execute original `MOVBU (0xa262a8ca), d1; CMP 0x77, d1; BNE 0x60046854`
        #        entirely inside Bank 1! During early boot (0xa262a8ca != 0x77), returns immediately!
        check(all(b == 0xFF for b in img[va_s1_pass - BASE:va_s1_pass - BASE + 0x140]),
              f"Bank 1 cave 0x{va_s1_pass:08x}..0x{va_s1_pass+0x140:08x} not free 0xFF")
        s_s1 = bytearray()
        s_s1 += bytes.fromhex("fca9caa862a2")               # Original MOVBU (0xa262a8ca), d1
        s_s1 += b"\xa5\x77"                                 # CMP 0x77, d1 (full UI booted?)
        s_s1 += b"\xc8\x07"                                 # BEQ +7 (skip 5B JMP when booted!)
        s_s1 += _jmp32(va_s1_pass + len(s_s1), 0x60046854)  # Early boot -> stock return!
        s_s1 += b"\xfc\xcb\x00\x01\x00\x02"                 # CMP 0x02000100, d3 (S1 Down?)
        b_s1_h1 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        s_s1 += b"\xfc\xcb\x01\x01\x00\x02"                 # CMP 0x02000101, d3 (S2 Down?)
        b_s1_h2 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        s_s1 += b"\xfc\xcb\x89\x00\x00\x02"                 # CMP 0x02000089, d3 (MENU Down?)
        b_s1_h3 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        s_s1 += b"\xfc\xcb\x87\x00\x00\x02"                 # CMP 0x02000087, d3 (PLAY Down?)
        b_s1_h4 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        s_s1 += b"\xfc\xcb\x04\x00\x00\x02"                 # CMP 0x02000004, d3 (OK Down?)
        b_s1_h5 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        s_s1 += b"\xfc\xcb\x04\x00\x01\x02"                 # CMP 0x02010004, d3 (OK Up?)
        b_s1_h6 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        # Mode Dial (exact 0x02021901 only! Never wildcard 0x020219xx — other 0x19xx switches exist on E139!)
        s_s1 += b"\xfc\xcb\x01\x19\x02\x02"                 # CMP 0x02021901, d3 (Mode Dial?)
        b_s1_h7 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_enter
        s_s1 += _jmp32(va_s1_pass + len(s_s1), 0x600467f9)  # Fast PASS-THROUGH (ZERO registers modified!)
        s1_enter = len(s_s1)
        for b_h in (b_s1_h1, b_s1_h2, b_s1_h3, b_s1_h4, b_s1_h5, b_s1_h6, b_s1_h7):
            check(0 < s1_enter - b_h < 127, f"s1_enter branch overflow: {s1_enter - b_h}")
            s_s1[b_h + 1] = (s1_enter - b_h) & 0xFF
        # Save d0..d3, a0..a3 (36B frame; (0, SP) reserved for CALL ret!)
        s_s1 += b"\xf8\xfe\xdc"
        s_s1 += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
        s_s1 += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
        s_s1 += _call32(va_s1_pass + len(s_s1), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_s1 += b"\xb0\x00"
        b_s1_p1 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_restore_pass
        # Check OK Up (0x02010004) first
        s_s1 += b"\x5b\x10"                                 # MOV (16, SP), d3 (reload event code)
        s_s1 += b"\xfc\xcb\x04\x00\x01\x02"                 # CMP 0x02010004, d3 (OK Up?)
        b_not_okup = len(s_s1); s_s1 += b"\xc9\x00"         # BNE chk_active
        s_s1 += bytes([0xf8, 0x40, OK_SWALLOW_OFF])
        s_s1 += b"\xa0\x00"
        b_s1_p2 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_restore_pass (normal OK Up)
        s_s1 += b"\x00" + bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        b_s1_sw1 = len(s_s1); s_s1 += b"\xca\x00"           # BRA s1_restore_swallow
        chk_active = len(s_s1)
        s_s1[b_not_okup + 1] = (chk_active - b_not_okup) & 0xFF
        s_s1 += b"\xf8\x40\x1c\xf8\xec\x40"                 # MOVBU (28, a0), d0; BTST 0x40, d0
        b_s1_p3 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_restore_pass (overlay not active)
        # Overlay active! Confirm LUT, clear bit6/5, clear card!
        s_s1 += b"\xf8\xe0\x9f\xf8\x50\x1c"                 # clear bit6 & bit5
        s_s1 += b"\x00" + bytes([0xf8, 0x50, DPAD_HELD_OFF])
        s_s1 += bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        s_s1 += _call32(va_s1_pass + len(s_s1), va_card_clear, 0x00, 0x00)
        s_s1 += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        # If OK Down (0x02000004): set OK_SWALLOW_OFF=1 and SWALLOW (no SCP!); else PASS-THROUGH (S1/S2/MENU/PLAY/Mode!)
        s_s1 += b"\x5b\x10"                                 # MOV (16, SP), d3
        s_s1 += b"\xfc\xcb\x04\x00\x00\x02"                 # CMP 0x02000004, d3
        b_s1_p4 = len(s_s1); s_s1 += b"\xc9\x00"            # BNE s1_restore_pass
        s_s1 += b"\x80\x01" + bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        s1_restore_swallow = len(s_s1)
        s_s1[b_s1_sw1 + 1] = (s1_restore_swallow - b_s1_sw1) & 0xFF
        s_s1 += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_s1 += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_s1 += b"\xf8\xfe\x24"
        s_s1 += _jmp32(va_s1_pass + len(s_s1), 0x60046854)  # 100% SWALLOW (return from uiin_post!)
        s1_restore_pass = len(s_s1)
        for b_p in (b_s1_p1, b_s1_p2, b_s1_p3, b_s1_p4):
            check(0 < s1_restore_pass - b_p < 127, f"s1_pass branch overflow: {s1_restore_pass - b_p}")
            s_s1[b_p + 1] = (s1_restore_pass - b_p) & 0xFF
        s_s1 += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_s1 += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_s1 += b"\xf8\xfe\x24"
        s_s1 += _jmp32(va_s1_pass + len(s_s1), 0x600467f9)  # 100% PASS-THROUGH (d1 already 0x77!)
        place_stub(va_s1_pass, s_s1, 0x140)

        # (d4) va_osd1_flip @ 0x60248f00 (INSIDE Bank 1 < 0x60249100! Hooked at 0x601a9a24 OSD1 DMA12 commit!)
        #      Every time stock Live View redraws & flips OSD1 (60fps metering/histogram/AF updates!),
        #      if lut_overlay_active (bit6) == 1, re-composite our LUT Switcher Card DIRECTLY INTO `d0`
        #      (the exact OSD1 buffer about to be flipped to 0x9c000044 — zero hardcoded buffer addresses!)
        va_osd1_flip = 0x60248f00
        check(all(b == 0xFF for b in img[va_osd1_flip - BASE:va_osd1_flip - BASE + 0x100]),
              f"Bank 1 cave 0x{va_osd1_flip:08x}..0x{va_osd1_flip+0x100:08x} not free 0xFF")
        s_of = bytearray()
        # Save d0..d3, a0..a3 (36B frame; (0, SP) reserved for CALL ret; (4, SP) holds d0 = target OSD1 buf!)
        s_of += b"\xf8\xfe\xdc"
        s_of += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
        s_of += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
        # Early-boot safety guard: only run after full UI boot (0xa262a8ca == 0x77)!
        s_of += bytes.fromhex("fca9caa862a2")               # MOVBU (0xa262a8ca), d1
        s_of += b"\xa5\x77"                                 # CMP 0x77, d1
        b_of_d1 = len(s_of); s_of += b"\xc9\x00"            # BNE of_done
        s_of += _call32(va_osd1_flip + len(s_of), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_of += b"\xb0\x00"                                 # CMP 0, a0
        b_of_d2 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_done
        s_of += b"\xf8\x40\x1c"                             # MOVBU (28, a0), d0
        s_of += b"\xf8\xec\x40"                             # BTST 0x40, d0 (lut_overlay_active?)
        b_of_d3 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_done
        # Decrement anti-reentry cooldown (144, a0) once per OSD1 flip ONLY when 0 < cd < 0xFF
        # (0xFF means opening LUT key is still physically held; va_toggle_key_up arms 30 on Key Up!)
        s_of += bytes([0xfa, 0x44, TOGGLE_COOLDOWN_OFF, 0x00])  # MOVBU (144, a0), d1
        s_of += b"\xa5\x00"                                 # CMP 0, d1
        b_cd_s1 = len(s_of); s_of += b"\xc8\x00"            # BEQ cd_done
        s_of += b"\xfa\xc9\xff\x00"                         # CMP 255, d1 (0xFF = held!)
        b_cd_s2 = len(s_of); s_of += b"\xc8\x00"            # BEQ cd_done
        s_of += b"\x29\xff" + bytes([0xfa, 0x54, TOGGLE_COOLDOWN_OFF, 0x00])  # ADD -1, d1; store
        cd_done = len(s_of)
        s_of[b_cd_s1 + 1] = (cd_done - b_cd_s1) & 0xFF
        s_of[b_cd_s2 + 1] = (cd_done - b_cd_s2) & 0xFF
        # Load target OSD1 buffer ptr from (4, SP) into a2 (exact d0 being flipped to DMA12!)
        s_of += b"\x5e\x04"                                 # MOV (4, SP), a2
        # Overlay active! Draw current LUT state (ON slot 0..7 or OFF 0xFF) directly into a2!
        s_of += b"\xf8\xec\x10"                             # BTST 0x10, d0 (LUT ON?)
        b_of_off = len(s_of); s_of += b"\xc8\x00"           # BEQ of_draw_off
        s_of += b"\xf8\xe0\x0f\xf1\xe1"                     # d0 = slot 0..7; a1 = slot
        s_of += b"\xf8\x20\x08"                             # a0 = bank_ptr
        s_of += b"\xb0\x00"                                 # CMP 0, a0 (safety guard)
        b_of_d4 = len(s_of); s_of += b"\xc8\x00"
        s_of += b"\xfa\x20\xfc\x3f"                         # a0 = chunk2
        s_of += b"\xb0\x00"                                 # CMP 0, a0 (safety guard)
        b_of_d5 = len(s_of); s_of += b"\xc8\x00"
        s_of += b"\x85\x14\xf2\x44\xfc\xc0\xa0\x28\x00\x00\xf1\x60" #? keep exact fa c0 a0 28!
        s_of = s_of[:-12]
        s_of += b"\x85\x14\xf2\x44\xfa\xc0\xa0\x28\xf1\x60" # a0 = &NAMES[slot]
        s_of += b"\xf1\xd4"                                 # d0 = slot
        s_of += _call32(va_osd1_flip + len(s_of), va_card_draw_buf, 0x00, 0x00)
        b_of_d6 = len(s_of); s_of += b"\xca\x00"            # BRA of_done
        of_draw_off = len(s_of)
        s_of[b_of_off + 1] = (of_draw_off - b_of_off) & 0xFF
        s_of += b"\x80\xff\xfa\xe0\xff\x00"                 # d0 = 0xFF (OFF)
        s_of += _call32(va_osd1_flip + len(s_of), va_card_draw_buf, 0x00, 0x00)
        of_done = len(s_of)
        for b_d in (b_of_d1, b_of_d2, b_of_d3, b_of_d4, b_of_d5, b_of_d6):
            check(0 < of_done - b_d < 127, f"osd1_flip branch overflow: {of_done - b_d}")
            s_of[b_d + 1] = (of_done - b_d) & 0xFF
        s_of += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_of += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_of += b"\xf8\xfe\x24"
        s_of += bytes.fromhex("fcdc4400009c")               # Original MOV 0x9c000044, a0
        s_of += _jmp32(va_osd1_flip + len(s_of), 0x601a9a2a)
        place_stub(va_osd1_flip, s_of, 0x100)

    # --- 5. Patch ONLY 1 ui_cave site (hold+D-pad L/R) + 4 sd_ind HUD sites ---
    def patch_site(va, old_hex, new_bytes, name):
        old_b = bytes.fromhex(old_hex)
        check(len(new_bytes) == len(old_b), f"Site {name} len mismatch")
        off = va - BASE
        check(bytes(img[off:off + len(old_b)]) == old_b, f"Site {name} before-bytes mismatch @ 0x{va:08x}")
        img[off:off + len(new_bytes)] = new_bytes

    # ui_cave: active-overlay key dispatcher (D-pad L/R, OK confirm, MENU/PLAY/mode pass-through)
    patch_site(0x613a03d6, "f8e19ff8541c", _jmp32(0x613a03d6, va_dpad) + b"\xcb", "ui_hold_dpad_lr")
    if nova_card and va_card_draw is not None:
        patch_site(0x613a03f5, "dd831846ff0000", _jmp32(0x613a03f5, va_toggle_key) + b"\xcb\xcb", "ui_toggle_key_dn")
        patch_site(0x613a042d, "dd4b1846ff0000", _jmp32(0x613a042d, va_toggle_key_up) + b"\xcb\xcb", "ui_toggle_key_up_swallow")
        patch_site(0x613a0470, "82dd071846ff0000", _jmp32(0x613a0470, va_step9) + b"\xcb\xcb\xcb", "ui_dial_step_9state")
        patch_site(0x600467f3, "fca9caa862a2", _jmp32(0x600467f3, va_s1_pass) + b"\xcb", "uiin_s1_passthrough")
        patch_site(0x601a9a24, "fcdc4400009c", _jmp32(0x601a9a24, va_osd1_flip) + b"\xcb", "osd1_flip_compositor")
        # Extend real-hardware-proven loader_bank1 (0x60046584) from 0x602474c0 -> 0x60249100
        # so nova_lut_card (0x60247500..0x60248e50) + va_osd1_flip (0x60248f00) are loaded at boot!
        patch_site(0x60046584, "fcccc0742460", bytes.fromhex("fccc00912460"), "loader_bank1_nova_card")
        log("  [TOGGLE] LUMIX S9 Toggle Mode active (100% Bank1-loaded: s1_pass @ 0x60247380, card @ 0x60247500, osd1_flip @ 0x60248f00, loader_bank1 -> 0x60249100)")

    # sd_ind HUD: fid=17 + width=112px + live dynamic name from SD QLU40.BIN
    patch_site(0x61640752, "8f30", b"\x8f\x70", "sd_ind_width_tft")
    patch_site(0x6164075d, "8f30", b"\x8f\x70", "sd_ind_width_evf")
    patch_site(0x61640767, "8051f8930c882831f8930e00f89310", _jmp32(0x61640767, va_hset) + b"\xcb" * 10, "sd_ind_set_dynamic")
    patch_site(0x61640796, "3d210c", b"\x5d\x0c\xcb", "sd_ind_str_load")
    patch_site(0x616407e5, "009cdd31ce86ffe010", _jmp32(0x616407e5, va_hrst) + b"\xcb" * 4, "sd_ind_rst")

    log("  [UX] EVF/LCD HUD dynamic SD names active (reads QLU40.BIN NAMES @ chunk2+10400, fid=17, 112px)")
    log("  [UX] Controls: Short-press=ON/OFF, Hold + Dial OR Hold + D-pad Left/Right = Prev/Next LUT")


def apply_nova_amber_palette(img, log=print):
    """Lumix NOVA-inspired Obsidian + Warm Amber-Gold theme via VSC palette writer @ 0x6004492f.

    Transforms Olympus neon lime-green YCbCr highlight entries (0x76<=Cr<=0x8b, Cb<=0x5c, Y>=0x45)
    into silky warm amber-gold (#FFB700..#845B00) in real time, preserving exact alpha, brightness
    gradient, and every other UI color (white, gray, red, blue, orange) untouched.
    """
    va_pal = 0x607f1dc0
    off_pal = va_pal - BASE
    check(all(b == 0xFF for b in img[off_pal:off_pal + 0x100]),
          "PRE_BLOB_A cave 0x607f1dc0..0x607f1ec0 is not free 0xFF")

    s = bytearray()
    # Save d0, d1, d3 on stack (12B)
    s += b"\xf8\xfe\xf4"                                    # ADD -12, SP
    s += b"\x42\x00"                                        # MOV d0, (0, SP)
    s += b"\x46\x04"                                        # MOV d1, (4, SP)
    s += b"\x4e\x08"                                        # MOV d3, (8, SP)
    # Extract Cr = (a0 >> 16) & 0xFF into d0; check 0x76 <= Cr <= 0x8B
    s += b"\xf1\xd0"                                        # MOV a0, d0
    s += b"\xf8\xc4\x10"                                    # LSR 16, d0
    s += b"\xf8\xe0\xff"                                    # AND 0xFF, d0
    s += b"\xfa\xc8\x76\x00"                                # CMP 0x76, d0
    b_sk1 = len(s); s += b"\xc0\x00"                        # BLT skip
    s += b"\xfa\xc8\x8b\x00"                                # CMP 0x8B, d0
    b_sk2 = len(s); s += b"\xc1\x00"                        # BGT skip
    # Extract Cb = (a0 >> 8) & 0xFF into d1; check Cb <= 0x5C
    s += b"\xf1\xd1"                                        # MOV a0, d1
    s += b"\xf8\xc5\x08"                                    # LSR 8, d1
    s += b"\xf8\xe1\xff"                                    # AND 0xFF, d1
    s += b"\xfa\xc9\x5c\x00"                                # CMP 0x5C, d1
    b_sk3 = len(s); s += b"\xc1\x00"                        # BGT skip
    # Extract Y = a0 & 0xFF into d3; check Y >= 0x45
    s += b"\xf1\xd3"                                        # MOV a0, d3
    s += b"\xf8\xe3\xff"                                    # AND 0xFF, d3
    s += b"\xfa\xcb\x45\x00"                                # CMP 0x45, d3
    b_sk4 = len(s); s += b"\xc0\x00"                        # BLT skip
    # sat = 0x80 - Cb = (~Cb) + 0x81 in d1
    s += b"\xf2\x31"                                        # NOT d1
    s += b"\xfa\xc1\x81\x00"                                # ADD 0x81, d1 (sat = 0x80 - Cb)
    s += b"\xf8\xc5\x01"                                    # LSR 1, d1 (sat >> 1)
    s += b"\xe4"                                            # ADD d1, d0 (new_Cr = Cr + (sat >> 1))
    s += b"\xf8\xc0\x10"                                    # ASL 16, d0 (new_Cr << 16)
    s += b"\xf8\xc5\x01"                                    # LSR 1, d1 (sat >> 2)
    s += b"\xf1\x07"                                        # SUB d1, d3 (new_Y = Y - (sat >> 2))
    s += b"\xf2\x1c"                                        # OR d3, d0 ((new_Cr << 16) | new_Y)
    s += b"\xf1\xd1"                                        # MOV a0, d1
    s += b"\xfc\xe1\x00\xff\x00\xff"                        # AND 0xFF00FF00, d1 (keep alpha & Cb)
    s += b"\xf2\x14"                                        # OR d1, d0
    s += b"\xf1\xe0"                                        # MOV d0, a0 (write back NOVA amber-gold!)
    skip = len(s)
    # Restore d0, d1, d3 and return via RETS (shared helper for OSD3 @ 0x600448fa & OSD2 @ 0x6004492f!)
    s += b"\x58\x00"                                        # MOV (0, SP), d0
    s += b"\x59\x04"                                        # MOV (4, SP), d1
    s += b"\x5b\x08"                                        # MOV (8, SP), d3
    s += b"\xf8\xfe\x0c"                                    # ADD 12, SP
    s += b"\xdf\x00\x00"                                    # RET [], 0 (matches CALL ..., 0x00, 0x00)
    for b_off in (b_sk1, b_sk2, b_sk3, b_sk4):
        disp = skip - b_off
        check(0 < disp < 127, f"nova_pal skip branch overflow: {disp}")
        s[b_off + 1] = disp & 0xFF

    # Entry 1: OSD3 hook @ 0x600448fa (f1 ed f3 c9 bf 01)
    va_osd3 = va_pal + len(s)
    s += _call32(va_pal + len(s), va_pal, 0x00, 0x00)       # CALL nova_transform_a0
    s += b"\xf1\xed\xf3\xc9\xbf\x01"                        # MOV d3, a1; MOV a0, (a1); CMP 1, a3
    s += _jmp32(va_pal + len(s), 0x60044900)

    # Entry 2: OSD2 hook @ 0x6004492f (f1 e9 f3 cd bf 02)
    va_osd2 = va_pal + len(s)
    s += _call32(va_pal + len(s), va_pal, 0x00, 0x00)       # CALL nova_transform_a0
    s += b"\xf1\xe9\xf3\xcd\xbf\x02"                        # MOV d2, a1; MOV a0, (a1); CMP 2, a3
    s += _jmp32(va_pal + len(s), 0x60044935)

    check(len(s) <= 0x100, f"nova_pal stub too large: {len(s)}")
    img[off_pal:off_pal + len(s)] = s

    # Patch BOTH VSC palette stores (OSD3 @ 0x600448fa + OSD2 @ 0x6004492f)
    for hook_va, old_hex, target_va, tag in [
        (0x600448fa, "f1edf3c9bf01", va_osd3, "OSD3"),
        (0x6004492f, "f1e9f3cdbf02", va_osd2, "OSD2"),
    ]:
        h_off = hook_va - BASE
        check(bytes(img[h_off:h_off + 6]) == bytes.fromhex(old_hex), f"VSC {tag} hook mismatch @ 0x{hook_va:08x}")
        img[h_off:h_off + 6] = _jmp32(hook_va, target_va) + b"\xcb"
    log(f"  [NOVA] Warm Amber-Gold OSD theme active (OSD3+OSD2 palette hooks -> 0x{va_pal:08x}, {len(s)}B)")


def apply_video_bitrate_mod(img, plains, log=print):
    """Experimental H.264 video bitrate upgrade for 4K UHD & 1080p FHD (TruePic IX safe tier).

    Table @ 0x60545608 is shared by BOTH the H.264 encoder config (0x6040084d) AND the
    recording-time / buffer validator (0x60406cb7). Paired IPB max-bitrate ceiling @ 0x60400b3d
    is raised in lockstep so the encoder never clamps or rejects the higher 4K IPB bitrate.
      - 4K UHD (30p/25p/24p): 100 Mbps -> 160 Mbps
      - 1080p FHD SF (all fps): 50 Mbps -> 100 Mbps
      - 1080p FHD F  (all fps): 28 Mbps ->  60 Mbps
      - IPB Max Bitrate cap:  105 Mbps -> 180 Mbps (well below stock C4K 235M / 250M cap)
    Also updates Block 1 (chstft) movie quality labels in-place to show real bitrates.
    """
    u32_edits = [
        # 4K UHD 30p / 25p / 24p (100M -> 160M)
        (0x60545680, 100_000_000, 160_000_000, "4K_30p_IPB"),
        (0x60545690, 100_000_000, 160_000_000, "4K_25p_IPB"),
        (0x605456a0, 100_000_000, 160_000_000, "4K_24p_IPB"),
        # 1080p FHD SF across all 5 fps slots (50M -> 100M)
        (0x605456ac,  50_000_000, 100_000_000, "FHD_SF_fps0"),
        (0x605456bc,  50_000_000, 100_000_000, "FHD_SF_fps1"),
        (0x605456cc,  50_000_000, 100_000_000, "FHD_SF_fps2"),
        (0x605456dc,  50_000_000, 100_000_000, "FHD_SF_fps3"),
        (0x605456ec,  50_000_000, 100_000_000, "FHD_SF_fps4"),
        # 1080p FHD F across all 5 fps slots (28M -> 60M)
        (0x605456b0,  28_000_000,  60_000_000, "FHD_F_fps0"),
        (0x605456c0,  28_000_000,  60_000_000, "FHD_F_fps1"),
        (0x605456d0,  28_000_000,  60_000_000, "FHD_F_fps2"),
        (0x605456e0,  28_000_000,  60_000_000, "FHD_F_fps3"),
        (0x605456f0,  28_000_000,  60_000_000, "FHD_F_fps4"),
    ]
    for va, old_v, new_v, lbl in u32_edits:
        off = va - BASE
        actual = struct.unpack_from("<I", img, off)[0]
        check(actual == old_v, f"Video bitrate mismatch @ 0x{va:08x} ({lbl}): got {actual}, expected {old_v}")
        struct.pack_into("<I", img, off, new_v)

    # Paired IPB max-bitrate ceiling: MOV 0x06422c40 (105M), d0 -> MOV 0x0aba9500 (180M), d0
    cap_va = 0x60400b3d
    cap_off = cap_va - BASE
    old_cap = b"\xfc\xcc" + struct.pack("<I", 105_000_000)
    new_cap = b"\xfc\xcc" + struct.pack("<I", 180_000_000)
    check(bytes(img[cap_off:cap_off + 6]) == old_cap, f"IPB max-bitrate cap mismatch @ 0x{cap_va:08x}")
    img[cap_off:cap_off + 6] = new_cap

    # Update Block 1 (Simplified Chinese chstft) movie quality labels in-place to show real bitrates
    chs_chars = load_stock_chs_charset(plains[1])
    blk1 = plains[1]
    b1_labels = [
        (0x117ece, "MOV 3840\u00d72160",           "4K 160Mbps"),
        (0x117eea, "MOV 4096\u00d72160",           "C4K 235Mbps"),
        (0x113d72, "MOV 1920\u00d71080 Super Fine", "MOV 1080p SF 100Mbps"),
        (0x113d1c, "MOV 1920\u00d71080 Fine",       "MOV 1080p F 60Mbps"),
        (0x113da4, "MOV 1920\u00d71080 Fine",       "MOV 1080p F 60Mbps"),
        (0x113d42, "MOV 1920\u00d71080 ALL-Intra",  "MOV 1080p A-I 200Mbps"),
    ]
    for off, old_s, new_s in b1_labels:
        missing = [c for c in new_s if c not in chs_chars]
        check(not missing, f"Glyph(s) missing in chstft for {new_s!r}: {''.join(missing)}")
        enc_old = old_s.encode("utf-16le") + b"\x00\x00"
        enc_new = new_s.encode("utf-16le") + b"\x00\x00"
        check(len(enc_new) <= len(enc_old), f"Bitrate UI label too long @ 0x{off:06x}: {new_s!r}")
        check(bytes(blk1[off:off + len(enc_old)]) == enc_old, f"Block 1 string mismatch @ 0x{off:06x}")
        blk1[off:off + len(enc_old)] = enc_new + b"\x00" * (len(enc_old) - len(enc_new))

    log("  [VIDEO] High-bitrate mod active: 4K=160Mbps, 1080p SF=100Mbps, 1080p F=60Mbps, IPB cap=180Mbps")
    log("  [VIDEO] Block 1 chstft UI labels updated: 4K 160Mbps / C4K 235Mbps / 1080p SF 100Mbps / F 60Mbps / A-I 200Mbps")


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
                   quality="fast", zh_localize=True, use_film_pack=True, high_bitrate=False,
                   xpan=False, longpress=False, nova_ui=False, nova_card=False, log=print):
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

    src_a_ids = ["iso_auto_low", "stack_any_lens"]
    if xpan:
        src_a_ids.append("panorama")
    if longpress:
        src_a_ids.append("second_longpress")
    log(f"2. Applying Source A patches ({', '.join(src_a_ids)})...")
    src_a = load_source_a_edits(MODS_JSON, ids=tuple(src_a_ids))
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

    log("4b. Applying Quasi LUT UX enhancements (H1 preview, film names, cinema HUD fid=17, D-pad L/R)...")
    apply_lut_ux_enhancements(img, quasi_cfg, nova_card=nova_card, log=log)

    if nova_ui:
        log("4b+. Applying Lumix NOVA-style Warm Amber-Gold OSD theme...")
        apply_nova_amber_palette(img, log=log)

    if high_bitrate:
        log("4c. Applying experimental H.264 high-bitrate video mod (4K 160M / 1080p SF 100M / F 60M)...")
        apply_video_bitrate_mod(img, plains, log=log)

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
    ap.add_argument("--high-bitrate", action="store_true", help="Enable experimental 4K 160M / 1080p SF 100M / F 60M video bitrate mod")
    ap.add_argument("--xpan", action="store_true", help="Enable Hasselblad XPAN 65:24 aspect ratio with XPAN icons (panorama)")
    ap.add_argument("--longpress", action="store_true", help="Enable second long-press function on 12 buttons (second_longpress)")
    ap.add_argument("--nova-ui", action="store_true", help="Enable Lumix NOVA-style Warm Amber-Gold OSD theme")
    ap.add_argument("--nova-card", action="store_true", help="Enable Lumix NOVA-style Live View OSD1 LUT Switcher Card")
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
        high_bitrate=args.high_bitrate,
        xpan=args.xpan,
        longpress=args.longpress,
        nova_ui=args.nova_ui,
        nova_card=args.nova_card,
    )


if __name__ == "__main__":
    main()

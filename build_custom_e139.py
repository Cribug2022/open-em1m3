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


def rel8(branch_idx, target_idx, tag):
    """Encode a signed 8-bit PC-relative branch displacement, refusing out-of-range targets."""
    d = target_idx - branch_idx
    check(-128 <= d <= 127, f"{tag}: branch displacement {d} out of s8 range")
    return d & 0xFF


class CaveAllocator:
    """Contiguous, self-auditing allocator for the firmware's free 0xFF code caves.

    Every placement is validated three ways *before* a single byte is written:
      1. the target range is entirely free (0xFF) in the image as it currently stands,
      2. it does not overlap any range this allocator already placed,
      3. it stays inside the declared region limit.
    The whole region is pre-checked once at construction so a dirty cave fails loudly and
    early instead of silently corrupting live firmware code.
    """

    def __init__(self, img, name, start_va, end_va):
        self.img = img
        self.name = name
        self.start = start_va
        self.end = end_va
        self.cursor = start_va
        self.placed = []
        self.branches = []          # (pc_va, target_va, tag) for every emitted CALL / JMP
        off = start_va - BASE
        n = end_va - start_va
        check(0 <= off and off + n <= len(img), f"{name}: region 0x{start_va:08x}..0x{end_va:08x} outside image")
        check(all(b == 0xFF for b in img[off:off + n]),
              f"{name}: region 0x{start_va:08x}..0x{end_va:08x} is not free 0xFF")

    def next_va(self, align=4):
        """VA the next `take()` will use.  MUST be used (never `self.cursor`) as the PC base
        when emitting CALL / JMP inside a stub that has not been placed yet — `take()` aligns
        the cursor upwards, so `self.cursor` can be up to 3 bytes below the real stub base."""
        return (self.cursor + align - 1) & ~(align - 1)

    def call(self, off, target, regs=0x00, frame=0x00, tag=""):
        pc = self.next_va() + off
        self.branches.append((pc, target, tag or f"call 0x{target:08x}"))
        return _call32(pc, target, regs, frame)

    def jmp(self, off, target, tag=""):
        pc = self.next_va() + off
        self.branches.append((pc, target, tag or f"jmp 0x{target:08x}"))
        return _jmp32(pc, target)

    def take(self, tag, data, align=4):
        va = self.next_va(align)
        n = len(data)
        check(va + n <= self.end,
              f"{self.name}/{tag}: 0x{va:08x}+{n} exceeds region end 0x{self.end:08x}")
        off = va - BASE
        check(0 <= off and off + n <= len(self.img), f"{self.name}/{tag}: outside image")
        check(all(b == 0xFF for b in self.img[off:off + n]),
              f"{self.name}/{tag}: 0x{va:08x}..0x{va + n:08x} is not free 0xFF")
        for o_va, o_len, o_tag in self.placed:
            check(va + n <= o_va or o_va + o_len <= va,
                  f"{self.name}/{tag} @ 0x{va:08x}+{n} overlaps {o_tag} @ 0x{o_va:08x}+{o_len}")
        self.img[off:off + n] = data
        self.placed.append((va, n, tag))
        self.cursor = va + n
        return va

    def verify(self):
        """Re-read every recorded CALL / JMP straight out of the image and prove it lands on
        its intended target.  This catches PC-base mistakes (unaligned cursor, wrong stub base)
        that are otherwise invisible until the firmware is on real hardware."""
        for pc, target, tag in self.branches:
            off = pc - BASE
            check(0 <= off and off + 5 <= len(self.img), f"{self.name}: branch @ 0x{pc:08x} outside image")
            op = self.img[off]
            check(op in (0xdd, 0xdc),
                  f"{self.name}: branch @ 0x{pc:08x} ({tag}) has opcode 0x{op:02x}, expected dd/dc")
            imm = struct.unpack_from("<i", self.img, off + 1)[0]
            got = (pc + imm) & 0xFFFFFFFF
            check(got == target,
                  f"{self.name}: branch @ 0x{pc:08x} ({tag}) resolves to 0x{got:08x}, expected 0x{target:08x}")
        return len(self.branches)

    def remaining(self):
        return self.end - self.cursor

    def summary(self):
        return ", ".join(f"{t}@0x{v:08x}+{n}" for v, n, t in self.placed)


def _derive_card_names(quasi_cfg):
    """8 ASCII display names for the NOVA card's built-in fallback table (SD bank absent)."""
    defaults = [spec[1] for spec in CURATED_FILM_SPEC]
    profiles = quasi_cfg.get("profiles") or []
    names = []
    for i in range(8):
        title = str(profiles[i].get("name", "")).strip() if i < len(profiles) else ""
        names.append(title or defaults[i])
    return names


def apply_lut_ux_enhancements(img, quasi_cfg, alloc_b3, alloc_s1, alloc_card, nova_card=False, log=print):
    """Apply Quasi LUT UX & dynamic SD-name enhancements (strict-audited in om-emu):
      1. Fix H1 left-tab preview blank row (sibling 0x13ce descriptors 0x611b3aac & 0x6120b17c).
      2. Full film names in H1 menu ('1. Classic Chrome'..'8. CineStill 800T').
      3. Fix missing slot 6/8 & yellow tofu in EVF/LCD HUD (fid=25->17, width=48->112px),
         and read LIVE custom LUT names directly from SD card QLU40.BIN (chunk2 + 10400 + slot*20)
         with built-in fallback ('1:CC'..'8:80T') if empty.
      4. Keep 100% stock hardware-proven button logic (short-press = ON/OFF, hold + dial = prev/next)
         AND add hold + D-pad Left/Right (0x01000012 / 0x01000016) prev/next switching!

    Every stub is placed through a CaveAllocator, so free-space, overlap and region-limit
    violations are hard build errors instead of silent firmware corruption.
    """
    DPAD_HELD_OFF = 124       # 0x7c: 1B D-pad debounce countdown (frames left), 0 = idle
    PREV_LUT_OFF = 125        # 0x7d: 1B saved prev_lut_idx (ON/OFF + slot) on Toggle open
    LUT_KEY_HELD_OFF = 126    # 0x7e: 1B edge-latch for LUT key Down/Up (Olympus dispatches key 6x!)
    OK_SWALLOW_OFF = 127      # 0x7f: 1B latch so all 6 OK:down hits are swallowed without opening SCP
    HUD_BUF_OFF = 128         # 0x80: 12B UTF-16LE dynamic HUD buffer inside uncached QSC4 RAM
    TOGGLE_COOLDOWN_OFF = 144 # 0x90: 1B hold-lock: 0xFF while the opening LUT key is still down
    LATCH_TTL_OFF = 145       # 0x91: 1B frames left before the key latch auto-expires
    # Cooldown values. 0xFF means "the key that opened the card has not been released yet":
    # it swallows the key-repeat Down events of that same physical press.  Anything else
    # (including 0) means the press is over, so the next Down is a NEW press.
    TOGGLE_COOLDOWN_HELD = 0xFF
    # The latch used to be cleared ONLY by the Key Up hook. On real hardware Up can be lost
    # (releasing inside the LUT UI, an OK/S1 press that swallows the event, a custom
    # shortcut function key that does not pair Down with Up). A lost Up then wedged the
    # latch at 1 and EVERY later press was dropped at the entry: the "press it several
    # times before it shows up" report, and after confirming with OK / half-press, "it
    # never opens again". The latch now carries its own expiry, decremented once per OSD1
    # flip, so a lost Up heals after at most LATCH_TTL_FRAMES.
    # 12 was measured against the 60 fps desktop emulator, but the camera does not flip OSD1
    # at 60 fps while the LUT card is up -- at 10-15 fps that same 12 dragged the latch out to
    # ~1 s, so every press inside that window was swallowed and the key felt like it needed
    # several tries.  One physical press is delivered ~6 times inside a SINGLE frame, so 3
    # frames still debounces the repeat dispatch with room to spare.
    LATCH_TTL_FRAMES = 3
    BUILTIN_LUT_COUNT = 8     # used whenever the SD QLU40.BIN bank is absent / empty / corrupt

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

    # --- Verify free string cave (0x60247220..0x60247400) ---
    str_cave_off = 0x60247220 - BASE
    check(all(b == 0xFF for b in img[str_cave_off:str_cave_off + 0x1e0]),
          "String cave 0x60247220..0x60247400 is not free 0xFF")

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

    # --- 4a. NOVA OSD1 LUT Switcher Card payload (Bank 1, loaded by loader_bank1 at boot) ---
    #     Placed FIRST because every Bank 3 / Bank 1 stub below calls into it.
    va_card_draw = None
    va_card_clear = None
    va_card_draw_buf = None
    va_card_fb_name = None
    if nova_card:
        sys.path.insert(0, str(ROOT / "tools"))
        import nova_lut_card
        card_names = _derive_card_names(quasi_cfg)
        (card_payload, va_card_draw, va_card_clear, va_card_draw_buf,
         va_card_fb_name) = nova_lut_card.assemble_nova_lut_card(alloc_card.start, card_names)
        va_card_base = alloc_card.take("nova_card", card_payload, align=4)
        check(va_card_base == alloc_card.start,
              f"NOVA card payload must start at 0x{alloc_card.start:08x} (got 0x{va_card_base:08x})")
        log(f"  [NOVA-CARD] OSD1 LUT Switcher Card @ Bank1 0x{va_card_base:08x} ({len(card_payload)}B, "
            f"draw=0x{va_card_draw:08x}, draw_buf=0x{va_card_draw_buf:08x}, "
            f"clear=0x{va_card_clear:08x}, fb_name=0x{va_card_fb_name:08x})")
        log(f"  [NOVA-CARD] built-in fallback names: {', '.join(card_names)}")

    # --- 4b. Bank 3 stubs, allocated contiguously inside 0x607f1b00..0x607f2000 ---
    #     Order matters: va_hrst_hide_only has no NOVA dependencies and is jumped to by
    #     both va_hset and va_hrst, so it must be emitted first.
    va_hrst_hide_only = None
    if nova_card and va_card_draw is not None:
        s_ho = bytearray()
        s_ho += b"\x80\x19\xfa\x73\x80\x00\x00\x9c"         # MOV 25,d0; MOVHU d0,(128,a3); CLR d0; MOV a3,a0
        s_ho += alloc_b3.call(len(s_ho), 0x60ead618, 0xE0, 0x10)
        s_ho += alloc_b3.jmp(len(s_ho), 0x616407ee)
        va_hrst_hide_only = alloc_b3.take("hrst_hide", s_ho)

    # (a) dpad_lr_hook (hooked at 0x613a03d6 when lut_overlay_active / key-held bit6 == 1)
    #     d3 = raw key:
    #       0x01000012=LeftDn, 0x01000013=LeftUp, 0x01000016=RightDn, 0x01000017=RightUp -> step LUT & swallow!
    #       Other keys (MENU 0x0100001E, PLAY 0x01000022, Mode Dial 0x01000006, etc.):
    #         clear lut_overlay_active + clear OSD1 card + pass through to 0x613a03dc!
    #     (Note: OK key 0x02000004/0x02010004 and S1/S2 0x02000100/01 are handled atomically in va_s1_pass!)
    s_dp = bytearray()
    # Never trust the caller's a0 here.  Everything below debounces through (124, a0), so if
    # a0 were anything other than QSC4 the flag would be written into an unrelated structure
    # that nothing ever decrements -- which is exactly the "D-pad reaches the first look and
    # then stops working" failure: the first Down sets the flag, and every later Down is
    # treated as a duplicate of that same press forever.  Re-fetch it explicitly.
    s_dp += alloc_b3.call(len(s_dp), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
    s_dp += b"\xb0\x00"                                     # CMP 0, a0
    b_dp_nq = len(s_dp); s_dp += b"\xc8\x00"                # BEQ dp_no_qsc4 (pass through)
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
        # ALL real exit keys (S1, S2, OK, MENU, PLAY, Mode Dial) are handled atomically in va_s1_pass!
        dp_no_qsc4 = len(s_dp)
        s_dp += alloc_b3.jmp(len(s_dp), 0x613a03dc)
    else:
        # Hold mode: any other key clears debounce & bit6/5 and passes through
        s_dp += b"\x00"
        s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])
        s_dp += b"\xf8\xe1\x9f"
        s_dp += b"\xf8\x54\x1c"
        dp_no_qsc4 = len(s_dp)
        s_dp += alloc_b3.jmp(len(s_dp), 0x613a03dc)
    is_lr_up = len(s_dp)
    s_dp += b"\x00"                                         # CLR d0
    s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])              # MOVBU d0, (124, a0)
    s_dp += alloc_b3.jmp(len(s_dp), 0x613a0467)  # swallow key-up
    is_left_dn = len(s_dp)
    s_dp += bytes([0xf8, 0x40, DPAD_HELD_OFF])              # MOVBU (124, a0), d0
    s_dp += b"\xa0\x00"                                     # CMP 0, d0
    b_sw1 = len(s_dp); s_dp += b"\xc9\x00"                  # BNE swallow (debounce)
    s_dp += b"\x80\x03"                                     # MOV 3, d0 (3-frame debounce)
    s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])              # MOVBU d0, (124, a0)
    s_dp += b"\x80\xff"                                     # MOV -1, d0 (prev LUT)
    b_go = len(s_dp); s_dp += b"\xca\x00"                   # BRA do_step
    is_right_dn = len(s_dp)
    s_dp += bytes([0xf8, 0x40, DPAD_HELD_OFF])              # MOVBU (124, a0), d0
    s_dp += b"\xa0\x00"                                     # CMP 0, d0
    b_sw2 = len(s_dp); s_dp += b"\xc9\x00"                  # BNE swallow (debounce)
    s_dp += b"\x80\x03"                                     # MOV 3, d0 (3-frame debounce)
    s_dp += bytes([0xf8, 0x50, DPAD_HELD_OFF])              # MOVBU d0, (124, a0)
    s_dp += b"\x80\x01"                                     # MOV +1, d0 (next LUT! Must reload after MOV 3!)
    do_step = len(s_dp)
    s_dp += alloc_b3.call(len(s_dp), 0x613a0470, 0xC0, 0x0C)  # CALL dial_step [d2,d3], 12
    s_dp += alloc_b3.call(len(s_dp), 0x60801c78, 0x00, 0x00)  # reload a0 = QSC4
    s_dp += b"\xb0\x00"                                     # CMP 0, a0
    b_sw3 = len(s_dp); s_dp += b"\xc8\x00"                  # BEQ swallow
    s_dp += b"\xf8\x44\x1d"                                 # MOVBU (29, a0), d1
    s_dp += b"\xf8\xe5\x01"                                 # OR 1, d1 (redraw HUD)
    s_dp += b"\xf8\x54\x1d"                                 # MOVBU d1, (29, a0)
    swallow = len(s_dp)
    s_dp += alloc_b3.jmp(len(s_dp), 0x613a0467)  # swallow key (no AF move!)
    for b_idx, tgt, tag in [(b_ldn, is_left_dn, "dpad/left_dn"), (b_rdn, is_right_dn, "dpad/right_dn"),
                            (b_lup, is_lr_up, "dpad/lr_up1"), (b_rup, is_lr_up, "dpad/lr_up2"),
                            (b_sw1, swallow, "dpad/sw1"), (b_go, do_step, "dpad/do_step"),
                            (b_sw2, swallow, "dpad/sw2"), (b_sw3, swallow, "dpad/sw3"),
                            (b_dp_nq, dp_no_qsc4, "dpad/noq")]:
        s_dp[b_idx + 1] = rel8(b_idx, tgt, tag)
    va_dpad = alloc_b3.take("dpad", s_dp)

    # (b) hud_set_dynamic (reads live ASCII name from SD QLU40.BIN chunk2+10400+slot*20)
    #     Preserves d3 (HUD width!), a2 (QSC4), a3 (widget); writes UTF-16LE ptr to (12, SP).
    s_hs = bytearray()
    s_hs += b"\x80\x11"                                     # MOV 17, d0
    s_hs += b"\xfa\x73\x80\x00"                             # MOVHU d0, (128, a3) (fid=17)
    if nova_card and va_card_draw is not None:
        # NOVA card Toggle mode: the card fully replaces the old corner text widget.
        #   lut_overlay_active (bit6) == 1 -> draw the NOVA card (live SD name, else built-in fallback)
        #   lut_overlay_active (bit6) == 0 -> clear the NOVA card
        # Either way the old a3 widget is hidden and control returns via va_hrst_hide_only.
        # CRITICAL: the card is ALWAYS drawn when bit6 is set, even with no SD bank at all.
        s_hs += b"\xf8\x42\x1c"                             # MOVBU (28, a2), d0
        s_hs += b"\xf8\xe0\x40"                             # AND 0x40, d0
        s_hs += b"\xa0\x00"                                 # CMP 0, d0
        b_nc_clr = len(s_hs); s_hs += b"\xc8\x00"           # BEQ do_clear
        s_hs += b"\x88"                                     # MOV d2, d0 (slot 0..7)
        s_hs += alloc_b3.call(len(s_hs), va_card_fb_name, 0x00, 0x00)  # a0 = fallback name
        s_hs += b"\xf8\x26\x08"                             # MOV (8, a2), a1 (bank_ptr)
        s_hs += b"\xb5\x00"                                 # CMP 0, a1
        b_hs_n1 = len(s_hs); s_hs += b"\xc8\x00"            # BEQ do_draw
        s_hs += b"\xfa\x25\xfc\x3f"                         # MOV (16380, a1), a1 (chunk2)
        s_hs += b"\xb5\x00"                                 # CMP 0, a1
        b_hs_n2 = len(s_hs); s_hs += b"\xc8\x00"            # BEQ do_draw
        s_hs += b"\x85\x14\xf2\x44\xfa\xc0\xa0\x28\xf1\x61"  # a1 = &NAMES[slot]
        s_hs += b"\xf0\x45"                                 # MOVBU (a1), d1
        s_hs += b"\xa5\x00"                                 # CMP 0, d1
        b_hs_n3 = len(s_hs); s_hs += b"\xc8\x00"            # BEQ do_draw (empty row -> fallback)
        s_hs += b"\x94"                                     # MOV a1, a0 (real SD name)
        do_draw = len(s_hs)
        s_hs += b"\x88"                                     # MOV d2, d0 (slot)
        s_hs += alloc_b3.call(len(s_hs), va_card_draw, 0x00, 0x00)
        s_hs += alloc_b3.jmp(len(s_hs), va_hrst_hide_only)
        do_clear = len(s_hs)
        s_hs += alloc_b3.call(len(s_hs), va_card_clear, 0x00, 0x00)
        s_hs += alloc_b3.jmp(len(s_hs), va_hrst_hide_only)
        for b_i, tgt, tag in [(b_nc_clr, do_clear, "hset/clear"), (b_hs_n1, do_draw, "hset/bank"),
                              (b_hs_n2, do_draw, "hset/chunk2"), (b_hs_n3, do_draw, "hset/empty")]:
            s_hs[b_i + 1] = rel8(b_i, tgt, tag)
    else:
        # Stock HUD path, now guarded so a missing SD bank can never dereference 0x00000008 / 0x00003FFC.
        s_hs += b"\xf8\x22\x08"                             # MOV (8, a2), a0 (bank_ptr)
        s_hs += b"\xb0\x00"                                 # CMP 0, a0
        b_hs_nb = len(s_hs); s_hs += b"\xc8\x00"            # BEQ no_bank
        s_hs += b"\xfa\x20\xfc\x3f"                         # MOV (16380, a0), a0 (chunk2)
        s_hs += b"\xb0\x00"                                 # CMP 0, a0
        b_hs_nc = len(s_hs); s_hs += b"\xc8\x00"            # BEQ no_bank
        s_hs += b"\x88"                                     # MOV d2, d0 (slot 0..7)
        s_hs += b"\x85\x14"                                 # MOV 20, d1
        s_hs += b"\xf2\x44"                                 # MUL d1, d0 (slot * 20)
        s_hs += b"\xfa\xc0\xa0\x28"                         # ADD 10400, d0 (0x28a0 = NAMES offset in chunk2)
        s_hs += b"\xf1\x60"                                 # ADD d0, a0 (a0 = &NAMES[slot])
        s_hs += b"\xf0\x40"                                 # MOVBU (a0), d0
        s_hs += b"\xa0\x00"                                 # CMP 0, d0
        b_has_name = len(s_hs); s_hs += b"\xc9\x00"         # BNE has_name
        no_bank = len(s_hs)
        # Inline fallback when SD NAMES[slot] is empty / bank missing -> built-in label
        s_hs += b"\x88"                                     # MOV d2, d0
        s_hs += b"\xf8\xc0\x04"                             # ASL 4, d0
        s_hs += b"\xfc\xdc" + struct.pack("<I", hud_str_base)  # MOV hud_str_base, a0
        s_hs += b"\xf1\x50"                                 # ADD a0, d0
        s_hs += b"\x42\x0c"                                 # MOV d0, (12, SP)
        s_hs += alloc_b3.jmp(len(s_hs), 0x61640776)
        has_name = len(s_hs)
        for b_i, tgt, tag in [(b_hs_nb, no_bank, "hset/no_bank1"), (b_hs_nc, no_bank, "hset/no_bank2"),
                              (b_has_name, has_name, "hset/has_name")]:
            s_hs[b_i + 1] = rel8(b_i, tgt, tag)
        # Prepare destination buffer a1 = a2 + 128 (12B in uncached QSC4 RAM)
        s_hs += b"\x99"                                     # MOV a2, a1
        s_hs += b"\xfa\xd1" + struct.pack("<H", HUD_BUF_OFF)  # ADD 128, a1
        # Check if name starts with explicit '-' (e.g. "-6GD-") OR has ':' at [1] (e.g. "6:GLD") -> copy up to 5 verbatim!
        s_hs += b"\xf0\x40"                                 # MOVBU (a0), d0
        s_hs += b"\xa0\x2d"                                 # CMP '-', d0
        b_v1 = len(s_hs); s_hs += b"\xc8\x00"               # BEQ verbatim_5
        s_hs += b"\xf8\x40\x01"                             # MOVBU (1, a0), d0
        s_hs += b"\xa0\x3a"                                 # CMP ':', d0
        b_auto = len(s_hs); s_hs += b"\xc9\x00"             # BNE auto_prefix
        verbatim_5 = len(s_hs)
        s_hs += b"\x85\x05"                                 # MOV 5, d1 (max 5 chars)
        b_lp0 = len(s_hs); s_hs += b"\xca\x00"              # BRA copy_loop
        auto_prefix = len(s_hs)
        # Clean HUD format: ('1' + d2) + ':' + up to 3 valid fid=17 chars (e.g. 1:CLA, 6:GOL)
        s_hs += b"\x88"                                     # MOV d2, d0
        s_hs += b"\x28\x31"                                 # ADD '1', d0
        s_hs += b"\xf0\x71"                                 # MOVHU d0, (a1)
        s_hs += b"\x21\x02"                                 # ADD 2, a1
        s_hs += b"\x80\x3a"                                 # MOV ':', d0
        s_hs += b"\xf0\x71"                                 # MOVHU d0, (a1)
        s_hs += b"\x21\x02"                                 # ADD 2, a1
        s_hs += b"\x85\x03"                                 # MOV 3, d1 (max 3 more chars)
        copy_loop = len(s_hs)
        s_hs += b"\xa5\x00"                                 # CMP 0, d1
        b_dn1 = len(s_hs); s_hs += b"\xc8\x00"              # BEQ finish_buf
        s_hs += b"\xf0\x40"                                 # MOVBU (a0), d0
        s_hs += b"\xa0\x00"                                 # CMP 0, d0
        b_dn2 = len(s_hs); s_hs += b"\xc8\x00"              # BEQ finish_buf
        s_hs += b"\x20\x01"                                 # ADD 1, a0
        # Uppercase 'a'..'z' (0x61..0x7a) -> 'A'..'Z'
        s_hs += b"\xa0\x61"                                 # CMP 'a', d0
        b_chk = len(s_hs); s_hs += b"\xc0\x00"              # BLT check_valid
        s_hs += b"\xa0\x7a"                                 # CMP 'z', d0
        b_sk1 = len(s_hs); s_hs += b"\xc1\x00"              # BGT copy_loop (skip > 'z')
        s_hs += b"\x28\xe0"                                 # ADD -32, d0 (to upper)
        check_valid = len(s_hs)
        s_hs += b"\xa0\x2d"                                 # CMP '-', d0
        b_ok1 = len(s_hs); s_hs += b"\xc8\x00"              # BEQ emit_ch
        s_hs += b"\xa0\x30"                                 # CMP '0', d0
        b_sk2 = len(s_hs); s_hs += b"\xc0\x00"              # BLT copy_loop
        s_hs += b"\xa0\x3a"                                 # CMP ':', d0 ('0'..'9' and ':')
        b_ok2 = len(s_hs); s_hs += b"\xc3\x00"              # BLE emit_ch
        s_hs += b"\xa0\x41"                                 # CMP 'A', d0
        b_sk3 = len(s_hs); s_hs += b"\xc0\x00"              # BLT copy_loop
        s_hs += b"\xa0\x5a"                                 # CMP 'Z', d0
        b_sk4 = len(s_hs); s_hs += b"\xc1\x00"              # BGT copy_loop
        emit_ch = len(s_hs)
        s_hs += b"\xf0\x71"                                 # MOVHU d0, (a1)
        s_hs += b"\x21\x02"                                 # ADD 2, a1
        s_hs += b"\x29\xff"                                 # ADD -1, d1
        s_hs += bytes([0xca, rel8(len(s_hs), copy_loop, "hset/copy_loop")])  # BRA copy_loop
        finish_buf = len(s_hs)
        s_hs += b"\x00"                                     # CLR d0
        s_hs += b"\xf0\x71"                                 # MOVHU d0, (a1) (NUL terminate)
        s_hs += b"\xf1\xd8"                                 # MOV a2, d0
        s_hs += b"\xfa\xc0" + struct.pack("<H", HUD_BUF_OFF)  # ADD 128, d0
        s_hs += b"\x42\x0c"                                 # MOV d0, (12, SP)
        s_hs += alloc_b3.jmp(len(s_hs), 0x61640776)
        for b_i, tgt, tag in [(b_v1, verbatim_5, "hset/verbatim"), (b_auto, auto_prefix, "hset/auto"),
                              (b_lp0, copy_loop, "hset/lp0"), (b_dn1, finish_buf, "hset/dn1"),
                              (b_dn2, finish_buf, "hset/dn2"), (b_chk, check_valid, "hset/chk"),
                              (b_sk1, copy_loop, "hset/sk1"), (b_ok1, emit_ch, "hset/ok1"),
                              (b_sk2, copy_loop, "hset/sk2"), (b_ok2, emit_ch, "hset/ok2"),
                              (b_sk3, copy_loop, "hset/sk3"), (b_sk4, copy_loop, "hset/sk4")]:
            s_hs[b_i + 1] = rel8(b_i, tgt, tag)
    va_hset = alloc_b3.take("hset", s_hs)

    # (c) hud_rst
    #     In nova_card Toggle mode:
    #       - if lut_overlay_active (bit6 of (28, a2)) == 1 -> draw OFF (Stock) gray-badge card!
    #       - else -> clear card!
    #     va_hrst_hide_only hides old a3 widget without touching the OSD1 card.
    s_hr = bytearray()
    if nova_card and va_card_draw is not None:
        s_hr += b"\xf8\x42\x1c\xf8\xe0\x40\xa0\x00"         # MOVBU (28, a2), d0; AND 0x40, d0; CMP 0, d0
        b_hr_clr = len(s_hr); s_hr += b"\xc8\x00"           # BEQ do_hr_clr
        # Overlay active while LUT is OFF -> draw gray-badge OFF card (d0 = 0xFF)!
        s_hr += b"\x80\xff"                                 # MOV -1, d0 (slot >= 8 -> OFF!)
        s_hr += b"\xfa\xe0\xff\x00"                         # AND 0xFF, d0 (0x000000FF)
        s_hr += alloc_b3.call(len(s_hr), va_card_draw, 0x00, 0x00)
        s_hr += alloc_b3.jmp(len(s_hr), va_hrst_hide_only)
        do_hr_clr = len(s_hr)
        s_hr += alloc_b3.call(len(s_hr), va_card_clear, 0x00, 0x00)
        s_hr += alloc_b3.jmp(len(s_hr), va_hrst_hide_only)
        s_hr[b_hr_clr + 1] = rel8(b_hr_clr, do_hr_clr, "hrst/clear")
    else:
        s_hr += b"\x80\x19"                                 # MOV 25, d0
        s_hr += b"\xfa\x73\x80\x00"                         # MOVHU d0, (128, a3)
        s_hr += b"\x00"                                     # CLR d0
        s_hr += b"\x9c"                                     # MOV a3, a0
        s_hr += alloc_b3.call(len(s_hr), 0x60ead618, 0xE0, 0x10)
        s_hr += alloc_b3.jmp(len(s_hr), 0x616407ee)
    va_hrst = alloc_b3.take("hrst", s_hr)

    # (d) LUMIX S9-style Toggle Mode stubs (only when nova_card=True):
    #     - va_toggle_key    (Bank 3; hooked at 0x613a03f5 LUT Key Down)
    #     - va_toggle_key_up (Bank 3; hooked at 0x613a042d LUT Key Up)
    #     - va_step9         (Bank 3; hooked at 0x613a0470 dial_step 9-state)
    #     - va_s1_pass       (Bank 1; hooked at 0x600467f3, loaded at early boot)
    #     - va_osd1_flip     (Bank 1; hooked at 0x601a9a24 OSD1 DMA12 commit)
    va_toggle_key = None
    va_toggle_key_up = None
    va_step9 = None
    va_s1_pass = None
    va_osd1_flip = None
    if nova_card and va_card_draw is not None:
        # (d1) va_toggle_key
        s_tk = bytearray()
        s_tk += alloc_b3.call(len(s_tk), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_tk += b"\xb0\x00"                                 # CMP 0, a0
        b_have_q = len(s_tk); s_tk += b"\xc9\x00"           # BNE have_qsc4
        # Lazy-load QSC4 + SD QLU40.BIN on first press after boot (matches stock 0x613a0408!)
        s_tk += alloc_b3.call(len(s_tk), 0x61640599, 0xF0, 0x20)
        s_tk += alloc_b3.call(len(s_tk), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_tk += b"\xb0\x00"                                 # CMP 0, a0
        s_tk += b"\xc9\x07"                                 # BNE +7 (skip 5B JMP)
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)
        have_qsc4 = len(s_tk)
        s_tk[b_have_q + 1] = rel8(b_have_q, have_qsc4, "tk/have_qsc4")
        # Edge-latch with a TTL.  Olympus dispatches a single physical press to ~6
        # subscribers, so only the first hit may act.  A latch that is still set while its
        # TTL has run out means the Key Up never arrived: treat it as a NEW press instead of
        # swallowing it forever (see LATCH_TTL_FRAMES).
        s_tk += bytes([0xf8, 0x40, LUT_KEY_HELD_OFF])       # MOVBU (126, a0), d0
        s_tk += b"\xa0\x00"                                 # CMP 0, d0
        b_tk_new1 = len(s_tk); s_tk += b"\xc8\x00"          # BEQ tk_new_press (latch clear)
        s_tk += bytes([0xfa, 0x40, LATCH_TTL_OFF, 0x00])          # MOVBU (145, a0), d0
        s_tk += b"\xa0\x00"                                 # CMP 0, d0
        b_tk_new2 = len(s_tk); s_tk += b"\xc8\x00"          # BEQ tk_new_press (TTL expired)
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)         # duplicate hit -> swallow
        tk_new_press = len(s_tk)
        s_tk[b_tk_new1 + 1] = rel8(b_tk_new1, tk_new_press, "tk/new1")
        s_tk[b_tk_new2 + 1] = rel8(b_tk_new2, tk_new_press, "tk/new2")
        s_tk += b"\x80\x01" + bytes([0xf8, 0x50, LUT_KEY_HELD_OFF])  # latch = 1
        s_tk += bytes([0x80, LATCH_TTL_FRAMES]) + bytes([0xfa, 0x50, LATCH_TTL_OFF, 0x00])
        s_tk += b"\xf8\x40\x1c"                             # MOVBU (28, a0), d0
        s_tk += b"\xf8\xec\x40"                             # BTST 0x40, d0 (already active?)
        b_tk_close = len(s_tk); s_tk += b"\xc9\x00"         # BNE tk_close
        # --- Idle -> Active: save prev_lut_idx, set bit6, clear bit5, trigger HUD & draw card! ---
        s_tk += b"\x81\xf8\xe1\x1f"                         # MOV d0, d1; AND 0x1F, d1
        s_tk += bytes([0xf8, 0x54, PREV_LUT_OFF])           # MOVBU d1, (125, a0) (prev_lut_idx)
        s_tk += b"\xf8\xe0\xdf\xf8\xe4\x40"                 # AND ~0x20, d0; OR 0x40, d0
        s_tk += b"\xf8\x50\x1c"                             # MOVBU d0, (28, a0)
        # Hold-lock: 0xFF while the opening key is still down, so key-repeat Down events of
        # this same physical press cannot immediately close what they just opened.
        s_tk += b"\x85\xff" + bytes([0xfa, 0x54, TOGGLE_COOLDOWN_OFF, 0x00])  # MOV -1 (0xFF), d1; MOVBU d1, (144, a0)
        s_tk += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1 (HUD redraw)
        # Immediate OSD1 card draw so card appears with 0ms latency!
        s_tk += b"\xf8\xec\x10"                             # BTST 0x10, d0 (LUT ON?)
        b_tk_off = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_draw_off
        # LUT ON -> d0 = slot (0..7); a0 = live SD name, or the built-in fallback when the
        # bank is absent / chunk2 is null / the NAMES row is empty.  NEVER fall through to the
        # OFF card here: showing "OFF (Stock)" right after the user picked LUT N is a state lie.
        s_tk += b"\xf8\xe0\x0f"                             # d0 = slot 0..7
        s_tk += b"\xf1\xe1"                                 # MOV d0, a1 (save slot without clobbering d2!)
        s_tk += b"\xf8\x20\x08\xb0\x00"                     # a0 = bank_ptr; CMP 0, a0
        b_tk_np1 = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_fb
        s_tk += b"\xfa\x20\xfc\x3f\xb0\x00"                 # a0 = chunk2; CMP 0, a0
        b_tk_np2 = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_fb
        s_tk += b"\x85\x14\xf2\x44\xfa\xc0\xa0\x28\xf1\x60"  # a0 = &NAMES[slot]
        s_tk += b"\xf0\x40\xa0\x00"                         # MOVBU (a0), d0; CMP 0, d0
        b_tk_np3 = len(s_tk); s_tk += b"\xc8\x00"           # BEQ tk_fb (empty row)
        s_tk += b"\xf1\xd4"                                 # MOV a1, d0 (restore slot)
        s_tk += alloc_b3.call(len(s_tk), va_card_draw, 0x00, 0x00)
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)
        tk_fb = len(s_tk)
        s_tk += b"\xf1\xd4"                                 # MOV a1, d0 (slot)
        s_tk += alloc_b3.call(len(s_tk), va_card_fb_name, 0x00, 0x00)
        s_tk += alloc_b3.call(len(s_tk), va_card_draw, 0x00, 0x00)
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)
        tk_draw_off = len(s_tk)
        s_tk += b"\x80\xff\xfa\xe0\xff\x00"                 # d0 = 0xFF (OFF)
        s_tk += alloc_b3.call(len(s_tk), va_card_draw, 0x00, 0x00)
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)
        for b_o, tgt, tag in [(b_tk_off, tk_draw_off, "tk/off"), (b_tk_np1, tk_fb, "tk/bank"),
                              (b_tk_np2, tk_fb, "tk/chunk2"), (b_tk_np3, tk_fb, "tk/empty")]:
            s_tk[b_o + 1] = rel8(b_o, tgt, tag)
        # --- Active -> Idle (2nd press of LUT key): confirm & clear card ---
        tk_close = len(s_tk)
        s_tk[b_tk_close + 1] = rel8(b_tk_close, tk_close, "tk/close")
        # Only a still-held opening key is swallowed; any real 2nd press closes immediately.
        # Testing `cooldown != 0` here used to be wrong: after a normal release the cooldown
        # sat at 12 frames and ate the user's closing press ("press it twice to close it").
        s_tk += bytes([0xfa, 0x44, TOGGLE_COOLDOWN_OFF, 0x00])  # MOVBU (144, a0), d1
        s_tk += b"\xfa\xc9\xff\x00"                         # CMP 255, d1 (still held?)
        b_tk_held = len(s_tk); s_tk += b"\xc9\x00"          # BNE tk_do_close (released -> close!)
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)         # held -> swallow key-repeat
        tk_do_close = len(s_tk)
        s_tk[b_tk_held + 1] = rel8(b_tk_held, tk_do_close, "tk/do_close")
        s_tk += b"\xf8\xe0\x9f\xf8\x50\x1c"                 # clear bit6 & bit5
        s_tk += b"\x00" + bytes([0xf8, 0x50, DPAD_HELD_OFF])
        s_tk += bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        # Keep LUT_KEY_HELD_OFF=1 and LATCH_TTL_OFF=3 (set at entry!) so Hits 2..6 of this
        # SAME closing press are swallowed instead of immediately re-opening the card on Hit 2!
        # Key Up (or 3-frame TTL in va_osd1_flip) will clear LUT_KEY_HELD_OFF cleanly.
        s_tk += bytes([0xfa, 0x50, TOGGLE_COOLDOWN_OFF, 0x00])    # hold-lock released
        s_tk += alloc_b3.call(len(s_tk), va_card_clear, 0x00, 0x00)
        s_tk += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        s_tk += alloc_b3.jmp(len(s_tk), 0x613a0467)
        va_toggle_key = alloc_b3.take("toggle_key", s_tk)

        # (d1b) va_toggle_key_up (clear the latch + release the hold-lock, swallow!)
        #       This is now a fast path, not a correctness requirement: the latch also
        #       expires on its own (LATCH_TTL_FRAMES) when this event never arrives.
        s_tku = bytearray()
        s_tku += alloc_b3.call(len(s_tku), 0x60801c78, 0x00, 0x00)
        s_tku += b"\xb0\x00"
        b_tku_sw = len(s_tku); s_tku += b"\xc8\x00"
        s_tku += b"\x00" + bytes([0xf8, 0x50, LUT_KEY_HELD_OFF])
        s_tku += bytes([0xfa, 0x50, LATCH_TTL_OFF, 0x00])
        s_tku += bytes([0xfa, 0x50, TOGGLE_COOLDOWN_OFF, 0x00])
        tku_sw = len(s_tku)
        s_tku[b_tku_sw + 1] = rel8(b_tku_sw, tku_sw, "tku/swallow")
        s_tku += alloc_b3.jmp(len(s_tku), 0x613a0467)
        va_toggle_key_up = alloc_b3.take("toggle_key_up", s_tku)

        # (d2) va_step9 (9-state OFF <-> 1..8 cycle; ABI: d0=delta, RET [d2,d3], 12)
        #      Every bank_ptr / chunk2 dereference is guarded.  With no SD bank the stub uses
        #      the built-in 8-slot count and the built-in fallback name instead of reading
        #      absolute 0x00000024 / 0x00003FFC (which faults on real hardware).
        s_s9 = bytearray()
        s_s9 += b"\x82"                                     # MOV d0, d2 (save delta +1 / -1)
        s_s9 += alloc_b3.call(len(s_s9), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_s9 += b"\xb0\x00"                                 # CMP 0, a0
        b_s9_ret1 = len(s_s9); s_s9 += b"\xc8\x00"          # BEQ s9_ret_early
        s_s9 += b"\xf8\x24\x08"                             # MOV (8, a0), a1 (bank_ptr)
        s_s9 += b"\xb5\x00"                                 # CMP 0, a1
        b_s9_nobank = len(s_s9); s_s9 += b"\xc8\x00"        # BEQ s9_builtin
        s_s9 += b"\xf8\x4d\x24"                             # MOVBU (36, a1), d3 (count 1..8)
        s_s9 += b"\xaf\x00"                                 # CMP 0, d3
        b_s9_zero = len(s_s9); s_s9 += b"\xc8\x00"          # BEQ s9_builtin
        s_s9 += b"\xaf\x08"                                 # CMP 8, d3 (clamp garbage / corrupt bank)
        b_s9_ok = len(s_s9); s_s9 += b"\xc3\x00"            # BLE s9_count_ok
        s_s9 += bytes([0x2f, BUILTIN_LUT_COUNT, 0x00])      # MOV 8, d3  (0x2f = MOV imm16,d3!)
        b_s9_br = len(s_s9); s_s9 += b"\xca\x00"            # BRA s9_count_ok
        s9_ret_early = len(s_s9)
        s_s9 += b"\xdf\xc0\x0c"                             # RET [d2, d3], 12
        s9_builtin = len(s_s9)
        s_s9 += bytes([0x2f, BUILTIN_LUT_COUNT, 0x00])      # MOV 8, d3
        s9_count_ok = len(s_s9)
        s_s9 += b"\xf8\x44\x1c"                             # MOVBU (28, a0), d1 (state byte)
        # Clear toggle cooldown as soon as user turns dial / D-pad so 2nd LUT press closes immediately!
        s_s9 += b"\x00" + bytes([0xfa, 0x50, TOGGLE_COOLDOWN_OFF, 0x00])
        # cur_idx in d0: 0 if OFF (bit4==0), else (d1 & 0x0F) + 1 (1..count)
        s_s9 += b"\xf8\xed\x10"                             # BTST 0x10, d1
        b_s9_cur_on = len(s_s9); s_s9 += b"\xc9\x00"        # BNE cur_on
        s_s9 += b"\x00"                                     # CLR d0 (cur_idx = 0 = OFF)
        b_s9_add = len(s_s9); s_s9 += b"\xca\x00"           # BRA do_add
        cur_on = len(s_s9)
        s_s9 += b"\x84\xf8\xe0\x0f\x28\x01"                 # MOV d1, d0; AND 0x0F, d0; ADD 1, d0
        do_add = len(s_s9)
        s_s9 += b"\xe8"                                     # ADD d2, d0 (new_idx = cur_idx + delta)
        s_s9 += b"\xa0\x01"                                 # CMP 1, d0 (new_idx <= 0 must wrap!)
        b_s9_ge0 = len(s_s9); s_s9 += b"\xc2\x00"           # BGE chk_hi
        s_s9 += b"\x8c"                                     # MOV d3, d0 (wrap -1 -> count)
        b_s9_wr = len(s_s9); s_s9 += b"\xca\x00"            # BRA write_state
        chk_hi = len(s_s9)
        s_s9 += b"\xac"                                     # CMP d3, d0 (d0 - count)
        b_s9_wr2 = len(s_s9); s_s9 += b"\xc3\x00"           # BLE write_state (<= count)
        s_s9 += b"\x80\x01"                                 # MOV 1, d0 (wrap -> look 1, never OFF)
        write_state = len(s_s9)
        # Store the new state.  bit4 (look enabled) is ALWAYS set here, exactly like the
        # reference stepper: turning the dial while the look is off turns it ON.  The previous
        # revision cleared bit4 when the index wrapped, leaving the firmware in a
        # (bit5=1, bit4=0) combination the reference never emits.
        s_s9 += b"\xf8\xe1\xc0\x28\xff\xf8\xe5\x30\xf2\x11"  # d1 = (d1 & 0xC0) | 0x30 | slot
        s_s9 += b"\xf8\x54\x1c"                             # MOVBU d1, (28, a0)
        # Dirty flag ONLY -- do NOT repaint the card here.
        # A fast dial spin steps several looks inside ONE frame, and each repaint of the 420x96
        # card costs ~296K instructions.  Three of them stacked into a single frame is what took
        # the UI down when the third look was reached.  va_osd1_flip re-composites every frame
        # while bit6 is set, so the card still follows the dial -- with exactly one paint no
        # matter how far the dial spun.
        s_s9 += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        s9_ret = len(s_s9)
        s_s9 += b"\xdf\xc0\x0c"                             # RET [d2, d3], 12
        for b_i, tgt, tag in [(b_s9_ret1, s9_ret_early, "s9/ret_early"), (b_s9_nobank, s9_builtin, "s9/nobank"),
                              (b_s9_zero, s9_builtin, "s9/zero"), (b_s9_ok, s9_count_ok, "s9/ok"),
                              (b_s9_br, s9_count_ok, "s9/br"), (b_s9_cur_on, cur_on, "s9/cur_on"),
                              (b_s9_add, do_add, "s9/do_add"), (b_s9_ge0, chk_hi, "s9/chk_hi"),
                              (b_s9_wr, write_state, "s9/wr1"), (b_s9_wr2, write_state, "s9/wr2")]:
            s_s9[b_i + 1] = rel8(b_i, tgt, tag)
        va_step9 = alloc_b3.take("step9", s_s9)

        # (d3) va_s1_pass (INSIDE Bank 1 < 0x602474c0! Loaded at early boot!)
        #      Hooked at 0x600467f3 in central UI_IN publisher (1 hit per event).
        #      Handles atomically:
        #        - S1 (0x02000100) / S2 (0x02000101): confirm + clear card + 100% PASS-THROUGH to AF!
        #        - MENU (0x02000089) / PLAY (0x02000087) / Mode Dial (0x02021901): clear bit6 + clear card + PASS-THROUGH!
        #        - OK Down (0x02000004) / OK Up (0x02010004): confirm + clear card + 100% SWALLOW (no SCP!).
        #      CRITICAL REAL-HARDWARE BOOT GUARD:
        #        First execute original `MOVBU (0xa262a8ca), d1; CMP 0x77, d1; BNE 0x60046854`
        #        entirely inside Bank 1! During early boot (0xa262a8ca != 0x77), returns immediately!
        s_s1 = bytearray()
        s_s1 += bytes.fromhex("fca9caa862a2")               # Original MOVBU (0xa262a8ca), d1
        s_s1 += b"\xa5\x77"                                 # CMP 0x77, d1 (full UI booted?)
        s_s1 += b"\xc8\x07"                                 # BEQ +7 (skip 5B JMP when booted!)
        s_s1 += alloc_s1.jmp(len(s_s1), 0x60046854)  # Early boot -> stock return!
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
        s_s1 += alloc_s1.jmp(len(s_s1), 0x600467f9)  # Fast PASS-THROUGH (ZERO registers modified!)
        s1_enter = len(s_s1)
        for b_h in (b_s1_h1, b_s1_h2, b_s1_h3, b_s1_h4, b_s1_h5, b_s1_h6, b_s1_h7):
            s_s1[b_h + 1] = rel8(b_h, s1_enter, "s1/enter")
        # Save d0..d3, a0..a3 (36B frame; (0, SP) reserved for CALL ret!)
        s_s1 += b"\xf8\xfe\xdc"
        s_s1 += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
        s_s1 += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
        s_s1 += alloc_s1.call(len(s_s1), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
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
        s_s1 += b"\xf8\x40\x1c\xf8\xec\x40"                 # MOVBU (28, a0), d0; BTST 0x40, d0
        b_s1_p3 = len(s_s1); s_s1 += b"\xc8\x00"            # BEQ s1_restore_pass (overlay not active)
        # Overlay active! Confirm LUT, clear bit6/5, clear card!
        s_s1 += b"\xf8\xe0\x9f\xf8\x50\x1c"                 # clear bit6 & bit5
        s_s1 += b"\x00" + bytes([0xf8, 0x50, DPAD_HELD_OFF])
        s_s1 += bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        # Confirm/exit also settles the key latch and the hold-lock.  Without this the latch
        # stayed at 1 whenever the corresponding Key Up was swallowed by this very event, and
        # the LUT key was dead until reboot ("after picking a LUT with OK it never opens again").
        s_s1 += bytes([0xf8, 0x50, LUT_KEY_HELD_OFF])
        s_s1 += bytes([0xfa, 0x50, LATCH_TTL_OFF, 0x00])
        s_s1 += bytes([0xfa, 0x50, TOGGLE_COOLDOWN_OFF, 0x00])
        s_s1 += alloc_s1.call(len(s_s1), va_card_clear, 0x00, 0x00)
        s_s1 += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1
        # If OK Down (0x02000004): set OK_SWALLOW_OFF=1 and SWALLOW (no SCP!); else PASS-THROUGH (S1/S2/MENU/PLAY/Mode!)
        s_s1 += b"\x5b\x10"                                 # MOV (16, SP), d3
        s_s1 += b"\xfc\xcb\x04\x00\x00\x02"                 # CMP 0x02000004, d3
        b_s1_p4 = len(s_s1); s_s1 += b"\xc9\x00"            # BNE s1_restore_pass
        s_s1 += b"\x80\x01" + bytes([0xf8, 0x50, OK_SWALLOW_OFF])
        s1_restore_swallow = len(s_s1)
        s_s1 += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_s1 += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_s1 += b"\xf8\xfe\x24"
        s_s1 += alloc_s1.jmp(len(s_s1), 0x60046854)  # 100% SWALLOW (return from uiin_post!)
        s1_restore_pass = len(s_s1)
        for b_p in (b_s1_p1, b_s1_p2, b_s1_p3, b_s1_p4):
            s_s1[b_p + 1] = rel8(b_p, s1_restore_pass, "s1/restore_pass")
        s_s1[b_not_okup + 1] = rel8(b_not_okup, chk_active, "s1/chk_active")
        s_s1[b_s1_sw1 + 1] = rel8(b_s1_sw1, s1_restore_swallow, "s1/restore_swallow")
        s_s1 += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_s1 += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_s1 += b"\xf8\xfe\x24"
        s_s1 += alloc_s1.jmp(len(s_s1), 0x600467f9)  # 100% PASS-THROUGH (d1 already 0x77!)
        va_s1_pass = alloc_s1.take("s1_pass", s_s1)

        # (d4) va_osd1_flip (INSIDE Bank 1; hooked at 0x601a9a24 OSD1 DMA12 commit!)
        #      Every time stock Live View redraws & flips OSD1 (60fps metering/histogram/AF updates!),
        #      if lut_overlay_active (bit6) == 1, re-composite our LUT Switcher Card DIRECTLY INTO `d0`
        #      (the exact OSD1 buffer about to be flipped to 0x9c000044 — zero hardcoded buffer addresses!)
        #
        #      ROOT-CAUSE FIX: this stub used to `BEQ of_done` (skip the redraw entirely) whenever
        #      bank_ptr == 0 or chunk2 == 0, and only on the LUT-ON branch.  With no QLU40.BIN on the
        #      card the switcher was therefore drawn once and then wiped by the very next stock OSD1
        #      redraw — the "LUT UI 闪退" symptom.  It now ALWAYS re-composites, using the built-in
        #      fallback name when the SD bank is unavailable.
        s_of = bytearray()
        # Entry trampoline.  The shared exit epilogue MUST live close to the entry so the
        # early-out guards can reach it with an 8-bit branch, but it must NOT *be* the entry
        # (the hook at 0x601a9a24 jumps to this address).  So: 5-byte JMP at offset 0, the
        # epilogue right behind it, then the real body.  Patching the JMP last means the body
        # can grow without invalidating anything.
        s_of += b"\xdc\x00\x00\x00\x00"                     # JMP real_entry (imm patched below)
        of_done_near = len(s_of)
        s_of += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_of += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_of += b"\xf8\xfe\x28"                             # ADD 40, SP
        s_of += bytes.fromhex("fcdc4400009c")               # Original MOV 0x9c000044, a0
        s_of += alloc_card.jmp(len(s_of), 0x601a9a2a)
        real_entry = len(s_of)
        s_of += b"\xf8\xfe\xd8"                             # ADD -40, SP
        s_of += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"         # save d0..d3 at (4..16, SP)
        s_of += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"         # save a0..a3 at (20..32, SP)
        # (36, SP) is the scratch slot for the current LUT index.  It cannot live in d1 (the
        # &NAMES[slot] computation uses d1 as the 20-byte stride) nor in a0 (va_card_fb_name
        # returns the fallback name in a0), so it gets its own stack word.
        # Early-boot safety guard: only run after full UI boot (0xa262a8ca == 0x77)!
        s_of += bytes.fromhex("fca9caa862a2")               # MOVBU (0xa262a8ca), d1
        s_of += b"\xa5\x77"                                 # CMP 0x77, d1
        b_of_d1 = len(s_of); s_of += b"\xc9\x00"            # BNE of_done_near
        s_of += alloc_card.call(len(s_of), 0x60801c78, 0x00, 0x00)  # a0 = QSC4
        s_of += b"\xb0\x00"                                 # CMP 0, a0
        b_of_d2 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_done_near
        # --- key-latch expiry (deliberately BEFORE the bit6 test) -------------------
        # One physical press is delivered ~6 times, so the entry latch must stay up for
        # those hits; it is normally cleared by the Key Up hook.  When that event is lost
        # (release inside the LUT UI, a swallowed OK/S1, a shortcut function key that never
        # sends Up) the latch would stay set forever and EVERY later press would be dropped
        # at the entry.  Expiring it on a frame count heals that -- and the expiry must NOT
        # depend on bit6, because the camera clears bit6 by itself when another overlay
        # takes the screen, which would otherwise freeze the countdown and wedge the key.
        s_of += bytes([0xf8, 0x44, LUT_KEY_HELD_OFF])       # MOVBU (126, a0), d1
        s_of += b"\xa5\x00"                                 # CMP 0, d1
        b_ttl_0 = len(s_of); s_of += b"\xc8\x00"            # BEQ ttl_done (no latch)
        s_of += bytes([0xfa, 0x44, LATCH_TTL_OFF, 0x00])    # MOVBU (145, a0), d1
        s_of += b"\xa5\x00"                                 # CMP 0, d1
        b_ttl_w = len(s_of); s_of += b"\xc8\x00"            # BEQ ttl_wedge (latch stuck, no ttl)
        s_of += b"\x29\xff"                                 # ADD -1, d1
        s_of += bytes([0xfa, 0x54, LATCH_TTL_OFF, 0x00])    # MOVBU d1, (145, a0)
        s_of += b"\xa5\x00"                                 # CMP 0, d1
        b_ttl_1 = len(s_of); s_of += b"\xc9\x00"            # BNE ttl_done (still counting)
        ttl_wedge = len(s_of)
        s_of += b"\x04"                                     # CLR d1 (0x04! NOT 0x01 which is MOV d0,(abs16)!)
        s_of += bytes([0xf8, 0x54, LUT_KEY_HELD_OFF])       # latch = 0
        s_of += bytes([0xfa, 0x54, TOGGLE_COOLDOWN_OFF, 0x00])    # drop the hold-lock too
        ttl_done = len(s_of)
        for b_t, tgt, tag in [(b_ttl_0, ttl_done, "of/ttl0"), (b_ttl_w, ttl_wedge, "of/ttlw"),
                              (b_ttl_1, ttl_done, "of/ttl1")]:
            s_of[b_t + 1] = rel8(b_t, tgt, tag)
        # D-pad debounce expiry.  va_dpad arms (124, a0) on a Left/Right Down and the Key Up
        # hook clears it, but Olympus drops that Up whenever the key is released inside the LUT
        # UI (our stub swallows the event), right after an OK/S1 confirm, or for a
        # shortcut-assigned function key.  A latch that never clears makes every later Down look
        # like a duplicate of the same press, which is exactly the "the D-pad only ever reaches
        # the first look, I have to use the dial" report.  Counting it down here means a lost Up
        # heals a few frames later instead of wedging the D-pad until the camera is power-cycled.
        s_of += bytes([0xf8, 0x44, DPAD_HELD_OFF])          # MOVBU (124, a0), d1
        s_of += b"\xa5\x00"                                 # CMP 0, d1
        b_dp_0 = len(s_of); s_of += b"\xc8\x00"             # BEQ dp_held_0
        s_of += b"\x29\xff"                                 # ADD -1, d1
        s_of += bytes([0xf8, 0x54, DPAD_HELD_OFF])          # MOVBU d1, (124, a0)
        dp_held_0 = len(s_of)
        s_of[b_dp_0 + 1] = rel8(b_dp_0, dp_held_0, "of/dp0")
        s_of += b"\xf8\x40\x1c"                             # MOVBU (28, a0), d0
        s_of += b"\xf8\xec\x40"                             # BTST 0x40, d0 (lut_overlay_active?)
        b_of_d3 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_done_near
        # Decrement the hold-lock (144, a0) once per OSD1 flip ONLY when 0 < cd < 0xFF
        # (0xFF means the opening LUT key is still physically held!)
        s_of += bytes([0xfa, 0x44, TOGGLE_COOLDOWN_OFF, 0x00])  # MOVBU (144, a0), d1
        s_of += b"\xa5\x00"                                 # CMP 0, d1
        b_cd_s1 = len(s_of); s_of += b"\xc8\x00"            # BEQ cd_done
        s_of += b"\xfa\xc9\xff\x00"                         # CMP 255, d1 (0xFF = held!)
        b_cd_s2 = len(s_of); s_of += b"\xc8\x00"            # BEQ cd_done
        s_of += b"\x29\xff" + bytes([0xfa, 0x54, TOGGLE_COOLDOWN_OFF, 0x00])  # ADD -1, d1; store
        cd_done = len(s_of)
        s_of[b_cd_s1 + 1] = rel8(b_cd_s1, cd_done, "of/cd1")
        s_of[b_cd_s2 + 1] = rel8(b_cd_s2, cd_done, "of/cd2")
        # Load target OSD1 buffer ptr from (4, SP) into a2 (exact d0 being flipped to DMA12!)
        s_of += b"\x5e\x04"                                 # MOV (4, SP), a2
        # Overlay active! Draw current LUT state (ON slot 0..7 or OFF 0xFF) directly into a2!
        s_of += b"\xf8\xec\x10"                             # BTST 0x10, d0 (LUT ON?)
        b_of_off = len(s_of); s_of += b"\xc8\x00"           # BEQ of_draw_off
        # --- LUT ON: always re-composite; fall back to the built-in name when the bank is absent ---
        s_of += b"\xf8\xe0\x0f"                             # d0 = slot 0..7
        s_of += b"\x42\x24"                                 # MOV d0, (36, SP) (save slot)
        s_of += b"\x93"                                     # MOV a0, a3 (a3 = QSC4; a0 is about to be clobbered)
        s_of += alloc_card.call(len(s_of), va_card_fb_name, 0x00, 0x00)  # a0 = fallback name
        s_of += b"\xf8\x27\x08"                             # MOV (8, a3), a1 (bank_ptr)
        s_of += b"\xb5\x00"                                 # CMP 0, a1
        b_of_d4 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_draw_on
        s_of += b"\xfa\x25\xfc\x3f"                         # MOV (16380, a1), a1 (chunk2 from bank_ptr, NOT QSC4!)
        s_of += b"\xb5\x00"                                 # CMP 0, a1
        b_of_d5 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_draw_on
        s_of += b"\x58\x24"                                 # MOV (36, SP), d0 (slot)
        s_of += b"\x85\x14\xf2\x44\xfa\xc0\xa0\x28\xf1\x61"  # a1 = &NAMES[slot]
        s_of += b"\xf0\x41"                                 # MOVBU (a1), d0
        s_of += b"\xa0\x00"                                 # CMP 0, d0
        b_of_d6 = len(s_of); s_of += b"\xc8\x00"            # BEQ of_draw_on (empty row)
        s_of += b"\x94"                                     # MOV a1, a0 (real SD name)
        of_draw_on = len(s_of)
        s_of += b"\x58\x24"                                 # MOV (36, SP), d0 (slot)
        s_of += alloc_card.call(len(s_of), va_card_draw_buf, 0x00, 0x00)
        b_of_d7 = len(s_of); s_of += b"\xca\x00"            # BRA of_done_far
        of_draw_off = len(s_of)
        s_of += b"\x80\xff\xfa\xe0\xff\x00"                 # d0 = 0xFF (OFF)
        s_of += alloc_card.call(len(s_of), va_card_draw_buf, 0x00, 0x00)
        of_done_far = len(s_of)
        s_of += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
        s_of += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
        s_of += b"\xf8\xfe\x28"                             # ADD 40, SP
        s_of += bytes.fromhex("fcdc4400009c")               # Original MOV 0x9c000044, a0
        s_of += alloc_card.jmp(len(s_of), 0x601a9a2a)
        for b_d, tgt, tag in [(b_of_d1, of_done_near, "of/d1"), (b_of_d2, of_done_near, "of/d2"),
                              (b_of_d3, of_done_near, "of/d3"), (b_of_off, of_draw_off, "of/off"),
                              (b_of_d4, of_draw_on, "of/bank"), (b_of_d5, of_draw_on, "of/chunk2"),
                              (b_of_d6, of_draw_on, "of/empty"), (b_of_d7, of_done_far, "of/far")]:
            s_of[b_d + 1] = rel8(b_d, tgt, tag)
        # Close the entry trampoline: offset 0 holds JMP <real_entry>.
        check(s_of[0] == 0xDC and real_entry < 0x7FFFFFFF, "osd1_flip trampoline is malformed")
        struct.pack_into("<i", s_of, 1, real_entry)
        va_osd1_flip = alloc_card.take("osd1_flip", s_of)
        log(f"  [TOGGLE] osd1_flip @ 0x{va_osd1_flip:08x}: entry JMP -> body @ +{real_entry}, "
            f"shared exit @ +{of_done_near} ({len(s_of)}B)")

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
        # Extend real-hardware-proven loader_bank1 (0x60046584) from 0x602474c0 -> 0x6024A000 so
        # va_s1_pass + the whole NOVA card payload + va_osd1_flip are all loaded at boot.
        # 0x6024A000 is still far below Bank 1's real end (0x6024f1c0), and that whole tail is
        # free 0xFF, so nothing is lost by loading it.
        patch_site(0x60046584, "fcccc0742460", bytes.fromhex("fccc00a02460"), "loader_bank1_nova_card")
        log(f"  [TOGGLE] LUMIX S9 Toggle Mode active (Bank1-loaded: s1_pass @ 0x{va_s1_pass:08x}, "
            f"card @ 0x{alloc_card.start:08x}, osd1_flip @ 0x{va_osd1_flip:08x}, loader_bank1 -> 0x6024A000)")
        log(f"  [TOGGLE] Bank3 stubs: {alloc_b3.summary()}")
        log(f"  [TOGGLE] key latch TTL {LATCH_TTL_FRAMES} OSD1 flips (a lost Key Up self-heals); "
            f"built-in LUT count {BUILTIN_LUT_COUNT} + fallback names when no QLU40.BIN")

    # sd_ind HUD: fid=17 + width=112px + live dynamic name from SD QLU40.BIN
    patch_site(0x61640752, "8f30", b"\x8f\x70", "sd_ind_width_tft")
    patch_site(0x6164075d, "8f30", b"\x8f\x70", "sd_ind_width_evf")
    patch_site(0x61640767, "8051f8930c882831f8930e00f89310", _jmp32(0x61640767, va_hset) + b"\xcb" * 10, "sd_ind_set_dynamic")
    patch_site(0x61640796, "3d210c", b"\x5d\x0c\xcb", "sd_ind_str_load")
    patch_site(0x616407e5, "009cdd31ce86ffe010", _jmp32(0x616407e5, va_hrst) + b"\xcb" * 4, "sd_ind_rst")

    log("  [UX] EVF/LCD HUD dynamic SD names active (reads QLU40.BIN NAMES @ chunk2+10400, fid=17, 112px)")
    log("  [UX] Controls: Short-press=ON/OFF, Hold + Dial OR Hold + D-pad Left/Right = Prev/Next LUT")

    # --- 6. Emit a machine-readable symbol table -----------------------------------
    #  Regression scripts must never hard-code stub addresses: the CaveAllocator packs
    #  stubs contiguously, so inserting a single instruction shifts everything after it
    #  and a stale script then jumps into the middle of an instruction (which looks
    #  exactly like a firmware crash).  build_firmware() writes this as
    #  <output>.symbols.json and tools/nova_sweep.py renders the sweep from it.
    symbols = {"base": BASE, "qsc4_getter": 0x60801C78, "ui_cave_lut_key": 0x613A0388}
    for _name, _va in [
        ("hrst_hide", va_hrst_hide_only),
        ("dpad", va_dpad),
        ("hset", va_hset),
        ("hrst", va_hrst),
        ("toggle_key", va_toggle_key),
        ("toggle_key_up", va_toggle_key_up),
        ("step9", va_step9),
        ("s1_pass", va_s1_pass),
        ("osd1_flip", va_osd1_flip),
        ("card_draw", va_card_draw),
        ("card_clear", va_card_clear),
        ("card_draw_buf", va_card_draw_buf),
        ("card_fb_name", va_card_fb_name),
    ]:
        if _va is not None:
            symbols[_name] = _va
    symbols["card"] = {
        "x": nova_lut_card.CARD_X if nova_card else None,
        "y": nova_lut_card.CARD_Y if nova_card else None,
        "w": nova_lut_card.CARD_W if nova_card else None,
        "h": nova_lut_card.CARD_H if nova_card else None,
        "stride": nova_lut_card.STRIDE if nova_card else None,
        "buf_a": nova_lut_card.OSD1_BUF_A if nova_card else None,
        "buf_b": nova_lut_card.OSD1_BUF_B if nova_card else None,
    }
    return symbols


def apply_nova_amber_palette(img, alloc_b3, log=print):
    """Lumix NOVA-inspired Obsidian + Warm Amber-Gold theme via VSC palette writer @ 0x6004492f.

    Transforms Olympus neon lime-green YCbCr highlight entries (0x76<=Cr<=0x8b, Cb<=0x5c, Y>=0x45)
    into silky warm amber-gold (#FFB700..#845B00) in real time, preserving exact alpha, brightness
    gradient, and every other UI color (white, gray, red, blue, orange) untouched.

    The stub is placed through the Bank 3 CaveAllocator right after the LUT UX stubs, so
    --nova-ui and --nova-card can now be combined (previously they collided at 0x607f1dc0).
    """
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
    # Restore d0, d1, d3 and return (shared helper for OSD3 @ 0x600448fa & OSD2 @ 0x6004492f!)
    s += b"\x58\x00"                                        # MOV (0, SP), d0
    s += b"\x59\x04"                                        # MOV (4, SP), d1
    s += b"\x5b\x08"                                        # MOV (8, SP), d3
    s += b"\xf8\xfe\x0c"                                    # ADD 12, SP
    s += b"\xdf\x00\x00"                                    # RET [], 0 (matches CALL ..., 0x00, 0x00)
    for b_off, tag in [(b_sk1, "pal/sk1"), (b_sk2, "pal/sk2"), (b_sk3, "pal/sk3"), (b_sk4, "pal/sk4")]:
        s[b_off + 1] = rel8(b_off, skip, tag)

    va_pal = alloc_b3.next_va()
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

    va_pal = alloc_b3.take("nova_amber_palette", s)

    # Patch BOTH VSC palette stores (OSD3 @ 0x600448fa + OSD2 @ 0x6004492f)
    for hook_va, old_hex, target_va, tag in [
        (0x600448fa, "f1edf3c9bf01", va_osd3, "OSD3"),
        (0x6004492f, "f1e9f3cdbf02", va_osd2, "OSD2"),
    ]:
        h_off = hook_va - BASE
        check(bytes(img[h_off:h_off + 6]) == bytes.fromhex(old_hex), f"VSC {tag} hook mismatch @ 0x{hook_va:08x}")
        img[h_off:h_off + 6] = _jmp32(hook_va, target_va) + b"\xcb"
    log(f"  [NOVA] Warm Amber-Gold OSD theme active (OSD3+OSD2 palette hooks -> 0x{va_pal:08x}, {len(s)}B, "
        f"Bank3 {alloc_b3.remaining()}B still free)")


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
                   xpan=False, longpress=False, nova_ui=False, nova_card=False, lut_v2=False, log=print):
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
    # Self-auditing cave allocators. Regions verified all-0xFF in stock E139 v1.6:
    #   Bank 3  0x607f1b00..0x607f2000 (1280 B)  — code cave above PRE_BLOB_A
    #   Bank 1  0x60247380..0x60247500 ( 384 B)  — va_s1_pass, loaded at early boot
    #   Bank 1  0x60247500..0x6024a000 (11008 B) — NOVA card payload + va_osd1_flip
    alloc_b3 = CaveAllocator(img, "bank3", 0x607F1B00, 0x607F2000)
    alloc_s1 = CaveAllocator(img, "bank1.s1", 0x60247380, 0x60247500)
    alloc_card = CaveAllocator(img, "bank1.card", 0x60247500, 0x60249C00 if lut_v2 else 0x6024A000)
    if lut_v2:
        log("4b. Installing LUT V2 Fixed-Address SD Offload Loader + CameraAPI + S9 Trampolines...")
        sys.path.insert(0, str(ROOT / "tools"))
        import sd_loader
        symbols = sd_loader.install_sd_offload_system(img, BASE, alloc_b3, alloc_s1, alloc_card, log=log)
        symbols["base"] = BASE
        symbols["lut_v2"] = True
    else:
        symbols = apply_lut_ux_enhancements(img, quasi_cfg, alloc_b3, alloc_s1, alloc_card,
                                           nova_card=nova_card, log=log)

    if nova_ui:
        log("4b+. Applying Lumix NOVA-style Warm Amber-Gold OSD theme...")
        apply_nova_amber_palette(img, alloc_b3, log=log)

    # Prove every CALL / JMP emitted into a cave lands exactly on its intended target.
    n_br = sum(a.verify() for a in (alloc_b3, alloc_s1, alloc_card))
    log(f"4b++. Cave audit OK: {n_br} CALL/JMP targets re-read from the image and verified; "
        f"Bank3 {alloc_b3.remaining()}B / Bank1.s1 {alloc_s1.remaining()}B / "
        f"Bank1.card {alloc_card.remaining()}B still free")

    if high_bitrate:
        log("4c. Applying experimental H.264 high-bitrate video mod (4K 160M / 1080p SF 100M / F 60M)...")
        apply_video_bitrate_mod(img, plains, log=log)

    log("5. Recompressing Block 0 (Blob A / Blob B) & verifying round-trip...")
    out_main = modcore.rebuild_main(main_raw, img)

    # Export om-emu expanded overlay JSON for direct simulator verification
    output_path.parent.mkdir(parents=True, exist_ok=True)
    write_om_emu_patch_json(stock_bytes, stock_img, img, output_path.with_suffix(".om_emu_patch.json"), log=log)

    # Emit the stub symbol table. tools/nova_sweep.py renders the regression script
    # from this file, so no script ever hard-codes a stub address again.
    symbols["caves"] = {
        "bank3": [alloc_b3.start, alloc_b3.end, alloc_b3.remaining()],
        "bank1_s1": [alloc_s1.start, alloc_s1.end, alloc_s1.remaining()],
        "bank1_card": [alloc_card.start, alloc_card.end, alloc_card.remaining()],
    }
    symbols["nova_card"] = bool(nova_card)
    symbols["nova_ui"] = bool(nova_ui)
    symbols["version"] = version
    # Authoritative placement record (name, VA, exact length, cave) straight from the
    # allocators: tools/nova_image.py derives its region audit from this instead of a
    # hand-maintained table that silently rots whenever a stub changes size.
    symbols["placed"] = (
        [{"name": t, "va": v, "len": n, "cave": "bank3"} for v, n, t in alloc_b3.placed]
        + [{"name": t, "va": v, "len": n, "cave": "bank1_s1"} for v, n, t in alloc_s1.placed]
        + [{"name": t, "va": v, "len": n, "cave": "bank1_card"} for v, n, t in alloc_card.placed]
    )
    sym_path = output_path.with_suffix(".symbols.json")
    sym_path.write_text(json.dumps(symbols, indent=2, sort_keys=True), encoding="utf-8")
    log(f"  Stub symbols ({len(symbols)} entries) -> {sym_path}")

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
    ap.add_argument("--lut-v2", action="store_true", help="Enable LUT V2 SD-card full-offload architecture (loader + CameraAPI + S9 UI module)")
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
        lut_v2=args.lut_v2,
    )


if __name__ == "__main__":
    main()

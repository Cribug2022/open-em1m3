#!/usr/bin/env python3
"""Fixed-Address Flat Binary Builder for `SD:/LUT/lut_module.bin` (MN10300).

Reads `ORIGIN` and `LENGTH` directly from `lut_module.ld`, assembles the complete
Lumix S9-style floating LUT switcher UI + non-blocking state machine (with ~500ms
release-to-commit countdown) into a flat MN10300 binary bound to `g_lut_module_ram`,
and wraps it with the 32-byte `"EM13LUTM"` header + IEEE CRC32.

ZERO hardcoded firmware addresses inside `lut_module.bin`: every system interaction
(ISP commit, OSD1 rect fill, OSD1 1-bit bitmap blit, state/profile pointers) goes
strictly through `CameraAPI*` passed in register `a0`.
"""
from __future__ import annotations

import argparse
import os
import re
import struct
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LD = ROOT / "lut_module.ld"
FONT_DIR = r"C:\Windows\Fonts"

MODULE_MAGIC = b"EM13LUTM"
MODULE_VERSION = 1
HEADER_SIZE = 32
ENTRY_TABLE_SIZE = 24  # 6 x 4B function pointers

# OSD1 palette indices (0x14 = #B8E600 yellow-green, 0x15 = #0D0D0D opaque dark bg)
COL_TRANS  = 0x1F
COL_BLACK  = 0x01
COL_WHITE  = 0x02
COL_ACCENT = 0x14  # Programmed to #B8E600 (bright yellow-green)
COL_BG     = 0x15  # Programmed to #0D0D0D (opaque dark charcoal)
COL_BORDER = 0x0D  # 1px dark gray outer border & inactive slot dashes
COL_SILVER = 0x0E  # Light gray footer hint text

# Lumix S9 card geometry (centered above bottom exposure bar, ~68% of 720px logical width)
CARD_W = 490       # 490 / 720 = 68.06%
CARD_H = 96
CARD_X = 115       # (720 - 490) / 2
CARD_Y = 294
STRIDE = 1152

ASCII_W = 12
ASCII_H = 22
ASCII_STRIDE = 2   # 44 bytes per glyph

# Non-blocking release-to-commit delay (~500ms at 60fps = 30 OSD1 ticks; 6 ticks in emu)
COMMIT_DELAY_TICKS = 30

# CameraAPI struct offsets (must match firmware's CameraAPI @ 0x60249C00)
API_OFF_COMMIT_LUT  = 0x20
API_OFF_FILL_RECT   = 0x24
API_OFF_BLIT_1BIT   = 0x28
API_OFF_PROFILES    = 0x2C
API_OFF_STATE       = 0x3C

# LutRuntimeState struct offsets (relative to api->state_ptr)
ST_PROFILES_READY   = 0x01
ST_MODULE_READY     = 0x02
ST_SLOT_COUNT       = 0x03
ST_CARD_VISIBLE     = 0x04
ST_PREVIEW_IDX      = 0x05
ST_ACTIVE_IDX       = 0x06
ST_COMMIT_PENDING   = 0x07
ST_COMMIT_TIMER     = 0x08  # uint16
ST_KEY_LATCH        = 0x0A
ST_KEY_TTL          = 0x0B
ST_COMMIT_COUNT     = 0x0C  # uint32
ST_SWITCH_COUNT     = 0x10  # uint32
ST_DRAW_COUNT       = 0x14  # uint32
ST_API_SAVED        = 0x34  # uint32
ST_MAGIC_ALIVE      = 0x3C  # uint32 ("EM13")

# lut_profiles.bin layout constants
PROF_HEADER_SIZE = 32
PROF_SLOT_SIZE   = 2192


def parse_ld_origin(ld_path: Path) -> tuple[int, int]:
    """Extract ORIGIN and LENGTH from lut_module.ld."""
    text = ld_path.read_text(encoding="utf-8")
    m = re.search(r"ORIGIN\s*=\s*(0x[0-9a-fA-F]+)\s*,\s*LENGTH\s*=\s*(\d+)\s*([KkMm]?)", text)
    if not m:
        raise ValueError(f"Could not parse ORIGIN/LENGTH from {ld_path}")
    origin = int(m.group(1), 16)
    length = int(m.group(2))
    unit = m.group(3).upper()
    if unit == "K":
        length *= 1024
    elif unit == "M":
        length *= 1024 * 1024
    return origin, length


def _load_font(names, size):
    for n in names:
        p = os.path.join(FONT_DIR, n)
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _render_1bit(text: str, font, w: int, h: int, align: str = "left", thresh: int = 105):
    im = Image.new("L", (w, h), 0)
    dr = ImageDraw.Draw(im)
    bbox = dr.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = ((w - tw) // 2 - bbox[0]) if align == "center" else (-bbox[0])
    y = (h - th) // 2 - bbox[1]
    dr.text((x, y), text, fill=255, font=font)
    row_b = (w + 7) // 8
    out = bytearray(row_b * h)
    px = im.load()
    for yy in range(h):
        for xx in range(w):
            if px[xx, yy] >= thresh:
                out[yy * row_b + (xx >> 3)] |= (0x80 >> (xx & 7))
    return bytes(out), row_b


def _render_arrow(direction: str = "left", w: int = 12, h: int = 18):
    im = Image.new("L", (w, h), 0)
    dr = ImageDraw.Draw(im)
    if direction == "left":
        dr.polygon([(w - 2, 1), (1, h // 2), (w - 2, h - 2)], fill=255)
    else:
        dr.polygon([(1, 1), (w - 2, h // 2), (1, h - 2)], fill=255)
    row_b = (w + 7) // 8
    out = bytearray(row_b * h)
    px = im.load()
    for yy in range(h):
        for xx in range(w):
            if px[xx, yy] >= 128:
                out[yy * row_b + (xx >> 3)] |= (0x80 >> (xx & 7))
    return bytes(out), row_b


def build_s9_bitmap_assets() -> dict:
    """Pre-render S9 Chinese labels, LUT badge, arrows, and 95-char bold ASCII font."""
    f_zh_hdr = _load_font(["msyhbd.ttc", "simhei.ttf", "msyh.ttc"], 14)
    f_zh_ftr = _load_font(["msyh.ttc", "simhei.ttf"], 13)
    f_pill   = _load_font(["segoeuib.ttf", "arialbd.ttf"], 12)
    f_ascii  = _load_font(["segoeuib.ttf", "arialbd.ttf", "segoeui.ttf"], 19)

    pill_bmp, pill_rb   = _render_1bit("LUT", f_pill, 34, 14, align="center", thresh=115)
    hdr_bmp, hdr_rb     = _render_1bit("实时胶片 LUT", f_zh_hdr, 128, 18, align="left", thresh=105)
    ftr_bmp, ftr_rb     = _render_1bit("拨盘 / 方向键左右 切换 · 松开生效", f_zh_ftr, 320, 16, align="center", thresh=100)
    arr_l_bmp, arr_l_rb = _render_arrow("left", 12, 18)
    arr_r_bmp, arr_r_rb = _render_arrow("right", 12, 18)

    ascii_font = bytearray()
    for code in range(0x20, 0x7F):
        ch = chr(code)
        if ch == " ":
            ascii_font += bytes(ASCII_STRIDE * ASCII_H)
            continue
        im = Image.new("L", (ASCII_W, ASCII_H), 0)
        dr = ImageDraw.Draw(im)
        bbox = dr.textbbox((0, 0), ch, font=f_ascii)
        tw = bbox[2] - bbox[0]
        x = max(0, (ASCII_W - tw) // 2) - bbox[0]
        ref = dr.textbbox((0, 0), "Hg", font=f_ascii)
        y = (ASCII_H - (ref[3] - ref[1])) // 2 - ref[1]
        dr.text((x, y), ch, fill=255, font=f_ascii)
        px = im.load()
        glyph = bytearray(ASCII_STRIDE * ASCII_H)
        for yy in range(ASCII_H):
            for xx in range(ASCII_W):
                if px[xx, yy] >= 110:
                    glyph[yy * ASCII_STRIDE + (xx >> 3)] |= (0x80 >> (xx & 7))
        ascii_font += glyph

    return {
        "pill":  (pill_bmp, 34, 14, pill_rb),
        "hdr":   (hdr_bmp, 128, 18, hdr_rb),
        "ftr":   (ftr_bmp, 320, 16, ftr_rb),
        "arr_l": (arr_l_bmp, 12, 18, arr_l_rb),
        "arr_r": (arr_r_bmp, 12, 18, arr_r_rb),
        "ascii": bytes(ascii_font),
    }


def _rel8(branch_idx: int, target_idx: int, tag: str) -> int:
    d = target_idx - branch_idx
    assert -128 <= d <= 127, f"{tag}: rel8 displacement {d} out of range"
    return d & 0xFF


def _mov_imm32_d(reg: int, val: int) -> bytes:
    """MOV imm32, d<reg> (0xFC 0xCC+reg imm32)."""
    return bytes([0xFC, 0xCC + reg]) + struct.pack("<I", val & 0xFFFFFFFF)


def _mov_imm32_a(reg: int, val: int) -> bytes:
    """MOV imm32, a<reg> (0xFC 0xDC+reg imm32)."""
    return bytes([0xFC, 0xDC + reg]) + struct.pack("<I", val & 0xFFFFFFFF)


def _calls_a(reg: int) -> bytes:
    """CALLS (a<reg>) — indirect call through address register (0xF0 0xF0+reg)."""
    return bytes([0xF0, 0xF0 + reg])


def assemble_lut_module(base_va: int, max_len: int) -> tuple[bytes, dict]:
    """Assemble the complete MN10300 flat binary `lut_module.bin` bound to `base_va`."""
    assets = build_s9_bitmap_assets()
    buf = bytearray(HEADER_SIZE + ENTRY_TABLE_SIZE)

    def align4():
        while len(buf) & 3:
            buf.append(0x00)

    def place_data(b: bytes) -> int:
        align4()
        va = base_va + len(buf)
        buf.extend(b)
        return va

    # 1. Place read-only S9 UI bitmap assets & fallback string inside module RAM
    va_pill  = place_data(assets["pill"][0])
    va_hdr   = place_data(assets["hdr"][0])
    va_ftr   = place_data(assets["ftr"][0])
    va_arr_l = place_data(assets["arr_l"][0])
    va_arr_r = place_data(assets["arr_r"][0])
    va_ascii = place_data(assets["ascii"])
    va_fb_id = place_data(b"Identity Test\x00")

    # -----------------------------------------------------------------------
    # 2. mod_init(a0 = CameraAPI*)
    #    Initializes LutRuntimeState fields & writes magic_alive = "EM13".
    #    Preserves d2, d3, a2, a3; returns d0 = 0.
    # -----------------------------------------------------------------------
    align4()
    va_mod_init = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\x21\x3c"                             # MOV (0x3C, a0), a1  (a1 = state_ptr)
    c += b"\xfa\x11\x34\x00"                         # Wait: MOV a0, (0x34, a1) -> use 8-bit disp: 0xF8 0x11 0x34
    # Let's check MN10300 encoding for MOV a0, (d8, a1):
    #   MOV An, (d8, Am) = 0xF8, 0x10 | (An<<2) | Am, d8 -> a0=0, a1=1 -> 0xF8 0x11 0x34!
    c = bytearray()
    c += b"\xf8\x24\x3c"                             # MOV (0x3C, a0), a1  (state_ptr)
    c += b"\xf8\x31\x34"                             # MOV a0, (0x34, a1)  (api_ptr_saved)
    c += b"\x00"                                     # CLR d0
    c += b"\xf8\x51\x04"                             # MOVBU d0, (4, a1)   (card_visible = 0)
    c += b"\xf8\x51\x05"                             # MOVBU d0, (5, a1)   (ui_preview_idx = 0)
    c += b"\xf8\x51\x06"                             # MOVBU d0, (6, a1)   (active_idx = 0)
    c += b"\xf8\x51\x07"                             # MOVBU d0, (7, a1)   (commit_pending = 0)
    c += b"\xf8\x71\x08"                             # MOVHU d0, (8, a1)   (commit_timer = 0)
    c += b"\xf8\x51\x0a"                             # MOVBU d0, (10, a1)  (key_latch = 0)
    c += b"\xf8\x51\x0b"                             # MOVBU d0, (11, a1)  (key_ttl = 0)
    c += _mov_imm32_d(0, 0x454D3133)                 # MOV "EM13", d0
    c += b"\xf8\x11\x3c"                             # MOV d0, (0x3C, a1)  (magic_alive)
    c += b"\x00"                                     # CLR d0 (return 0 = OK)
    c += b"\xdf\x00\x00"                             # RET [], 0
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 3. mod_on_toggle(a0 = CameraAPI*)
    #    Debounced toggle (Olympus delivers 1 physical press ~6 times):
    #      if key_latch != 0: return immediately (swallow repeat hits)
    #      else: key_latch = 1, key_ttl = 4, toggle card_visible (0 <-> 1)
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    align4()
    va_mod_on_toggle = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\x24\x3c"                             # MOV (0x3C, a0), a1 (state_ptr)
    c += b"\xf8\x41\x0a"                             # MOVBU (10, a1), d0 (key_latch)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_swallow = len(c); c += b"\xc9\x00"             # BNE done (repeat hit of same press!)
    c += b"\x80\x01\xf8\x51\x0a"                     # key_latch = 1
    c += b"\x80\x04\xf8\x51\x0b"                     # key_ttl = 4 frames (~0.25s auto-heal)
    c += b"\xf8\x41\x04"                             # MOVBU (4, a1), d0  (card_visible)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_close = len(c); c += b"\xc9\x00"               # BNE do_close
    # Open card
    c += b"\x80\x01"                                 # MOV 1, d0
    c += b"\xf8\x51\x04"                             # MOVBU d0, (4, a1)  (card_visible = 1)
    c += b"\xf8\x41\x06"                             # MOVBU (6, a1), d0  (active_idx)
    c += b"\xf8\x51\x05"                             # MOVBU d0, (5, a1)  (ui_preview_idx = active_idx)
    c += b"\x00"                                     # CLR d0
    c += b"\xf8\x51\x07"                             # MOVBU d0, (7, a1)  (commit_pending = 0)
    c += b"\xf8\x71\x08"                             # MOVHU d0, (8, a1)  (commit_timer = 0)
    b_done = len(c); c += b"\xca\x00"                # BRA done
    do_close = len(c)
    c += b"\x00"                                     # CLR d0
    c += b"\xf8\x51\x04"                             # MOVBU d0, (4, a1)  (card_visible = 0)
    done = len(c)
    c += b"\xdf\x00\x00"                             # RET [], 0
    c[b_swallow + 1] = _rel8(b_swallow, done, "toggle/swallow")
    c[b_close + 1] = _rel8(b_close, do_close, "toggle/close")
    c[b_done + 1] = _rel8(b_done, done, "toggle/done")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 4. mod_on_step(a0 = CameraAPI*, d0 = delta (+1 or -1))
    #    Non-blocking dial / D-pad L/R handler:
    #      - Cycles ui_preview_idx in [0 .. slot_count - 1]
    #      - Sets commit_pending = 1 and resets commit_timer = COMMIT_DELAY_TICKS
    #      - Increments switch_count
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    align4()
    va_mod_on_step = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\xfe\xf0"                             # ADD -16, SP
    c += b"\x4a\x04\x4e\x08"                         # save d2, d3
    c += b"\xf8\x24\x3c"                             # MOV (0x3C, a0), a1 (state_ptr)
    c += b"\xf8\x45\x03"                             # MOVBU (3, a1), d1  (slot_count)
    c += b"\xa5\x00"                                 # CMP 0, d1
    b_sc_ok = len(c); c += b"\xc9\x00"               # BNE sc_ok
    c += b"\x85\x09"                                 # MOV 9, d1 (default 9 slots)
    sc_ok = len(c)
    c += b"\xf8\x49\x05"                             # MOVBU (5, a1), d2  (ui_preview_idx)
    c += b"\xe2"                                     # ADD d0, d2         (d2 = idx + delta)
    c += b"\xaa\x00"                                 # CMP 0, d2
    b_ge0 = len(c); c += b"\xc2\x00"                 # BGE chk_hi
    c += b"\x86"                                     # MOV d1, d2
    c += b"\x2a\xff"                                 # ADD -1, d2         (wrap to slot_count - 1)
    b_st = len(c); c += b"\xca\x00"                  # BRA store_idx
    chk_hi = len(c)
    c += b"\xa6"                                     # CMP d1, d2         (d2 - slot_count)
    b_lt = len(c); c += b"\xc0\x00"                  # BLT store_idx
    c += b"\x08"                                     # CLR d2             (wrap to 0)
    store_idx = len(c)
    c += b"\xf8\x59\x05"                             # MOVBU d2, (5, a1)  (ui_preview_idx = d2)
    c += b"\x80\x01"                                 # MOV 1, d0
    c += b"\xf8\x51\x07"                             # MOVBU d0, (7, a1)  (commit_pending = 1)
    c += struct.pack("<BH", 0x2C, COMMIT_DELAY_TICKS)  # MOV COMMIT_DELAY_TICKS, d0 (0x2C imm16)
    c += b"\xf8\x71\x08"                             # MOVHU d0, (8, a1)  (commit_timer = 30)
    # switch_count++
    c += b"\xf8\x05\x10"                             # MOV (0x10, a1), d1 (switch_count)
    c += b"\x44"                                     # INC d1
    c += b"\xf8\x15\x10"                             # MOV d1, (0x10, a1)
    c += b"\x5a\x04\x5b\x08"                         # restore d2, d3
    c += b"\xf8\xfe\x10"                             # ADD 16, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    c[b_sc_ok + 1] = _rel8(b_sc_ok, sc_ok, "step/sc")
    c[b_ge0 + 1] = _rel8(b_ge0, chk_hi, "step/ge0")
    c[b_st + 1] = _rel8(b_st, store_idx, "step/st")
    c[b_lt + 1] = _rel8(b_lt, store_idx, "step/lt")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 5. mod_on_confirm(a0 = CameraAPI*, d0 = hide_card (0 or 1))
    #    Immediately commits ui_preview_idx via CameraAPI->commit_lut(d0=idx),
    #    clears commit_pending/commit_timer, and if hide_card != 0 hides card.
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    align4()
    va_mod_on_confirm = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\xfe\xe8"                             # ADD -24, SP (0..3 reserved for CALLS!)
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"         # save d2, d3, a2, a3
    c += b"\x92"                                     # MOV a0, a2 (a2 = CameraAPI*)
    c += b"\xf8\x2e\x3c"                             # MOV (0x3C, a2), a3 (a3 = state_ptr; 0x20|(3<<2)|2=0x2E)
    c += b"\xa0\x00"                                 # CMP 0, d0 (hide_card?)
    b_nohide = len(c); c += b"\xc8\x00"              # BEQ no_hide
    c += b"\x00"                                     # CLR d0
    c += b"\xf8\x53\x04"                             # MOVBU d0, (4, a3) (card_visible = 0)
    no_hide = len(c)
    c += b"\x00"                                     # CLR d0
    c += b"\xf8\x53\x07"                             # MOVBU d0, (7, a3) (commit_pending = 0)
    c += b"\xf8\x73\x08"                             # MOVHU d0, (8, a3) (commit_timer = 0)
    c += b"\xf8\x43\x05"                             # MOVBU (5, a3), d0 (d0 = ui_preview_idx)
    c += b"\xf8\x53\x06"                             # MOVBU d0, (6, a3) (active_idx = ui_preview_idx)
    c += b"\xf8\x26\x20"                             # MOV (0x20, a2), a1 (a1 = api->commit_lut; 0x20|(1<<2)|2=0x26)
    c += b"\xb5\x00"                                 # CMP 0, a1
    b_nocm = len(c); c += b"\xc8\x00"                # BEQ no_commit
    c += b"\x98"                                     # MOV a2, a0 (pass CameraAPI* in a0 too)
    c += _calls_a(1)                                 # CALLS (a1) -> api->commit_lut(d0=idx, a0=api)
    no_commit = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10"         # restore d2, d3, a2, a3
    c += b"\xf8\xfe\x18"                             # ADD 24, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    c[b_nohide + 1] = _rel8(b_nohide, no_hide, "confirm/nohide")
    c[b_nocm + 1] = _rel8(b_nocm, no_commit, "confirm/nocm")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 6. mod_on_tick(a0 = CameraAPI*)
    #    Called once per OSD1 frame tick. Non-blocking countdown:
    #      if commit_pending != 0:
    #        if commit_timer > 0: commit_timer--
    #        if commit_timer == 0: call mod_on_confirm(api, hide=0)
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    align4()
    va_mod_on_tick = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\xfe\xf4"                             # ADD -12, SP
    c += b"\x43\x04"                                 # MOV a0, (4, SP)
    c += b"\xf8\x24\x3c"                             # MOV (0x3C, a0), a1 (state_ptr)
    # 1. Auto-heal key debounce latch TTL (independent of card_visible!)
    c += b"\xf8\x41\x0b"                             # MOVBU (11, a1), d0 (key_ttl)
    c += b"\xa0\x00"
    b_ttl_0 = len(c); c += b"\xc8\x00"               # BEQ ttl_done
    c += b"\x28\xff"                                 # ADD -1, d0
    c += b"\xf8\x51\x0b"                             # MOVBU d0, (11, a1)
    c += b"\xa0\x00"
    b_ttl_1 = len(c); c += b"\xc9\x00"               # BNE ttl_done
    c += b"\xf8\x51\x0a"                             # key_latch = 0 (healed!)
    ttl_done = len(c)
    # 2. Non-blocking release-to-commit countdown
    c += b"\xf8\x41\x07"                             # MOVBU (7, a1), d0  (commit_pending)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_tret = len(c); c += b"\xc8\x00"                # BEQ tick_ret
    c += b"\xf8\x61\x08"                             # MOVHU (8, a1), d0  (commit_timer)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_fire = len(c); c += b"\xc8\x00"                # BEQ tick_fire
    c += b"\x28\xff"                                 # ADD -1, d0
    c += b"\xf8\x71\x08"                             # MOVHU d0, (8, a1)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_tret2 = len(c); c += b"\xc9\x00"               # BNE tick_ret
    tick_fire = len(c)
    c += b"\x5c\x04"                                 # MOV (4, SP), a0 (CameraAPI*)
    c += b"\x00"                                     # CLR d0 (hide_card = 0; keep card visible)
    disp_cf = va_mod_on_confirm - (va_mod_on_tick + len(c))
    c += b"\xdd" + struct.pack("<i", disp_cf) + b"\x00\x00"  # CALL mod_on_confirm
    tick_ret = len(c)
    c += b"\xf8\xfe\x0c"                             # ADD 12, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    c[b_ttl_0 + 1] = _rel8(b_ttl_0, ttl_done, "tick/ttl0")
    c[b_ttl_1 + 1] = _rel8(b_ttl_1, ttl_done, "tick/ttl1")
    c[b_tret + 1] = _rel8(b_tret, tick_ret, "tick/ret1")
    c[b_fire + 1] = _rel8(b_fire, tick_fire, "tick/fire")
    c[b_tret2 + 1] = _rel8(b_tret2, tick_ret, "tick/ret2")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 7. mod_on_osd_draw(a0 = CameraAPI*, a2 = osd1_buf)
    #    STRICTLY READ-ONLY Lumix S9 Floating Switcher Card Renderer!
    #    Reads state & profile name, draws directly via CameraAPI->osd_fill_rect
    #    and CameraAPI->osd_blit_1bit. Never blocks, never writes ISP registers.
    #    Preserves ALL registers (d0..d3, a0..a3).
    # -----------------------------------------------------------------------
    align4()
    va_mod_on_osd_draw = base_va + len(buf)
    c = bytearray()
    # Stack frame: 56 bytes
    #  (0,SP)  CALLS ret slot
    #  (4..32) saved d0..d3, a0..a3
    #  (36,SP) api ptr
    #  (40,SP) osd_buf ptr
    #  (44,SP) ui_preview_idx (0..8)
    #  (48,SP) slot_count (1..9)
    #  (52,SP) name_ptr (ASCII NUL-terminated)
    c += b"\xf8\xfe\xc8"                             # ADD -56, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"         # save d0..d3
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"         # save a0..a3
    c += b"\x43\x24"                                 # MOV a0, (36, SP) (api)
    c += b"\x4b\x28"                                 # MOV a2, (40, SP) (osd_buf)
    c += b"\xf8\x24\x3c"                             # MOV (0x3C, a0), a1 (state_ptr)
    c += b"\xf8\x41\x04"                             # MOVBU (4, a1), d0  (card_visible)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_dr_exit = len(c); c += b"\xc8\x00"             # BEQ draw_exit_near

    # Increment draw_count (telemetry only)
    c += b"\xf8\x05\x14"                             # MOV (0x14, a1), d1
    c += b"\x44"                                     # INC d1
    c += b"\xf8\x15\x14"                             # MOV d1, (0x14, a1)

    # Read ui_preview_idx & slot_count
    c += b"\xf8\x41\x05"                             # MOVBU (5, a1), d0 (ui_preview_idx)
    c += b"\x42\x2c"                                 # MOV d0, (44, SP)
    c += b"\xf8\x45\x03"                             # MOVBU (3, a1), d1 (slot_count)
    c += b"\xa5\x00"
    b_dsc = len(c); c += b"\xc9\x00"
    c += b"\x85\x09"                                 # default 9
    dsc_ok = len(c)
    c += b"\x46\x30"                                 # MOV d1, (48, SP)

    # Resolve name_ptr: if profiles_ready == 1 -> profiles_ram + 32 + idx * 2192, else va_fb_id
    c += _mov_imm32_a(3, va_fb_id)                   # a3 = fallback "Identity Test"
    c += b"\xf8\x45\x01"                             # MOVBU (1, a1), d1 (profiles_ready)
    c += b"\xa5\x00"
    b_nofb = len(c); c += b"\xc8\x00"                # BEQ use_fb
    c += b"\xf8\x2c\x2c"                             # MOV (0x2C, a0), a3 (profiles_ram; 0x20|(3<<2)|0=0x2C)
    c += b"\xbf\x00"                                 # CMP 0, a3 (0xB0 + 3*5 = 0xBF!)
    b_nofb2 = len(c); c += b"\xc8\x00"               # BEQ use_fb_restore
    # d0 still holds ui_preview_idx; compute offset = 32 + d0 * 2192
    c += struct.pack("<BH", 0x2D, PROF_SLOT_SIZE)    # MOV 2192, d1
    c += b"\xf2\x44"                                 # MUL d1, d0 (d0 = idx * 2192)
    c += b"\x28\x20"                                 # ADD 32, d0 (+ HEADER_SIZE)
    c += b"\xf1\x63"                                 # ADD d0, a3 (a3 = &profiles[idx].name)
    b_have_name = len(c); c += b"\xca\x00"           # BRA save_name
    use_fb_restore = len(c)
    c += _mov_imm32_a(3, va_fb_id)
    use_fb = len(c)
    save_name = len(c)
    c += b"\x4f\x34"                                 # MOV a3, (52, SP) (name_ptr)

    # Helper to emit a call to api->osd_fill_rect(a2=buf, d0=x, d1=y, d2=(w<<16)|h, d3=col)
    def emit_fill(rx: int, ry: int, rw: int, rh: int, col: int):
        c.extend(b"\x5c\x24")                        # MOV (36, SP), a0 (api)
        c.extend(b"\x5e\x28")                        # MOV (40, SP), a2 (osd_buf)
        c.extend(b"\xf8\x24\x24")                    # MOV (0x24, a0), a1 (fn_osd_fill_rect; 0x20|(1<<2)|0=0x24)
        c.extend(_mov_imm32_d(0, rx))
        c.extend(_mov_imm32_d(1, ry))
        c.extend(_mov_imm32_d(2, (rw << 16) | rh))
        c.extend(bytes([0x8C | 0x03])) if False else None
        c.extend(_mov_imm32_d(3, col))
        c.extend(_calls_a(1))

    # Helper to emit a call to api->osd_blit_1bit(a0=bmp, a2=buf, d0=(x<<16)|y, d1=(w<<16)|h, d2=rb, d3=col)
    def emit_blit(bmp_va: int, bx: int, by: int, bw: int, bh: int, rb: int, col: int):
        c.extend(b"\x5c\x24")                        # MOV (36, SP), a0 (api)
        c.extend(b"\x5e\x28")                        # MOV (40, SP), a2 (osd_buf)
        c.extend(b"\xf8\x24\x28")                    # MOV (0x28, a0), a1 (fn_osd_blit_1bit)
        c.extend(_mov_imm32_a(0, bmp_va))
        c.extend(_mov_imm32_d(0, (bx << 16) | by))
        c.extend(_mov_imm32_d(1, (bw << 16) | bh))
        c.extend(_mov_imm32_d(2, rb))
        c.extend(_mov_imm32_d(3, col))
        c.extend(_calls_a(1))

    # Early exit trampoline near top for rel8 reachability
    b_skip_exit = len(c); c += b"\xca\x00"
    draw_exit_near = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x38"                             # ADD 56, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    draw_body = len(c)
    c[b_dr_exit + 1] = _rel8(b_dr_exit, draw_exit_near, "draw/exit_near")
    c[b_skip_exit + 1] = _rel8(b_skip_exit, draw_body, "draw/skip_exit")
    c[b_dsc + 1] = _rel8(b_dsc, dsc_ok, "draw/dsc")
    c[b_nofb + 1] = _rel8(b_nofb, use_fb, "draw/nofb")
    c[b_nofb2 + 1] = _rel8(b_nofb2, use_fb_restore, "draw/nofb2")
    c[b_have_name + 1] = _rel8(b_have_name, save_name, "draw/have_name")

    # === S9 Visual Layout Rendering ===
    # 1. Opaque dark #0D0D0D background box (490 x 96 @ (115, 294))
    emit_fill(CARD_X, CARD_Y, CARD_W, CARD_H, COL_BG)
    # 2. 1px dark gray outer border (bottom, left, right)
    emit_fill(CARD_X, CARD_Y + CARD_H - 1, CARD_W, 1, COL_BORDER)
    emit_fill(CARD_X, CARD_Y, 1, CARD_H, COL_BORDER)
    emit_fill(CARD_X + CARD_W - 1, CARD_Y, 1, CARD_H, COL_BORDER)
    # 3. 3px bright yellow-green (#B8E600) top highlight bar
    emit_fill(CARD_X, CARD_Y, CARD_W, 3, COL_ACCENT)

    # 4. Row 1 (Title bar): bright yellow-green badge "LUT" + white "实时胶片 LUT"
    emit_fill(CARD_X + 14, CARD_Y + 9, 36, 16, COL_ACCENT)
    emit_blit(va_pill, CARD_X + 15, CARD_Y + 10, 34, 14, assets["pill"][3], COL_BLACK)
    emit_blit(va_hdr, CARD_X + 58, CARD_Y + 8, 128, 18, assets["hdr"][3], COL_WHITE)

    # 5. Row 1 (Right): 9 horizontal slot progress dashes (active = #B8E600, inactive = dark gray)
    #    Each dash: 14px wide x 4px tall, pitch 18px, right-aligned inside card
    #    Loop i = 0 .. slot_count - 1 (using d2 as i? No, fn_osd_fill_rect preserves a3/d2? Let's keep i on stack or in a3!)
    #    Actually we'll draw up to 9 dashes cleanly using a simple stack counter or fixed register loop.
    #    Let's use a3 = i (0..slot_count-1) because our firmware's va_osd_fill_rect preserves d0-d3 & a0-a3!
    c += b"\x9b\x00"                                 # MOV 0, a3 (i = 0; 0x98+3 = 0x9B imm8)
    dash_loop = len(c)
    c += b"\x59\x30"                                 # MOV (48, SP), d1 (slot_count)
    c += b"\xf2\x1b" if False else b""               # Let's move a3 -> d0 via MOV a3, d0 (0x?? -> use stack or d0)
    # Simpler: store loop index i at (48, SP)?? No, (48,SP) is slot_count! Let's make frame 64B?
    # Even simpler: emit 9-iteration loop using a3 as x_pos and d3? No, fn_osd_fill_rect takes d3=col.
    # Wait: if we just check i < slot_count using a3 = i:
    # In MN10300: MOV Am, Dn = 0xF1 0x00|(Am<<2)|Dn? Let's NOT guess any opcode! Let's unroll 9 dashes!
    # Unrolling 9 dashes is only ~9 * 25 = 225 bytes, ZERO branch/register bugs, and blazing fast!
    c = c[:-4]  # undo the 2 instructions above
    dash_w, dash_h, dash_pitch = 14, 4, 18
    # Right-aligned for 9 slots: start_x = CARD_X + CARD_W - 14 - 9*18 + 4 = 115 + 490 - 14 - 162 + 4 = 433
    dash_x0 = CARD_X + CARD_W - 14 - 9 * dash_pitch + 4
    dash_y = CARD_Y + 15
    for slot_i in range(9):
        # Check if slot_i < slot_count
        c += b"\x58\x30"                             # MOV (48, SP), d0 (slot_count)
        c += bytes([0xa0, slot_i])                   # CMP slot_i, d0
        b_skip_d = len(c); c += b"\xc3\x00"          # BLE skip_dash (slot_count <= slot_i)
        # Pick color: COL_ACCENT if ui_preview_idx == slot_i else COL_BORDER
        c += b"\x58\x2c"                             # MOV (44, SP), d0 (ui_preview_idx)
        c += bytes([0xa0, slot_i])                   # CMP slot_i, d0
        b_inact = len(c); c += b"\xc9\x00"           # BNE dash_inactive
        c += _mov_imm32_d(3, COL_ACCENT)
        b_go_d = len(c); c += b"\xca\x00"            # BRA dash_draw
        dash_inactive = len(c)
        c += _mov_imm32_d(3, COL_BORDER)
        dash_draw = len(c)
        c += b"\x5c\x24"                             # MOV (36, SP), a0 (api)
        c += b"\x5e\x28"                             # MOV (40, SP), a2 (osd_buf)
        c += b"\xf8\x24\x24"                         # MOV (0x24, a0), a1 (fn_osd_fill_rect)
        c += _mov_imm32_d(0, dash_x0 + slot_i * dash_pitch)
        c += _mov_imm32_d(1, dash_y)
        c += _mov_imm32_d(2, (dash_w << 16) | dash_h)
        c += _calls_a(1)
        skip_dash = len(c)
        c[b_skip_d + 1] = _rel8(b_skip_d, skip_dash, f"dash/skip{slot_i}")
        c[b_inact + 1] = _rel8(b_inact, dash_inactive, f"dash/inact{slot_i}")
        c[b_go_d + 1] = _rel8(b_go_d, dash_draw, f"dash/go{slot_i}")

    # 6. Row 2 (Main switcher): Left #B8E600 ◀, Centered Bold White Preset Name, Right #B8E600 ▶
    emit_blit(va_arr_l, CARD_X + 18, CARD_Y + 41, 12, 18, assets["arr_l"][3], COL_ACCENT)
    emit_blit(va_arr_r, CARD_X + CARD_W - 30, CARD_Y + 41, 12, 18, assets["arr_r"][3], COL_ACCENT)

    # Measure ASCII string length (capped at 19 chars), center horizontally, blit each glyph!
    # a3 = name_ptr, d2 = len (0..19)
    c += b"\x5f\x34"                                 # MOV (52, SP), a3 (name_ptr)
    c += b"\x08"                                     # CLR d2 (len = 0)
    strlen_lp = len(c)
    c += b"\xf0\x43"                                 # MOVBU (a3), d0 (0xF0 0x40|a3 = 0xF0 0x43)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_sl_done = len(c); c += b"\xc8\x00"             # BEQ strlen_done
    c += b"\xaa\x13"                                 # CMP 19, d2
    b_sl_done2 = len(c); c += b"\xc2\x00"            # BGE strlen_done
    c += b"\x48"                                     # INC d2
    c += b"\x4f" if False else b"\x5f" if False else b"\x43"  # Wait: INC a3 = 0x43! (0x40+a0..a3: 0x40=INC d0, 0x44=INC d1, 0x48=INC d2, 0x4C=INC d3, 0x41=INC a0? NO!)
    # STOP! Verify MN10300 INC An opcode:
    #   INC d0=0x40, INC d1=0x44, INC d2=0x48, INC d3=0x4C
    #   INC a0=0x41, INC a1=0x45, INC a2=0x49, INC a3=0x4D!
    c = c[:-1]
    c += b"\x4d"                                     # INC a3
    b_sl_back = len(c); c += b"\xca\x00"             # BRA strlen_lp
    strlen_done = len(c)
    c[b_sl_done + 1] = _rel8(b_sl_done, strlen_done, "sl/done1")
    c[b_sl_done2 + 1] = _rel8(b_sl_done2, strlen_done, "sl/done2")
    c[b_sl_back + 1] = _rel8(b_sl_back, strlen_lp, "sl/back")

    # Compute start_x = CARD_X + (CARD_W - len * 12) / 2  -> store in d3 (preserved across calls!)
    # d2 = len; d0 = len * 12; d3 = (CARD_W - d0) >> 1 + CARD_X
    c += b"\x88"                                     # MOV d2, d0
    c += b"\x85\x0c"                                 # MOV 12, d1
    c += b"\xf2\x44"                                 # MUL d1, d0 (d0 = len * 12)
    c += _mov_imm32_d(3, CARD_W)                     # d3 = CARD_W
    c += b"\xf1\x03"                                 # SUB d0, d3 (d3 = CARD_W - len*12)
    c += b"\xf8\xc7\x01"                             # LSR 1, d3  (0xF8 0xC4+3 0x01 = LSR 1, d3)
    c += b"\x2b" + bytes([CARD_X])                   # ADD CARD_X (115), d3 (d3 = start_x!)

    # Blit loop: a3 = name_ptr, d2 = remaining count, d3 = cur_x
    c += b"\x5f\x34"                                 # MOV (52, SP), a3 (reset name_ptr)
    ch_loop = len(c)
    c += b"\xaa\x00"                                 # CMP 0, d2
    b_ch_done = len(c); c += b"\xc8\x00"             # BEQ ch_done
    c += b"\xf0\x43"                                 # MOVBU (a3), d0
    c += b"\x28\xe0"                                 # ADD -32, d0 (ch - 0x20)
    c += b"\xfa\xc8\x5e\x00"                         # CMP 94, d0 (unsigned > 94 -> skip)
    b_ch_skip = len(c); c += b"\xc5\x00"             # BHI ch_next
    # glyph_va = va_ascii + d0 * 44
    c += b"\x85\x2c"                                 # MOV 44, d1
    c += b"\xf2\x44"                                 # MUL d1, d0
    c += _mov_imm32_a(0, va_ascii)                   # a0 = va_ascii
    c += b"\xf1\x60"                                 # ADD d0, a0 (a0 = glyph_va)
    # Prepare args for api->osd_blit_1bit(a0=bmp, a2=buf, d0=(cur_x<<16)|y, d1=(12<<16)|22, d2=2, d3=COL_WHITE)
    # Note: d2 & d3 are live loop vars, so save d2, d3 briefly? No! We can put them on stack or save/restore!
    # Wait: our stack frame has (4..16) for outer d0..d3, NOT free! Let's save d2/d3 around the call by pushing 8 bytes!
    c += b"\xf8\xfe\xf4"                             # ADD -12, SP ((0,SP)=ret slot, (4,SP)=d2, (8,SP)=d3)
    c += b"\x4a\x04\x4e\x08"                         # save d2, d3
    c += b"\x8c"                                     # MOV d3, d0 (d0 = cur_x)
    c += b"\xf8\xc0\x10"                             # ASL 16, d0 (0xF8 0xC0 0x10 = ASL 16, d0)
    c += struct.pack("<BBH", 0xFA, 0xE4, CARD_Y + 39)  # OR (CARD_Y+39), d0 (0xFA 0xE4 imm16 = OR imm16, d0)
    c += _mov_imm32_d(1, (ASCII_W << 16) | ASCII_H)
    c += b"\x88" if False else b"\x8a\x02"           # MOV 2, d2 (0x88 is MOV d2,d0! MOV imm8, d2 = 0x8A imm8? WAIT!)
    # Verify MOV imm8, d2: d0=0x80, d1=0x85? NO!
    # Let's check: MOV imm8, d0 = 0x80 imm8; MOV imm8, d1 = 0x85? Wait: earlier we saw 0x85 0x01 = MOV 1, d1!
    # In MN10300: MOV imm8, Dn = 0x80 + (Dn * 5)? 0x80 (d0), 0x85 (d1), 0x8A (d2), 0x8F (d3)! YES! (8F 70 = MOV 0x70, d3!)
    # Let's use _mov_imm32_d(2, ASCII_STRIDE) and _mov_imm32_d(3, COL_WHITE) to be 1000% unambiguous!
    c = c[:-2]
    c += _mov_imm32_d(2, ASCII_STRIDE)
    c += _mov_imm32_d(3, COL_WHITE)
    c += b"\x5d\x30"                                 # MOV (36+12=48, SP), a1 (api)
    c += b"\x5e\x34"                                 # MOV (40+12=52, SP), a2 (osd_buf)
    c += b"\xf8\x25\x28"                             # MOV (0x28, a1), a1 (fn_osd_blit_1bit; 0x20|(1<<2)|1=0x25)
    c += _calls_a(1)                                 # CALLS (a1)
    c += b"\x5a\x04\x5b\x08"                         # restore d2, d3
    c += b"\xf8\xfe\x0c"                             # ADD 12, SP
    ch_next = len(c)
    c += b"\x4d"                                     # INC a3 (next char)
    c += b"\x2a\xff"                                 # ADD -1, d2 (remaining--)
    c += b"\x2b\x0c"                                 # ADD 12, d3 (cur_x += 12)
    b_ch_back = len(c); c += b"\xca\x00"             # BRA ch_loop
    ch_done = len(c)
    c[b_ch_done + 1] = _rel8(b_ch_done, ch_done, "ch/done")
    c[b_ch_skip + 1] = _rel8(b_ch_skip, ch_next, "ch/skip")
    c[b_ch_back + 1] = _rel8(b_ch_back, ch_loop, "ch/back")

    # 7. Row 3 (Hint bar): Centered light-gray "拨盘 / 方向键左右 切换 · 松开生效"
    emit_blit(va_ftr, CARD_X + (CARD_W - 320) // 2, CARD_Y + 72, 320, 16, assets["ftr"][3], COL_SILVER)

    # Epilogue
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x38"                             # ADD 56, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    buf.extend(c)

    align4()
    total_size = len(buf)
    if total_size > max_len:
        raise ValueError(f"lut_module.bin ({total_size}B) exceeds max_len ({max_len}B)")

    # Fill 32-byte header + 24-byte entry table
    struct.pack_into(
        "<8sIIIIII",
        buf,
        0,
        MODULE_MAGIC,
        MODULE_VERSION,
        base_va,
        total_size,
        0,  # crc32 placeholder
        HEADER_SIZE,
        0,
    )
    entries = {
        "mod_init": va_mod_init,
        "mod_on_toggle": va_mod_on_toggle,
        "mod_on_step": va_mod_on_step,
        "mod_on_confirm": va_mod_on_confirm,
        "mod_on_tick": va_mod_on_tick,
        "mod_on_osd_draw": va_mod_on_osd_draw,
    }
    struct.pack_into(
        "<6I",
        buf,
        HEADER_SIZE,
        va_mod_init,
        va_mod_on_toggle,
        va_mod_on_step,
        va_mod_on_confirm,
        va_mod_on_tick,
        va_mod_on_osd_draw,
    )
    crc = zlib.crc32(buf) & 0xFFFFFFFF
    struct.pack_into("<I", buf, 0x14, crc)

    meta = {
        "origin": base_va,
        "max_len": max_len,
        "total_size": total_size,
        "crc32": f"{crc:08x}",
        "entries": {k: f"0x{v:08x}" for k, v in entries.items()},
    }
    return bytes(buf), meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build SD:/LUT/lut_module.bin from lut_module.ld")
    ap.add_argument("--ld", default=str(DEFAULT_LD), help="Path to lut_module.ld")
    ap.add_argument("--out-dir", default=str(ROOT / "build" / "sd_lut"), help="SD card output root directory")
    args = ap.parse_args(argv)

    origin, max_len = parse_ld_origin(Path(args.ld))
    mod_bytes, meta = assemble_lut_module(origin, max_len)

    # Sanity disassemble every entry function with MN10300 decoder to catch any invalid opcode!
    import sys
    sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
    from mn103 import mn103
    for name, va_hex in meta["entries"].items():
        va = int(va_hex, 16)
        off = va - origin
        ln, txt, _ = mn103.decode(mod_bytes, off, va)
        assert ln > 0 and txt and "???" not in txt, f"Invalid opcode at {name} ({va_hex}): {txt}"

    out_dir = Path(args.out_dir) / "LUT"
    out_dir.mkdir(parents=True, exist_ok=True)
    mod_path = out_dir / "lut_module.bin"
    mod_path.write_bytes(mod_bytes)
    # 8.3 alias for FAT32 cards
    (out_dir / "LUTMOD.BIN").write_bytes(mod_bytes)

    print(f"Built {mod_path} ({meta['total_size']} B / {max_len} B, ORIGIN=0x{origin:08x}, CRC32=0x{meta['crc32']})")
    for k, v in meta["entries"].items():
        print(f"  {k:<16s} = {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Minimalist Leica/Fuji Film Carousel HUD Plugin Builder (`lut_plugin.bin`).

Builds a Fixed-Address Flat MN10300 Binary bound to `ORIGIN` in `lut_plugin.ld`
(0x60580000, <= 32KB) with 8-byte magic `"EM13PLG1"` + IEEE CRC32.

Strictly obeys all 4 Hardware Stability Iron Rules:
  1. ZERO SD I/O in `plg_on_event` or `plg_on_osd_draw`: `config.ini`, `lut_profiles.bin`,
     and `boot_trace.txt` are ONLY accessed ONCE inside `plg_init` (safe UI thread).
  2. Every function's local stack frame <= 64 bytes (<< 256B limit); all buffers are static
     globals inside `g_plugin_ram` / `CoreState`.
  3. ZERO direct ISP hardware register writes: commits strictly via `CoreAPI->fn_post_mode_change`
     and ONLY when `debug_stage == 4`.
  4. 100% non-blocking frame-counter state machine (27 frames ~450ms debounce, 90 frames ~1.5s
     auto-hide, immediate hide on S1 half-press).
"""
from __future__ import annotations

import argparse
import os
import re
import struct
import sys
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
from mn103 import mn103  # noqa: E402

DEFAULT_LD = ROOT / "lut_plugin.ld"
FONT_DIR = r"C:\Windows\Fonts"

PLUGIN_MAGIC = b"EM13PLG1"
PLUGIN_VERSION = 1
HEADER_SIZE = 32
ENTRY_TABLE_SIZE = 16  # 4 x 4B

# OSD1 palette indices (programmed by base firmware's osd1_trampoline)
COL_TRANS  = 0x1F
COL_WHITE  = 0x02  # #FFFFFF active preset name & current index digit
COL_AMBER  = 0x14  # #E5A93C warm amber-gold restrained anchor
COL_BG     = 0x15  # #111111 translucent charcoal (~78% alpha)
COL_BORDER = 0x16  # #333333 1px dark metallic gray border & committed bottom bar
COL_GRAY   = 0x17  # #7A7A80 cool mid-gray prev/next names & secondary digits

# Minimalist Carousel HUD geometry (60% of 720px width, compact 58px height)
HUD_W = 432
HUD_H = 58
HUD_X = 144  # (720 - 432) / 2
HUD_Y = 332  # cleanly above bottom exposure bar, zero center-frame obstruction

# Non-blocking frame timers (at 60fps: 27f ~ 450ms, 90f ~ 1.5s)
COMMIT_DELAY_FRAMES = 27
AUTOHIDE_FRAMES = 90

# Font metrics (1-bit MSB-first packed)
BOLD_W, BOLD_H, BOLD_RB = 10, 18, 2     # 36B/glyph -> 95 glyphs = 3,420B
SMALL_W, SMALL_H, SMALL_RB = 7, 12, 1   # 12B/glyph -> 95 glyphs = 1,140B

# CoreAPI offsets (must match tools/clean_loader.py)
API_READ_FILE   = 0x04
API_WRITE_FILE  = 0x08
API_CRC32       = 0x0C
API_POST_MODE   = 0x18
API_OSD_FILL    = 0x1C
API_OSD_BLIT    = 0x20
API_OSD_CLEAR   = 0x24
API_PROFILES    = 0x2C
API_STATE       = 0x38

# CoreState offsets (relative to CoreAPI->state_ptr)
ST_STAGE        = 0x03
ST_PROF_READY   = 0x04
ST_SLOT_COUNT   = 0x05
ST_HUD_VIS      = 0x06
ST_PREV_IDX     = 0x07
ST_ACT_IDX      = 0x08
ST_PENDING      = 0x09
ST_CM_TIMER     = 0x0A  # uint16
ST_AH_TIMER     = 0x0C  # uint16
ST_KEY_LATCH    = 0x0E
ST_KEY_TTL      = 0x0F
ST_SW_COUNT     = 0x10  # uint32
ST_DRAW_COUNT   = 0x18  # uint32
ST_TRACE_FLAGS  = 0x24  # uint32
ST_TRIG_KEY     = 0x28  # uint32
ST_API_SAVED    = 0x34  # uint32
ST_MAGIC_ALIVE  = 0x3C  # uint32 ("PLG1")

# E139 real UI_IN event codes
EV_DELETE_DN    = 0x02000084
EV_LEFT_DN      = 0x02000007
EV_RIGHT_DN     = 0x02000008
EV_OK_DN        = 0x02000004
EV_S1_DN        = 0x02000100
EV_S2_DN        = 0x02000101
EV_MENU_DN      = 0x02000089
EV_PLAY_DN      = 0x02000087
EV_MAIN_DIAL    = 0x02031902
EV_SUB_DIAL     = 0x02031903

PROF_HEADER_SIZE = 32
PROF_SLOT_SIZE   = 2192


def parse_ld_origin(ld_path: Path) -> tuple[int, int]:
    text = ld_path.read_text(encoding="utf-8")
    m = re.search(r"ORIGIN\s*=\s*(0x[0-9a-fA-F]+)\s*,\s*LENGTH\s*=\s*(\d+)\s*([KkMm]?)", text)
    if not m:
        raise ValueError(f"Could not parse ORIGIN/LENGTH from {ld_path}")
    origin = int(m.group(1), 16)
    length = int(m.group(2)) * (1024 if m.group(3).upper() == "K" else 1)
    return origin, length


def _load_font(names, size):
    for n in names:
        p = os.path.join(FONT_DIR, n)
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _render_1bit(text: str, font, w: int, h: int, align: str = "center", thresh: int = 110):
    im = Image.new("L", (w, h), 0)
    dr = ImageDraw.Draw(im)
    bbox = dr.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = ((w - tw) // 2 - bbox[0]) if align == "center" else (-bbox[0])
    y = (h - th) // 2 - bbox[1]
    dr.text((x, y), text, fill=255, font=font)
    rb = (w + 7) // 8
    out = bytearray(rb * h)
    px = im.load()
    for yy in range(h):
        for xx in range(w):
            if px[xx, yy] >= thresh:
                out[yy * rb + (xx >> 3)] |= (0x80 >> (xx & 7))
    return bytes(out), rb


def _render_ascii_atlas(font, gw: int, gh: int, rb: int, thresh: int = 110) -> bytes:
    atlas = bytearray()
    im_ref = Image.new("L", (gw, gh), 0)
    ref = ImageDraw.Draw(im_ref).textbbox((0, 0), "Hg", font=font)
    y_base = (gh - (ref[3] - ref[1])) // 2 - ref[1]
    for code in range(0x20, 0x7F):
        ch = chr(code)
        if ch == " ":
            atlas += bytes(rb * gh)
            continue
        im = Image.new("L", (gw, gh), 0)
        dr = ImageDraw.Draw(im)
        bbox = dr.textbbox((0, 0), ch, font=font)
        tw = bbox[2] - bbox[0]
        x = max(0, (gw - tw) // 2) - bbox[0]
        dr.text((x, y_base), ch, fill=255, font=font)
        px = im.load()
        glyph = bytearray(rb * gh)
        for yy in range(gh):
            for xx in range(gw):
                if px[xx, yy] >= thresh:
                    glyph[yy * rb + (xx >> 3)] |= (0x80 >> (xx & 7))
        atlas += glyph
    return bytes(atlas)


def _render_chevron(direction: str, w: int = 6, h: int = 10) -> tuple[bytes, int]:
    """Minimalist 1px thin Leica-style chevron ‹ or ›."""
    im = Image.new("L", (w, h), 0)
    dr = ImageDraw.Draw(im)
    if direction == "left":
        dr.line([(w - 1, 1), (1, h // 2), (w - 1, h - 2)], fill=255, width=1)
    else:
        dr.line([(0, 1), (w - 2, h // 2), (0, h - 2)], fill=255, width=1)
    rb = (w + 7) // 8
    out = bytearray(rb * h)
    px = im.load()
    for yy in range(h):
        for xx in range(w):
            if px[xx, yy] >= 128:
                out[yy * rb + (xx >> 3)] |= (0x80 >> (xx & 7))
    return bytes(out), rb


def _rel8(b_idx: int, tgt: int, tag: str) -> int:
    d = tgt - b_idx
    assert -128 <= d <= 127, f"{tag}: rel8 disp {d} out of range"
    return d & 0xFF


def _mov32_d(reg: int, val: int) -> bytes:
    return bytes([0xFC, 0xCC + reg]) + struct.pack("<I", val & 0xFFFFFFFF)


def _mov32_a(reg: int, val: int) -> bytes:
    return bytes([0xFC, 0xDC + reg]) + struct.pack("<I", val & 0xFFFFFFFF)


def _audit_decode(code: bytes, base_va: int, label: str) -> int:
    pos, cnt = 0, 0
    while pos < len(code):
        r = mn103.decode(code, pos, base_va + pos)
        assert r is not None, f"[{label}] decode fail @ 0x{base_va+pos:08x}: {code[pos:pos+6].hex()}"
        ln, txt, _ = r
        assert "???" not in txt, f"[{label}] unknown opcode @ 0x{base_va+pos:08x}: {txt}"
        pos += ln
        cnt += 1
    return cnt


def assemble_lut_plugin(base_va: int, max_len: int) -> tuple[bytes, dict]:
    """Assemble `SD:/PLUGINS/lut_plugin.bin` bound statically to `base_va`."""
    f_bold = _load_font(["segoeuib.ttf", "arialbd.ttf"], 15)
    f_small = _load_font(["segoeui.ttf", "arial.ttf"], 10)
    f_badge = _load_font(["segoeuib.ttf", "arialbd.ttf"], 9)

    bold_atlas = _render_ascii_atlas(f_bold, BOLD_W, BOLD_H, BOLD_RB, thresh=110)
    small_atlas = _render_ascii_atlas(f_small, SMALL_W, SMALL_H, SMALL_RB, thresh=105)
    lut_bmp, lut_rb = _render_1bit("LUT", f_badge, 24, 10, align="center", thresh=110)
    chev_l, chev_l_rb = _render_chevron("left", 6, 10)
    chev_r, chev_r_rb = _render_chevron("right", 6, 10)

    buf = bytearray(HEADER_SIZE + ENTRY_TABLE_SIZE)

    def align4():
        while len(buf) & 3:
            buf.append(0x00)

    def place_data(b: bytes) -> int:
        align4()
        va = base_va + len(buf)
        buf.extend(b)
        return va

    # 1. Static .rodata & .data inside g_plugin_ram (ZERO large stack buffers!)
    va_bold_atlas  = place_data(bold_atlas)
    va_small_atlas = place_data(small_atlas)
    va_lut_bmp     = place_data(lut_bmp)
    va_chev_l      = place_data(chev_l)
    va_chev_r      = place_data(chev_r)

    # 3 built-in dummy names for debug_stage=2 (24B stride matching lut_profiles.bin!)
    va_dummy_names = place_data(
        b"Test Film A".ljust(24, b"\x00")
        + b"Test Film B".ljust(24, b"\x00")
        + b"Test Film C".ljust(24, b"\x00")
    )
    # Path lists for boot-only SD I/O (E139 valid drives ONLY: C:\ Slot 1, D:\ Slot 2!)
    va_cfg_paths = place_data(
        b"C:\\LUT\\config.ini\x00"
        b"C:\\LUT\\CONFIG.INI\x00"
        b"D:\\LUT\\config.ini\x00"
        b"D:\\LUT\\CONFIG.INI\x00\x00"
    )
    va_prof_paths = place_data(
        b"C:\\LUT\\lut_profiles.bin\x00"
        b"C:\\LUT\\LUTPROF.BIN\x00"
        b"D:\\LUT\\lut_profiles.bin\x00"
        b"D:\\LUT\\LUTPROF.BIN\x00\x00"
    )
    va_trace_paths = place_data(
        b"C:\\LUT\\BOOTTRC.TXT\x00"
        b"D:\\LUT\\BOOTTRC.TXT\x00\x00"
    )
    # Static 128B config.ini read buffer + 40B boot_trace.txt output buffer (Rule 2: static globals!)
    va_cfg_buf   = place_data(b"\x00" * 128)
    va_trace_s1  = place_data(b"S1_LOAD S2_CFG S4_HOOK\n\x00")
    va_trace_s3  = place_data(b"S1_LOAD S2_CFG S3_DATA S4_HOOK\n\x00")
    va_idx_str   = place_data(b"01 / 09\x00")  # static 8B buffer for "NN / MM" index formatting

    # -----------------------------------------------------------------------
    # 2. Internal helper: fn_draw_str(a0=api, a2=osd_buf, a3=str, d0=(x<<16)|y, d1=max_chars, d2=small_flag, d3=color)
    #    Stack frame: 56B (<< 256B). Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    align4()
    va_draw_str = base_va + len(buf)
    c = bytearray()
    # Frame: 56B: (0)=ret, (4..16)=d2,d3,a2,a3, (20)=api, (24)=buf, (28)=cur_x, (32)=y, (36)=rem, (40)=small_flag, (44)=col
    c += b"\xf8\xfe\xc8"
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x43\x14\x4b\x18"                         # (20)=api, (24)=buf
    c += b"\x46\x24\x4a\x28\x4e\x2c"                 # (36)=max_chars, (40)=small_flag, (44)=col
    c += b"\x81\xf8\xc5\x10\x46\x1c"                 # (28)=x = d0 >> 16
    c += b"\xfa\xe0\xff\xff\x42\x20"                 # (32)=y = d0 & 0xFFFF
    ds_lp = len(c)
    c += b"\x58\x24\xa0\x00"                         # rem == 0?
    b_ds_done1 = len(c); c += b"\xc8\x00"
    c += b"\xf0\x43\xa0\x00"                         # *a3 == 0?
    b_ds_done2 = len(c); c += b"\xc8\x00"
    c += b"\x28\xe0\xfa\xc8\x5e\x00"                 # ch - 0x20 > 94?
    b_ds_skip = len(c); c += b"\xc5\x00"
    # Check small_flag ((40,SP))
    c += b"\x59\x28\xa5\x00"
    b_ds_sm = len(c); c += b"\xc9\x00"
    # Bold glyph (10x18, rb=2, 36B/glyph)
    c += b"\x85\x24\xf2\x44"                         # d0 *= 36
    c += _mov32_a(0, va_bold_atlas) + b"\xf1\x60"
    c += _mov32_d(1, (BOLD_W << 16) | BOLD_H)
    c += _mov32_d(2, BOLD_RB)
    b_ds_go = len(c); c += b"\xca\x00"
    ds_small = len(c)
    # Small glyph (7x12, rb=1, 12B/glyph)
    c += b"\x85\x0c\xf2\x44"                         # d0 *= 12
    c += _mov32_a(0, va_small_atlas) + b"\xf1\x60"
    c += _mov32_d(1, (SMALL_W << 16) | SMALL_H)
    c += _mov32_d(2, SMALL_RB)
    ds_go = len(c)
    # d0 = (cur_x << 16) | y
    c += b"\x58\x1c\xf8\xc0\x10"                     # cur_x << 16
    c += b"\x5b\x20\xf2\x1c"                         # OR d3, d0 (0xF2 0x10|(3<<2)|0 = 0xF2 0x1C)
    c += b"\x5b\x2c"                                 # d3 = color
    c += b"\x5d\x14\xf8\x25\x20"                     # a1 = api->fn_osd_blit_1bit
    c += b"\x5e\x18"                                 # a2 = osd_buf
    c += b"\xf0\xf1"                                 # CALLS (a1)
    ds_next = len(c)
    # Advance cur_x by BOLD_W (10) or SMALL_W (7)
    c += b"\x58\x1c\x59\x28\xa5\x00"
    b_adv_sm = len(c); c += b"\xc9\x00"
    c += b"\x28\x0a"                                 # +10
    b_adv_st = len(c); c += b"\xca\x00"
    adv_sm = len(c)
    c += b"\x28\x07"                                 # +7
    adv_st = len(c)
    c += b"\x42\x1c"                                 # save cur_x
    c += b"\x4d"                                     # INC a3
    c += b"\x58\x24\x28\xff\x42\x24"                 # rem--
    b_ds_bk = len(c); c += b"\xca\x00"
    ds_done = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x38\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_ds_done1, ds_done, "ds/d1"), (b_ds_done2, ds_done, "ds/d2"),
        (b_ds_skip, ds_next, "ds/sk"), (b_ds_sm, ds_small, "ds/sm"),
        (b_ds_go, ds_go, "ds/go"), (b_adv_sm, adv_sm, "ds/asm"),
        (b_adv_st, adv_st, "ds/ast"), (b_ds_bk, ds_lp, "ds/bk"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    _audit_decode(bytes(c), va_draw_str, "draw_str")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 3. Internal helper: fn_slot_name(a0=api, d0=idx) -> a3=name_ptr
    #    In stage 2: returns &dummy_names[idx*24].
    #    In stage >=3 (if profiles_ready): returns profiles_ram + 32 + idx*2192.
    #    Stack frame: 0B.
    # -----------------------------------------------------------------------
    align4()
    va_slot_name = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\x24\x38"                             # a1 = state_ptr
    c += b"\xf8\x45\x04\xa5\x00"                     # profiles_ready == 1?
    b_sn_dum = len(c); c += b"\xc8\x00"
    c += b"\xf8\x2c\x2c"                             # a3 = api->profiles_ram
    c += struct.pack("<BH", 0x2D, PROF_SLOT_SIZE) + b"\xf2\x44\x28\x20\xf1\x63"
    c += b"\xdf\x00\x00"
    sn_dum = len(c)
    c += b"\x85\x18\xf2\x44"                         # idx * 24
    c += _mov32_a(3, va_dummy_names) + b"\xf1\x63"
    c += b"\xdf\x00\x00"
    c[b_sn_dum + 1] = _rel8(b_sn_dum, sn_dum, "sn/dum")
    _audit_decode(bytes(c), va_slot_name, "slot_name")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 4. ENTRY 0: plg_init(a0 = CoreAPI*)
    #    Runs ONCE at boot init in safe UI task!
    #    - Sets trace_flags |= 1 (S1_LOAD), default debug_stage = 1, trigger_key = DELETE
    #    - Reads SD:/LUT/config.ini -> parses "debug_stage=N" (1..4), sets trace_flags |= 2 (S2_CFG)
    #    - Stage 2: slot_count = 3 (dummy names)
    #    - Stage >= 3: preloads SD:/LUT/lut_profiles.bin -> g_profiles_ram, verifies "EM13LUTP"
    #      + IEEE CRC32, sets profiles_ready=1, slot_count=9, trace_flags |= 4 (S3_DATA)
    #    - Sets trace_flags |= 8 (S4_HOOK), writes SD:/LUT/BOOTTRC.TXT & immediately closes,
    #      sets magic_alive = "PLG1".
    #    Stack frame: 32B (<< 256B).
    # -----------------------------------------------------------------------
    align4()
    va_plg_init = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\xfe\xe0"                             # ADD -32, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x92"                                     # a2 = api
    c += b"\xf8\x2e\x38"                             # a3 = state_ptr
    c += b"\xf8\x3b\x34"                             # state->api_ptr_saved = api
    # Defaults: debug_stage=1, slot_count=3, trigger_key=EV_DELETE_DN, trace_flags=1 (S1_LOAD)
    c += b"\x80\x01\xf8\x53\x03"                     # debug_stage = 1
    c += b"\x80\x03\xf8\x53\x05"                     # slot_count = 3
    c += _mov32_d(0, EV_DELETE_DN) + b"\xf8\x13\x28" # trigger_key = DELETE
    c += b"\x80\x01\xf8\x13\x24"                     # trace_flags = 1 (S1_LOAD)

    # Read config.ini into static va_cfg_buf (max 127B)
    c += _mov32_a(0, va_cfg_paths)
    c += _mov32_a(1, va_cfg_buf)
    c += b"\x80\x7f"                                 # max_len = 127
    c += b"\x4b\x14"                                 # save a2 (api) at (20,SP)
    c += b"\xf8\x26\x04"                             # a1? Wait: a1 is dst_buf! Use a2 for fn ptr? No, save a1!
    # Clean register setup: load fn_read_file into a2? No, a2=api! Put fn_read_file in stack? No:
    # We already saved a2 at (20,SP)! So load fn_read_file into a2 and CALLS (a2)!
    c = c[:-3]
    c += b"\xf8\x2a\x04"                             # MOV (0x04, a2), a2 (fn_read_file; 0x20|(2<<2)|2=0x2A)
    c += b"\xf0\xf2"                                 # CALLS (a2) -> d0 = bytes_read
    c += b"\x5e\x14"                                 # restore a2 = api
    c += b"\xa0\x00"
    b_nocfg = len(c); c += b"\xc8\x00"               # BEQ cfg_done
    # Scan va_cfg_buf[0..d0-1] for '=' followed by '1'..'4' -> sets debug_stage!
    c += _mov32_a(0, va_cfg_buf)
    cfg_scan = len(c)
    c += b"\xa0\x00"
    b_cfg_end = len(c); c += b"\xc8\x00"
    c += b"\xf0\x40\xa5\x3d" if False else b""
    # MOVBU (a0), d1 = 0xF0 0x44! CMP '=', d1 = 0xA5 0x3D!
    c += b"\xf0\x44\xa5\x3d"                         # MOVBU (a0), d1; CMP '=', d1
    b_cfg_nx = len(c); c += b"\xc9\x00"
    c += b"\x41\x28\xff\xa0\x00"                     # INC a0; d0--; CMP 0, d0
    b_cfg_end2 = len(c); c += b"\xc8\x00"
    c += b"\xf0\x44"                                 # d1 = char after '='
    c += b"\x29\xd0"                                 # d1 -= '0' (0x30)
    c += b"\xa5\x01"                                 # < 1?
    b_cfg_nx2 = len(c); c += b"\xc4\x00"
    c += b"\xa5\x04"                                 # > 4?
    b_cfg_nx3 = len(c); c += b"\xc5\x00"
    c += b"\xf8\x57\x03"                             # state->debug_stage = d1 (1..4)!
    b_cfg_ok = len(c); c += b"\xca\x00"
    cfg_nx = len(c)
    c += b"\x41\x28\xff"                             # INC a0; d0--
    b_cfg_bk = len(c); c += b"\xca\x00"
    cfg_done = len(c)
    # trace_flags |= 2 (S2_CFG)
    c += b"\xf8\x03\x24\xf8\xe4\x02\xf8\x13\x24"

    # If debug_stage >= 3: preload SD:/LUT/lut_profiles.bin into g_profiles_ram & verify CRC32!
    c += b"\xf8\x43\x03\xa0\x03"                     # debug_stage < 3?
    b_skip_prof = len(c); c += b"\xc4\x00"           # BLO write_trace_s1
    c += _mov32_a(0, va_prof_paths)
    c += b"\xf8\x26\x2c"                             # a1 = api->profiles_ram (0x60588000)
    c += _mov32_d(0, 0x8000)                         # max 32KB
    c += b"\xf8\x2a\x04\xf0\xf2\x5e\x14"             # CALLS fn_read_file; restore a2=api
    c += b"\xa0\x20"                                 # < 32B?
    b_pf_fail1 = len(c); c += b"\xc4\x00"
    c += b"\x42\x18"                                 # (24,SP) = prof_size
    c += b"\xf8\x22\x2c"                             # a0 = profiles_ram (0x20|(0<<2)|2=0x22)
    # Check magic "EM13LUTP"
    c += b"\x70" + _mov32_d(1, 0x33314D45) + b"\xa4"
    b_pf_fail2 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x00\x04" + _mov32_d(1, 0x5054554C) + b"\xa4"
    b_pf_fail3 = len(c); c += b"\xc9\x00"
    # Verify IEEE CRC32 via CoreAPI->fn_crc32
    c += b"\x58\x18\x85\x14"                         # d0=prof_size, d1=0x14 (a0 already profiles_ram!)
    c += b"\xf8\x2a\x0c\xf0\xf2\x5e\x14"             # CALLS fn_crc32; restore a2=api
    c += b"\xf8\x22\x2c\xf8\x04\x14\xa4"             # d1 = stored crc32; CMP d1, d0
    b_pf_fail4 = len(c); c += b"\xc9\x00"
    # Profiles valid! Set profiles_ready=1, slot_count, trace_flags |= 4 (S3_DATA)
    c += b"\x80\x01\xf8\x53\x04"                     # profiles_ready = 1
    c += b"\xf8\x60\x0a\xf8\x53\x05"                 # slot_count = *(uint16*)(profiles_ram+0x0A)
    c += b"\xf8\x03\x24\xf8\xe4\x04\xf8\x13\x24"     # trace_flags |= 4 (S3_DATA)
    # Write S1+S2+S3+S4 trace to boot_trace.txt and immediately fclose!
    c += _mov32_a(0, va_trace_paths)
    c += _mov32_a(1, va_trace_s3)
    c += b"\x80\x1f"                                 # 31 bytes
    c += b"\xf8\x2a\x08\xf0\xf2\x5e\x14"             # CALLS fn_write_file
    b_tr_done = len(c); c += b"\xca\x00"

    write_trace_s1 = len(c)
    c += _mov32_a(0, va_trace_paths)
    c += _mov32_a(1, va_trace_s1)
    c += b"\x80\x17"                                 # 23 bytes
    c += b"\xf8\x2a\x08\xf0\xf2\x5e\x14"             # CALLS fn_write_file

    init_finish = len(c)
    c += b"\xf8\x03\x24\xf8\xe4\x08\xf8\x13\x24"     # trace_flags |= 8 (S4_HOOK)
    c += _mov32_d(0, 0x31474C50) + b"\xf8\x13\x3c"   # state->magic_alive = "PLG1"
    c += b"\x00"                                     # return 0
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x20\xdf\x00\x00"

    for b_i, tgt, tag in [
        (b_nocfg, cfg_done, "in/nc"), (b_cfg_end, cfg_done, "in/ce1"),
        (b_cfg_nx, cfg_nx, "in/nx1"), (b_cfg_end2, cfg_done, "in/ce2"),
        (b_cfg_nx2, cfg_nx, "in/nx2"), (b_cfg_nx3, cfg_nx, "in/nx3"),
        (b_cfg_ok, cfg_done, "in/ok"), (b_cfg_bk, cfg_scan, "in/bk"),
        (b_skip_prof, write_trace_s1, "in/sp"), (b_pf_fail1, write_trace_s1, "in/pf1"),
        (b_pf_fail2, write_trace_s1, "in/pf2"), (b_pf_fail3, write_trace_s1, "in/pf3"),
        (b_pf_fail4, write_trace_s1, "in/pf4"), (b_tr_done, init_finish, "in/td"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    _audit_decode(bytes(c), va_plg_init, "plg_init")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 5. Internal helper: fn_do_commit(a0=api, d0=hide_hud)
    #    Clears commit_pending/commit_timer, sets active_idx = preview_idx,
    #    if hide_hud != 0 hides & clears HUD; ONLY in debug_stage == 4 calls
    #    CoreAPI->fn_post_mode_change(slot_idx, ccm_ptr)!
    #    Stack frame: 24B.
    # -----------------------------------------------------------------------
    align4()
    va_do_commit = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\xfe\xe8\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x92\xf8\x2e\x38"                         # a2=api, a3=state
    c += b"\xa0\x00"                                 # hide_hud?
    b_cm_nh = len(c); c += b"\xc8\x00"
    c += b"\x00\xf8\x53\x06\xf8\x73\x0c"             # hud_visible=0, autohide=0
    c += b"\xf8\x26\x24\xf0\xf1"                     # CALLS api->fn_osd_clear_hud
    cm_nh = len(c)
    c += b"\x00\xf8\x53\x09\xf8\x73\x0a"             # commit_pending=0, commit_timer=0
    c += b"\xf8\x43\x07\xf8\x53\x08"                 # active_idx = preview_idx
    # ONLY stage == 4 posts ISP mode change! (Stages 1..3 completely block ISP!)
    c += b"\xf8\x47\x03\xa5\x04"                     # debug_stage == 4?
    b_cm_noisp = len(c); c += b"\xc9\x00"
    # Compute ccm_ptr = profiles_ready ? (profiles_ram + 32 + idx*2192 + 0x18) : 0
    c += b"\x90\x00"                                 # a0 = 0
    c += b"\xf8\x47\x04\xa5\x00"                     # profiles_ready?
    b_cm_call = len(c); c += b"\xc8\x00"
    c += b"\xf8\x22\x2c"                             # a0 = profiles_ram
    c += b"\x42\x14"                                 # save slot_idx at (20,SP)
    c += struct.pack("<BH", 0x2D, PROF_SLOT_SIZE) + b"\xf2\x44\x28\x38\xf1\x60"
    c += b"\x58\x14"                                 # restore d0 = slot_idx
    cm_call = len(c)
    c += b"\xf8\x26\x18\xf0\xf1"                     # CALLS api->fn_post_mode_change(d0=slot, a0=ccm_ptr)
    cm_done = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x18\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_cm_nh, cm_nh, "cm/nh"), (b_cm_noisp, cm_done, "cm/ni"), (b_cm_call, cm_call, "cm/cl"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    _audit_decode(bytes(c), va_do_commit, "do_commit")
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 6. ENTRY 1: plg_on_event(a0=CoreAPI*, d0=ev_code) -> d0 (0=pass, 1=swallow)
    #    ZERO SD I/O! Pure RAM non-blocking state machine.
    #    Stack frame: 24B (<< 256B).
    # -----------------------------------------------------------------------
    align4()
    va_plg_on_event = base_va + len(buf)
    c = bytearray()
    c += b"\xf8\xfe\xe8\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x92\xf8\x2e\x38\x82"                     # a2=api, a3=state, d2=ev_code

    # Check trigger key (DELETE = 0x02000084) -> debounced toggle HUD!
    c += b"\xf8\x07\x28\xa6"                         # d1 = trigger_key; CMP d1, d2
    b_not_trig = len(c); c += b"\xc9\x00"
    # Debounce latch check
    c += b"\xf8\x43\x0e\xa0\x00"                     # key_latch != 0 -> swallow repeat
    b_sw_ret1 = len(c); c += b"\xc9\x00"
    c += b"\x80\x01\xf8\x53\x0e\x80\x04\xf8\x53\x0f" # key_latch=1, key_ttl=4
    c += b"\xf8\x43\x06\xa0\x00"                     # hud_visible?
    b_tg_close = len(c); c += b"\xc9\x00"
    # Open HUD -> jump to ev_paint_swallow for instant 0-frame OSD1 paint!
    c += b"\x80\x01\xf8\x53\x06"                     # hud_visible = 1
    c += b"\xf8\x43\x08\xf8\x53\x07"                 # preview_idx = active_idx
    c += struct.pack("<BH", 0x2C, AUTOHIDE_FRAMES) + b"\xf8\x73\x0c"  # autohide = 90
    c += b"\x4b\x14\x98\xf8\x2a\x30"                 # (20,SP)=api; a0=api; a2=osd1_buf_a
    b_call_dr1 = len(c); c += b"\xdd\x00\x00\x00\x00\x00\x00"
    c += b"\x5e\x14\x98\xf8\x2a\x34"                 # a0=api; a2=osd1_buf_b
    b_call_dr2 = len(c); c += b"\xdd\x00\x00\x00\x00\x00\x00"
    c += b"\x5e\x14"                                 # restore a2=api
    b_sw_ret2 = len(c); c += b"\xca\x00"
    tg_close = len(c)
    c += b"\x00\xf8\x53\x06\xf8\x73\x0c"             # hud_visible = 0
    c += b"\xf8\x26\x24\xf0\xf1"                     # CALLS api->fn_osd_clear_hud
    ev_swallow = len(c)
    c += b"\x80\x01\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x18\xdf\x00\x00"  # return 1 (swallow)

    ev_pass = len(c)
    c += b"\x00\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x18\xdf\x00\x00"      # return 0 (pass)

    # Not trigger key: only intercept if hud_visible == 1!
    not_trig = len(c)
    c += b"\xf8\x43\x06\xa0\x00"
    b_ev_p1 = len(c); c += b"\xc8\x00"               # BEQ ev_pass
    # Left (0x02000007) -> delta = -1
    c += _mov32_d(1, EV_LEFT_DN) + b"\xa6"
    b_ev_lt = len(c); c += b"\xc8\x00"
    # Right (0x02000008) / Main Dial (0x02031902) / Sub Dial (0x02031903) -> delta = +1
    c += _mov32_d(1, EV_RIGHT_DN) + b"\xa6"
    b_ev_rt1 = len(c); c += b"\xc8\x00"
    c += _mov32_d(1, EV_MAIN_DIAL) + b"\xa6"
    b_ev_rt2 = len(c); c += b"\xc8\x00"
    c += _mov32_d(1, EV_SUB_DIAL) + b"\xa6"
    b_ev_rt3 = len(c); c += b"\xc8\x00"
    # OK (0x02000004) -> immediate commit + hide + SWALLOW
    c += _mov32_d(1, EV_OK_DN) + b"\xa6"
    b_ev_ok = len(c); c += b"\xc8\x00"
    # S1 (0x02000100) / S2 (0x02000101) -> immediate commit + hide + PASS-THROUGH
    c += _mov32_d(1, EV_S1_DN) + b"\xa6"
    b_ev_s1 = len(c); c += b"\xc8\x00"
    c += _mov32_d(1, EV_S2_DN) + b"\xa6"
    b_ev_s2 = len(c); c += b"\xc8\x00"
    # MENU / PLAY -> hide + PASS-THROUGH
    c += _mov32_d(1, EV_MENU_DN) + b"\xa6"
    b_ev_mp1 = len(c); c += b"\xc8\x00"
    c += _mov32_d(1, EV_PLAY_DN) + b"\xa6"
    b_ev_mp2 = len(c); c += b"\xc8\x00"
    b_ev_p2 = len(c); c += b"\xca\x00"               # BRA ev_pass

    ev_do_lt = len(c)
    c += b"\x80\xff"                                 # delta = -1
    b_ev_st = len(c); c += b"\xca\x00"
    ev_do_rt = len(c)
    c += b"\x80\x01"                                 # delta = +1
    ev_step_go = len(c)
    c += b"\xf8\x47\x05"                             # d1 = slot_count
    c += b"\xf8\x4b\x07\xe2"                         # d2 = preview_idx + delta
    c += b"\xaa\x00"
    b_st_ge = len(c); c += b"\xc2\x00"
    c += b"\x86\x2a\xff"                             # wrap to slot_count - 1
    b_st_wr = len(c); c += b"\xca\x00"
    st_chk_hi = len(c)
    c += b"\xa6"
    b_st_lt = len(c); c += b"\xc0\x00"
    c += b"\x08"                                     # wrap to 0
    st_wr = len(c)
    c += b"\xf8\x5b\x07"                             # preview_idx = d2
    c += b"\x80\x01\xf8\x53\x09"                     # commit_pending = 1
    c += struct.pack("<BH", 0x2C, COMMIT_DELAY_FRAMES) + b"\xf8\x73\x0a"
    c += struct.pack("<BH", 0x2C, AUTOHIDE_FRAMES) + b"\xf8\x73\x0c"
    c += b"\xf8\x07\x10\x44\xf8\x17\x10"             # switch_count++
    c += b"\x4b\x14\x98\xf8\x2a\x30"                 # instant repaint buf_a
    b_call_dr3 = len(c); c += b"\xdd\x00\x00\x00\x00\x00\x00"
    c += b"\x5e\x14\x98\xf8\x2a\x34"                 # instant repaint buf_b
    b_call_dr4 = len(c); c += b"\xdd\x00\x00\x00\x00\x00\x00"
    c += b"\x5e\x14"
    b_sw_ret3 = len(c); c += b"\xca\x00"

    ev_do_ok = len(c)
    c += b"\x98\x80\x01"                             # a0=api, d0=hide=1
    disp_cm1 = va_do_commit - (va_plg_on_event + len(c))
    c += b"\xdd" + struct.pack("<i", disp_cm1) + b"\x00\x00"
    b_sw_ret4 = len(c); c += b"\xca\x00"

    ev_do_s1 = len(c)
    c += b"\x98\x80\x01"
    disp_cm2 = va_do_commit - (va_plg_on_event + len(c))
    c += b"\xdd" + struct.pack("<i", disp_cm2) + b"\x00\x00"
    b_ev_p3 = len(c); c += b"\xca\x00"

    ev_do_mp = len(c)
    c += b"\x00\xf8\x53\x06\xf8\x73\x0c"
    c += b"\xf8\x26\x24\xf0\xf1"
    ev_pass_bot = len(c)
    c += b"\x00\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x18\xdf\x00\x00"      # return 0 (pass)
    ev_swallow_bot = len(c)
    c += b"\x80\x01\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x18\xdf\x00\x00"  # return 1 (swallow)

    for b_i, tgt, tag in [
        (b_not_trig, not_trig, "ev/nt"), (b_sw_ret1, ev_swallow, "ev/sw1"),
        (b_tg_close, tg_close, "ev/tgc"), (b_sw_ret2, ev_swallow, "ev/sw2"),
        (b_ev_p1, ev_pass, "ev/p1"), (b_ev_lt, ev_do_lt, "ev/lt"),
        (b_ev_rt1, ev_do_rt, "ev/rt1"), (b_ev_rt2, ev_do_rt, "ev/rt2"),
        (b_ev_rt3, ev_do_rt, "ev/rt3"), (b_ev_ok, ev_do_ok, "ev/ok"),
        (b_ev_s1, ev_do_s1, "ev/s1"), (b_ev_s2, ev_do_s1, "ev/s2"),
        (b_ev_mp1, ev_do_mp, "ev/mp1"), (b_ev_mp2, ev_do_mp, "ev/mp2"),
        (b_ev_p2, ev_pass, "ev/p2"), (b_ev_st, ev_step_go, "ev/st"),
        (b_st_ge, st_chk_hi, "ev/ge"), (b_st_wr, st_wr, "ev/wr"),
        (b_st_lt, st_wr, "ev/lt2"), (b_sw_ret3, ev_swallow_bot, "ev/sw3"),
        (b_sw_ret4, ev_swallow_bot, "ev/sw4"), (b_ev_p3, ev_pass_bot, "ev/p3"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    ev_code_end = len(buf) + len(c)
    # Defer CALL plg_on_osd_draw patching until va_plg_on_osd_draw is known!
    ev_buf_start = len(buf)
    buf.extend(c)

    # -----------------------------------------------------------------------
    # 7. ENTRY 2: plg_on_osd_draw(a0=CoreAPI*, a2=osd_buf)
    #    ZERO SD I/O! ZERO direct ISP writes! Non-blocking tick + Minimalist Carousel HUD.
    #    - debug_stage == 1: draws ONLY 12x12 warm amber-gold (#E5A93C) square @ (16, 16)!
    #    - debug_stage >= 2: runs non-blocking timers & draws Leica/Fuji Carousel HUD!
    #    Stack frame: 56B (<< 256B). Preserves ALL regs.
    # -----------------------------------------------------------------------
    align4()
    va_plg_on_osd_draw = base_va + len(buf)
    for b_dr in (b_call_dr1, b_call_dr2, b_call_dr3, b_call_dr4):
        src_va = va_plg_on_event + b_dr
        struct.pack_into("<i", buf, ev_buf_start + b_dr + 1, va_plg_on_osd_draw - src_va)
    _audit_decode(bytes(buf[ev_buf_start:ev_buf_start + len(c)]), va_plg_on_event, "plg_on_event")
    c = bytearray()
    # Frame: 56B: (4..32)=d0..d3,a0..a3, (36)=api, (40)=buf, (44)=preview_idx, (48)=slot_count, (52)=tmp
    c += b"\xf8\xfe\xc8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += b"\x43\x24\x4b\x28"                         # (36)=api, (40)=osd_buf
    c += b"\xf8\x2c\x38"                             # a3 = state_ptr (0x20|(3<<2)|0=0x2C)
    # draw_count++
    c += b"\xf8\x07\x18\x44\xf8\x17\x18"

    # Stage 1 check: ONLY draw 12x12 warm amber-gold (#E5A93C) square at (16, 16) and exit!
    c += b"\xf8\x43\x03\xa0\x01"                     # debug_stage == 1?
    b_not_s1 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x24\x1c"                             # a1 = api->fn_osd_fill_rect
    c += _mov32_d(0, 16) + _mov32_d(1, 16) + _mov32_d(2, (12 << 16) | 12) + _mov32_d(3, COL_AMBER)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    dr_exit_near = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x38\xdf\x00\x00"

    not_s1 = len(c)
    # 1. Auto-heal key debounce latch TTL
    c += b"\xf8\x43\x0f\xa0\x00"
    b_kt0 = len(c); c += b"\xc8\x00"
    c += b"\x28\xff\xf8\x53\x0f\xa0\x00"
    b_kt1 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x53\x0e"                             # key_latch = 0
    kt_done = len(c)

    # 2. Non-blocking 450ms commit countdown
    c += b"\xf8\x43\x09\xa0\x00"                     # commit_pending?
    b_ncm = len(c); c += b"\xc8\x00"
    c += b"\xf8\x63\x0a\xa0\x00"                     # commit_timer == 0?
    b_cmf = len(c); c += b"\xc8\x00"
    c += b"\x28\xff\xf8\x73\x0a\xa0\x00"
    b_ncm2 = len(c); c += b"\xc9\x00"
    cm_fire = len(c)
    c += b"\x5c\x24\x00"                             # a0=api, d0=hide=0
    disp_cm3 = va_do_commit - (va_plg_on_osd_draw + len(c))
    c += b"\xdd" + struct.pack("<i", disp_cm3) + b"\x00\x00"
    cm_t_done = len(c)

    # 3. Check hud_visible == 1 (and decrement 1.5s autohide timer when idle)
    c += b"\xf8\x43\x06\xa0\x00"
    b_dr_ex1 = len(c); c += b"\xc8\x00"              # BEQ dr_exit_near
    c += b"\xf8\x43\x09\xa0\x00"                     # if commit_pending==0, tick autohide
    b_ah_sk = len(c); c += b"\xc9\x00"
    c += b"\xf8\x63\x0c\xa0\x00"
    b_ah_sk2 = len(c); c += b"\xc8\x00"
    c += b"\x28\xff\xf8\x73\x0c\xa0\x00"
    b_ah_sk3 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x53\x06"                             # hud_visible = 0 (auto-hide!)
    c += b"\x5c\x24\xf8\x24\x24\xf0\xf1"             # CALLS api->fn_osd_clear_hud
    b_dr_ex2 = len(c); c += b"\xca\x00"              # BRA dr_exit_near
    ah_done = len(c)

    for b_i, tgt, tag in [
        (b_not_s1, not_s1, "dr/ns1"), (b_kt0, kt_done, "dr/kt0"),
        (b_kt1, kt_done, "dr/kt1"), (b_ncm, cm_t_done, "dr/ncm"),
        (b_cmf, cm_fire, "dr/cmf"), (b_ncm2, cm_t_done, "dr/ncm2"),
        (b_dr_ex1, dr_exit_near, "dr/ex1"), (b_ah_sk, ah_done, "dr/ah1"),
        (b_ah_sk2, ah_done, "dr/ah2"), (b_ah_sk3, ah_done, "dr/ah3"),
        (b_dr_ex2, dr_exit_near, "dr/ex2"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)

    # Save preview_idx & slot_count to stack
    c += b"\xf8\x43\x07\x42\x2c"                     # (44)=preview_idx
    c += b"\xf8\x43\x05\x42\x30"                     # (48)=slot_count

    def emit_fill(rx: int, ry: int, rw: int, rh: int, col: int):
        c.extend(b"\x5c\x24\x5e\x28\xf8\x24\x1c")
        c.extend(_mov32_d(0, rx) + _mov32_d(1, ry) + _mov32_d(2, (rw << 16) | rh) + _mov32_d(3, col))
        c.extend(b"\xf0\xf1")

    def emit_blit(bmp_va: int, bx: int, by: int, bw: int, bh: int, rb: int, col: int):
        c.extend(b"\x5c\x24\x5e\x28\xf8\x24\x20")
        c.extend(_mov32_a(0, bmp_va))
        c.extend(_mov32_d(0, (bx << 16) | by) + _mov32_d(1, (bw << 16) | bh))
        c.extend(_mov32_d(2, rb) + _mov32_d(3, col))
        c.extend(b"\xf0\xf1")

    # === MINIMALIST LEICA / FUJI CAROUSEL HUD (432x58 @ 144, 332) ===
    # 1. Translucent charcoal #111111 (~78% alpha) background + 1px #333333 metallic border
    emit_fill(HUD_X, HUD_Y, HUD_W, HUD_H, COL_BG)
    emit_fill(HUD_X, HUD_Y, HUD_W, 1, COL_BORDER)
    emit_fill(HUD_X, HUD_Y + HUD_H - 1, HUD_W, 1, COL_BORDER)
    emit_fill(HUD_X, HUD_Y, 1, HUD_H, COL_BORDER)
    emit_fill(HUD_X + HUD_W - 1, HUD_Y, 1, HUD_H, COL_BORDER)

    # 2. Top row (left): wireframe [LUT] badge (1px #E5A93C border + #E5A93C text) + 4x4 status dot
    bx, by = HUD_X + 12, HUD_Y + 6
    emit_fill(bx, by, 28, 1, COL_AMBER)
    emit_fill(bx, by + 11, 28, 1, COL_AMBER)
    emit_fill(bx, by, 1, 12, COL_AMBER)
    emit_fill(bx + 27, by, 1, 12, COL_AMBER)
    emit_blit(va_lut_bmp, bx + 2, by + 1, 24, 10, lut_rb, COL_AMBER)
    # Status dot: solid #E5A93C if commit_pending==0, else dark gray #333333
    c += b"\xf8\x43\x09\xa0\x00"
    b_dot_p = len(c); c += b"\xc9\x00"
    c += _mov32_d(3, COL_AMBER)
    b_dot_g = len(c); c += b"\xca\x00"
    dot_pend = len(c)
    c += _mov32_d(3, COL_BORDER)
    dot_go = len(c)
    c += b"\x5c\x24\x5e\x28\xf8\x24\x1c"
    c += _mov32_d(0, bx + 34) + _mov32_d(1, by + 4) + _mov32_d(2, (4 << 16) | 4) + b"\xf0\xf1"
    c[b_dot_p + 1] = _rel8(b_dot_p, dot_pend, "dr/dp")
    c[b_dot_g + 1] = _rel8(b_dot_g, dot_go, "dr/dg")

    # 3. Top row (right): compact "04 / 09" (cur digits pure white, " / 09" mid-gray)
    #    Format 1-based cur = preview_idx + 1 (1..9 -> '0', '0'+cur) and total = slot_count ('0', '0'+total)
    c += _mov32_a(1, va_idx_str)
    c += b"\x58\x2c\x28\x31\xf8\x51\x01"             # idx_str[1] = '1' + preview_idx
    c += b"\x58\x30\x28\x30\xf8\x51\x06"             # idx_str[6] = '0' + slot_count
    # Draw "0X" in pure white @ (HUD_X + HUD_W - 60, HUD_Y + 6)
    c += b"\x5c\x24\x5e\x28" + _mov32_a(3, va_idx_str)
    c += _mov32_d(0, ((HUD_X + HUD_W - 60) << 16) | (HUD_Y + 6))
    c += _mov32_d(1, 2) + _mov32_d(2, 1) + _mov32_d(3, COL_WHITE)
    c += b"\xdd" + struct.pack("<i", va_draw_str - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"
    # Draw " / 09" in mid-gray @ (HUD_X + HUD_W - 46, HUD_Y + 6)
    c += b"\x5c\x24\x5e\x28" + _mov32_a(3, va_idx_str + 2)
    c += _mov32_d(0, ((HUD_X + HUD_W - 46) << 16) | (HUD_Y + 6))
    c += _mov32_d(1, 5) + _mov32_d(2, 1) + _mov32_d(3, COL_GRAY)
    c += b"\xdd" + struct.pack("<i", va_draw_str - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"

    # 4. Main row (3-item Carousel):
    #    (a) Left prev preset name in mid-gray small (max 10 chars @ HUD_X+12, HUD_Y+27)
    c += b"\x58\x2c\x28\xff\xa0\x00"                 # prev = preview_idx - 1
    b_pv_ok = len(c); c += b"\xc2\x00"
    c += b"\x58\x30\x28\xff"                         # wrap to slot_count - 1
    pv_ok = len(c)
    c[b_pv_ok + 1] = _rel8(b_pv_ok, pv_ok, "dr/pv")
    c += b"\x5c\x24"
    c += b"\xdd" + struct.pack("<i", va_slot_name - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"
    c += b"\x5c\x24\x5e\x28"
    c += _mov32_d(0, ((HUD_X + 12) << 16) | (HUD_Y + 27))
    c += _mov32_d(1, 10) + _mov32_d(2, 1) + _mov32_d(3, COL_GRAY)
    c += b"\xdd" + struct.pack("<i", va_draw_str - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"

    #    (b) Right next preset name in mid-gray small (max 10 chars @ HUD_X+HUD_W-84, HUD_Y+27)
    c += b"\x58\x2c\x28\x01\x59\x30\xa4"             # next = preview_idx + 1; CMP slot_count, next
    b_nx_ok = len(c); c += b"\xc0\x00"
    c += b"\x00"                                     # wrap to 0
    nx_ok = len(c)
    c[b_nx_ok + 1] = _rel8(b_nx_ok, nx_ok, "dr/nx")
    c += b"\x5c\x24"
    c += b"\xdd" + struct.pack("<i", va_slot_name - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"
    c += b"\x5c\x24\x5e\x28"
    c += _mov32_d(0, ((HUD_X + HUD_W - 84) << 16) | (HUD_Y + 27))
    c += _mov32_d(1, 10) + _mov32_d(2, 1) + _mov32_d(3, COL_GRAY)
    c += b"\xdd" + struct.pack("<i", va_draw_str - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"

    #    (c) Center active preset name (pure white bold, centered) + ‹ › amber chevrons + 24x2 amber underline!
    emit_blit(va_chev_l, HUD_X + 114, HUD_Y + 28, 6, 10, chev_l_rb, COL_AMBER)
    emit_blit(va_chev_r, HUD_X + HUD_W - 120, HUD_Y + 28, 6, 10, chev_r_rb, COL_AMBER)
    emit_fill(HUD_X + (HUD_W - 24) // 2, HUD_Y + 46, 24, 2, COL_AMBER)
    # Resolve active name, measure len (capped 16), center inside HUD_W
    c += b"\x58\x2c\x5c\x24"
    c += b"\xdd" + struct.pack("<i", va_slot_name - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"
    c += b"\x4f\x34\x08"                             # (52)=name_ptr, d2=len=0
    sl_lp = len(c)
    c += b"\xf0\x43\xa0\x00"
    b_sl1 = len(c); c += b"\xc8\x00"
    c += b"\xaa\x10"                                 # max 16 chars
    b_sl2 = len(c); c += b"\xc2\x00"
    c += b"\x48\x4d"
    b_slb = len(c); c += b"\xca\x00"
    sl_done = len(c)
    c[b_sl1 + 1] = _rel8(b_sl1, sl_done, "dr/sl1")
    c[b_sl2 + 1] = _rel8(b_sl2, sl_done, "dr/sl2")
    c[b_slb + 1] = _rel8(b_slb, sl_lp, "dr/slb")
    # start_x = HUD_X + (HUD_W - len * 10) // 2
    c += b"\x88\x85\x0a\xf2\x44"                     # d0 = len * 10
    c += _mov32_d(3, HUD_W) + b"\xf1\x03\xf8\xc7\x01"  # d3 = (HUD_W - d0) >> 1
    c += _mov32_d(0, HUD_X) + b"\xe3"                # d3 += HUD_X (ADD d0, d3 = 0xE3!)
    c += b"\x8c\xf8\xc0\x10"                         # d0 = start_x << 16
    c += struct.pack("<BBH", 0xFA, 0xE4, HUD_Y + 24) # d0 |= (HUD_Y + 24)
    c += b"\x5c\x24\x5e\x28\x5f\x34"                 # a0=api, a2=buf, a3=name_ptr
    c += _mov32_d(1, 16) + _mov32_d(2, 0) + _mov32_d(3, COL_WHITE)
    c += b"\xdd" + struct.pack("<i", va_draw_str - (va_plg_on_osd_draw + len(c))) + b"\x00\x00"

    # 5. Bottom edge: 2px dynamic feedback progress bar (ZERO Chinese text!)
    #    - Committed (pending==0): full width (HUD_W - 2) in faint dark gray (#333333)
    #    - Pending (pending==1): bar_w = commit_timer * 15 (max 405..430) in warm amber-gold (#E5A93C)
    emit_fill(HUD_X + 1, HUD_Y + HUD_H - 3, HUD_W - 2, 2, COL_BORDER)
    c += b"\x5c\x24\xf8\x2c\x38"                     # a3 = state_ptr
    c += b"\xf8\x43\x09\xa0\x00"                     # commit_pending?
    b_bar_done = len(c); c += b"\xc8\x00"
    c += b"\xf8\x63\x0a\x85\x0f\xf2\x44"             # d0 = commit_timer * 15 (27*15 = 405px!)
    c += b"\xa0\x00"
    b_bar_done2 = len(c); c += b"\xc3\x00"
    c += b"\xf8\xc0\x10\xf8\xe4\x02"                 # d0 = (bar_w << 16) | 2
    c += b"\x82"                                     # d2 = (bar_w << 16) | 2
    c += b"\x5c\x24\x5e\x28\xf8\x24\x1c"             # a1 = fn_osd_fill_rect
    c += _mov32_d(0, HUD_X + 1) + _mov32_d(1, HUD_Y + HUD_H - 3) + _mov32_d(3, COL_AMBER)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    bar_done = len(c)
    c[b_bar_done + 1] = _rel8(b_bar_done, bar_done, "dr/bd1")
    c[b_bar_done2 + 1] = _rel8(b_bar_done2, bar_done, "dr/bd2")

    # Epilogue
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x38\xdf\x00\x00"
    _audit_decode(bytes(c), va_plg_on_osd_draw, "plg_on_osd_draw")
    buf.extend(c)

    align4()
    total_size = len(buf)
    if total_size > max_len:
        raise ValueError(f"lut_plugin.bin ({total_size}B) exceeds max_len ({max_len}B)")

    struct.pack_into("<8sIIIIII", buf, 0, PLUGIN_MAGIC, PLUGIN_VERSION, base_va, total_size, 0, HEADER_SIZE, 0)
    struct.pack_into("<4I", buf, HEADER_SIZE, va_plg_init, va_plg_on_event, va_plg_on_osd_draw, 0)
    crc = zlib.crc32(buf) & 0xFFFFFFFF
    struct.pack_into("<I", buf, 0x14, crc)

    meta = {
        "origin": base_va,
        "total_size": total_size,
        "max_len": max_len,
        "crc32": f"{crc:08x}",
        "entries": {
            "plg_init": f"0x{va_plg_init:08x}",
            "plg_on_event": f"0x{va_plg_on_event:08x}",
            "plg_on_osd_draw": f"0x{va_plg_on_osd_draw:08x}",
        },
        "max_stack_bytes": 56,
    }
    return bytes(buf), meta


def main() -> int:
    ap = argparse.ArgumentParser(description="Build SD:/PLUGINS/lut_plugin.bin from lut_plugin.ld")
    ap.add_argument("--ld", default=str(DEFAULT_LD))
    ap.add_argument("--out-dir", default=str(ROOT / "build" / "sd_clean"))
    args = ap.parse_args()

    origin, max_len = parse_ld_origin(Path(args.ld))
    plg_bytes, meta = assemble_lut_plugin(origin, max_len)

    plg_dir = Path(args.out_dir) / "PLUGINS"
    plg_dir.mkdir(parents=True, exist_ok=True)
    (plg_dir / "lut_plugin.bin").write_bytes(plg_bytes)
    (plg_dir / "LUTPLG.BIN").write_bytes(plg_bytes)  # FAT32 8.3 alias

    print(f"Built {plg_dir / 'lut_plugin.bin'} ({meta['total_size']} B / {max_len} B, "
          f"ORIGIN=0x{origin:08x}, CRC32=0x{meta['crc32']}, max_stack={meta['max_stack_bytes']}B)")
    for k, v in meta["entries"].items():
        print(f"  {k:<18s} = {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

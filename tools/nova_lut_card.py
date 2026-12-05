#!/usr/bin/env python3
"""Lumix NOVA-style Live View LUT Switcher Card for Olympus E-M1 Mark III (E139).

Renders a floating translucent obsidian + warm amber-orange LUT switcher card directly onto
the hardware OSD1 overlay plane (DMA12 @ 0x9c000044, stride DMA18 @ 0x9c00005c * 64) using
OSD1's native Live View palette (ZERO modification to camera menus!):
  - 0x1F: Transparent
  - 0x06: Obsidian translucent glass (61% black)
  - 0x0F: Charcoal header surface
  - 0x0C: Slate divider
  - 0x0D: Metallic gray inactive slot pills
  - 0x08: Translucent white 1px outer border
  - 0x0E: Soft silver-white Chinese hints & labels
  - 0x02: Crisp pure white full mixed-case LUT name (12x22 bold)
  - 0x01: Pure black text inside amber pill
  - 0x03: Lumix NOVA warm amber-orange (#FD6900) active pill, top accent bar, arrows & active dot
"""
import os
import struct
from PIL import Image, ImageDraw, ImageFont

FONT_DIR = r"C:\Windows\Fonts"

# OSD1 Live View native palette indices (verified from E139 VSC hardware palette dump)
COL_TRANS   = 0x1F  # alpha 0/31
COL_BLACK   = 0x01  # RGB(0,0,0)     alpha 31/31
COL_WHITE   = 0x02  # RGB(254,254,254) alpha 31/31
COL_AMBER   = 0x14  # Unused OSD1 slot 20 -> programmed to Olympus native #D4FF00 (0x1f7f07d5)!
COL_GLASS   = 0x06  # RGB(0,0,0)     alpha 19/31 (translucent obsidian glass)
COL_BORDER  = 0x08  # RGB(254,254,254) alpha 17/31 (sleek 1px border)
COL_AMBER_S = 0x09  # RGB(253,105,0) alpha 17/31 (soft amber glow)
COL_SLATE   = 0x0C  # RGB(40,40,40)  alpha 19/31 (divider)
COL_GRAY    = 0x0D  # RGB(72,72,72)  alpha 19/31 (inactive slot dots)
COL_SILVER  = 0x0E  # RGB(199,199,199) alpha 27/31 (Chinese labels & footer)
COL_HEADER  = 0x0F  # RGB(20,20,20)  alpha 19/31 (charcoal header strip)

CARD_W = 420
CARD_H = 96
CARD_X = 150          # logical OSD1 X: (720 - 420) / 2 in the 720x480 logical space
CARD_Y = 294
STRIDE = 1152         # 0x0480 = 18*64, identical on the TFT and EVF OSD1 buffers
OSD1_BUF_A = 0xAFCA0000
OSD1_BUF_B = 0xAFE50000

ASCII_W = 12
ASCII_H = 22
ASCII_STRIDE = 2  # ceil(12/8) = 2 bytes per row -> 44 bytes per glyph

# Built-in fallback LUT name table: 8 slots x 16 bytes (15 printable ASCII chars + NUL).
# Used whenever the SD QLU40.BIN bank is missing / unloaded / has an empty NAMES[slot] row,
# so the switcher card NEVER dereferences a null bank_ptr / chunk2 and NEVER shows a blank row.
FB_STRIDE = 16
FB_SLOTS = 8
DEFAULT_FALLBACK_NAMES = [f"LUT {i + 1}" for i in range(FB_SLOTS)]


def _load_font(names, size):
    for n in names:
        p = os.path.join(FONT_DIR, n)
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _render_1bit(text, font, w, h, align="left", y_off=0, thresh=110):
    """Render text to a 1-bit MSB-first packed bitmap (row_bytes * h)."""
    im = Image.new("L", (w, h), 0)
    dr = ImageDraw.Draw(im)
    bbox = dr.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    if align == "center":
        x = (w - tw) // 2 - bbox[0]
    else:
        x = -bbox[0]
    y = (h - th) // 2 - bbox[1] + y_off
    dr.text((x, y), text, fill=255, font=font)
    row_b = (w + 7) // 8
    out = bytearray(row_b * h)
    px = im.load()
    for yy in range(h):
        for xx in range(w):
            if px[xx, yy] >= thresh:
                out[yy * row_b + (xx >> 3)] |= (0x80 >> (xx & 7))
    return bytes(out), row_b


def _render_arrow(direction="left", w=12, h=18):
    """Render a crisp geometric left/right triangle chevron."""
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


def build_bitmap_assets():
    """Generate all pre-rendered Chinese UI strips, arrows, LUT pill text, and 95-char ASCII font."""
    f_zh_hdr = _load_font(["msyhbd.ttc", "simhei.ttf", "msyh.ttc"], 14)
    f_zh_ftr = _load_font(["msyh.ttc", "simhei.ttf"], 13)
    f_pill   = _load_font(["segoeuib.ttf", "arialbd.ttf"], 12)
    f_ascii  = _load_font(["segoeuib.ttf", "arialbd.ttf", "segoeui.ttf"], 19)

    pill_bmp, pill_rb   = _render_1bit("LUT", f_pill, 32, 14, align="center", thresh=115)
    hdr_bmp, hdr_rb     = _render_1bit("实时胶片 LUT", f_zh_hdr, 128, 18, align="left", thresh=105)
    ftr_bmp, ftr_rb     = _render_1bit("拨盘 / 左右 切换  ·  半按快门 / OK 确认", f_zh_ftr, 312, 16, align="center", thresh=100)
    arr_l_bmp, arr_l_rb = _render_arrow("left", 12, 18)
    arr_r_bmp, arr_r_rb = _render_arrow("right", 12, 18)

    # 95 printable ASCII glyphs (0x20..0x7E), each 12x22 (2 bytes/row * 22 = 44 bytes)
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
        # Consistent baseline alignment using 'H' reference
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
        "pill":  (pill_bmp, 32, 14, pill_rb),
        "hdr":   (hdr_bmp, 128, 18, hdr_rb),
        "ftr":   (ftr_bmp, 312, 16, ftr_rb),
        "arr_l": (arr_l_bmp, 12, 18, arr_l_rb),
        "arr_r": (arr_r_bmp, 12, 18, arr_r_rb),
        "ascii": bytes(ascii_font),
    }


def _jmp32(src_va, dst_va):
    return b"\xdc" + struct.pack("<i", dst_va - src_va)


def _call32(src_va, dst_va, mask=0x00, frame=0x00):
    return b"\xdd" + struct.pack("<i", dst_va - src_va) + bytes([mask, frame])


def assemble_nova_lut_card(base_va, fallback_names=None):
    """Assemble the complete OSD1 NOVA LUT Switcher Card payload starting at base_va.

    `fallback_names` is an optional list of 8 display names used when the SD QLU40.BIN bank is
    absent or its NAMES[slot] row is empty.  Each name is sanitised to printable ASCII and capped
    at 15 chars so it always fits the 16-byte table slot.

    Returns (payload_bytes, va_draw_card, va_clear_card, va_draw_buf, va_fb_name):
      - va_draw_card:  CALL with d0 = slot (0..7 or >=8 for OFF), a0 = ASCII name ptr (NUL-terminated).
                       Preserves ALL registers (d0..d3, a0..a3)!
      - va_clear_card: CALL with no args. Clears card rect on both OSD1 buffers to 0x1F.
                       Preserves ALL registers (d0..d3, a0..a3)!
      - va_draw_buf:   CALL with d0 = slot, a0 = name ptr, a2 = raw OSD1 buffer VA.
                       Preserves ALL registers (d0..d3, a0..a3)!
      - va_fb_name:    CALL with d0 = slot -> a0 = built-in fallback name ptr (or "OFF (Stock)").
                       Preserves d0..d3 and a1..a3; only a0 is written.
    """
    if not fallback_names:
        fallback_names = DEFAULT_FALLBACK_NAMES
    assets = build_bitmap_assets()
    buf = bytearray()

    def align4():
        while len(buf) & 3:
            buf.append(0x00)

    def place_data(b):
        align4()
        va = base_va + len(buf)
        buf.extend(b)
        return va

    def rel8(branch_idx, target_idx, tag):
        d = target_idx - branch_idx
        assert -128 <= d <= 127, f"{tag}: branch displacement {d} out of s8 range"
        return d & 0xFF

    # 1. Place bitmap assets + OFF string + built-in fallback name table first (known constants)
    va_pill    = place_data(assets["pill"][0])
    va_hdr     = place_data(assets["hdr"][0])
    va_ftr     = place_data(assets["ftr"][0])
    va_arr_l   = place_data(assets["arr_l"][0])
    va_arr_r   = place_data(assets["arr_r"][0])
    va_ascii   = place_data(assets["ascii"])
    va_off_str = place_data(b"OFF (Stock)\x00")

    fb = bytearray()
    for i in range(FB_SLOTS):
        raw = fallback_names[i] if i < len(fallback_names) else f"LUT {i + 1}"
        nm = "".join(c for c in str(raw) if 0x20 <= ord(c) < 0x7F)[:FB_STRIDE - 1]
        if not nm:
            nm = f"LUT {i + 1}"
        enc = nm.encode("ascii") + b"\x00"
        assert len(enc) <= FB_STRIDE, f"fallback name {i} too long: {nm!r}"
        fb += enc + b"\x00" * (FB_STRIDE - len(enc))
    va_fb_names = place_data(bytes(fb))
    align4()

    # =========================================================================
    # Helper 1: fill_rect(a0=row0_ptr, d0=w, d1=h, d2=stride, d3=color)
    # Clobbers: a0, a1, d0, d1 (restores none, caller-managed). Preserves a2, a3, d2, d3.
    #
    # Optimised: instead of one st8 per pixel (~6 insn/byte) the row is split into
    #   head bytes (until a0 is 4-aligned) + 32-bit word stores + tail bytes.
    # MN10300 st32/ld32 fault on unaligned addresses, so the head loop is mandatory.
    # A 420-byte card row costs ~795 instructions instead of ~2530 (~3.2x faster),
    # and the emitted pixels are byte-for-byte identical to the old byte loop.
    # =========================================================================
    va_fill_rect = base_va + len(buf)
    s = bytearray()
    # 16B frame: (0,SP)=w (immutable), (4,SP)=row ptr, (8,SP)=h, (12,SP)=row remaining.
    # The remaining counter MUST be re-seeded from (0,SP) at the start of every row:
    # the head loop consumes it and the word/tail stages reuse it, so a single shared
    # counter would leak (a0 & 3) bytes per row and drop every row after the first.
    s += b"\xf8\xfe\xf0"                        # ADD -16, SP
    s += b"\x42\x00"                            # MOV d0, (0, SP) (w, immutable)
    s += b"\x43\x04"                            # MOV a0, (4, SP) (row ptr)
    s += b"\x46\x08"                            # MOV d1, (8, SP) (h)
    s += b"\xfc\xcd\x01\x01\x01\x01"            # MOV 0x01010101, d1
    s += b"\xf2\x4d"                            # MUL d3, d1  (d1 = colour * 0x01010101)
    fr_row = len(s)
    s += b"\x58\x08"                            # MOV (8, SP), d0 (h)
    s += b"\xa0\x00"                            # CMP 0, d0
    b_fr_done = len(s); s += b"\xc8\x00"        # BEQ fr_done
    s += b"\x58\x00"                            # MOV (0, SP), d0 (w)
    s += b"\x42\x0c"                            # MOV d0, (12, SP) (remaining = w, fresh)
    s += b"\x5c\x04"                            # MOV (4, SP), a0 (row ptr)
    fr_head = len(s)
    s += b"\xf1\xd0"                            # MOV a0, d0
    s += b"\xf8\xe0\x03"                        # AND 3, d0
    s += b"\xa0\x00"                            # CMP 0, d0 (already 4-aligned?)
    b_hd_w = len(s); s += b"\xc8\x00"           # BEQ fr_words
    s += b"\x58\x0c"                            # MOV (12, SP), d0 (remaining)
    s += b"\xa0\x00"                            # CMP 0, d0
    b_hd_n = len(s); s += b"\xc8\x00"           # BEQ fr_next_row
    s += b"\xf0\x5c"                            # MOVBU d3, (a0)
    s += b"\x20\x01"                            # ADD 1, a0
    s += b"\x28\xff"                            # ADD -1, d0
    s += b"\x42\x0c"                            # MOV d0, (12, SP)
    b_hd_l = len(s); s += b"\xca\x00"           # BRA fr_head
    fr_words = len(s)
    s += b"\x58\x0c"                            # MOV (12, SP), d0 (remaining)
    s += b"\xf8\xc4\x02"                        # LSR 2, d0 (word count)
    s += b"\xa0\x00"                            # CMP 0, d0
    b_w_t = len(s); s += b"\xc8\x00"            # BEQ fr_tail
    fr_w = len(s)
    s += b"\x64"                                # MOV d1, (a0)  (st32, 4-aligned)
    s += b"\x20\x04"                            # ADD 4, a0
    s += b"\x28\xff"                            # ADD -1, d0
    s += b"\xa0\x00"                            # CMP 0, d0
    b_w_l = len(s); s += b"\xc9\x00"            # BNE fr_w
    fr_tail = len(s)
    s += b"\x58\x0c"                            # MOV (12, SP), d0 (remaining)
    s += b"\xf8\xe0\x03"                        # AND 3, d0 (tail byte count)
    s += b"\xa0\x00"                            # CMP 0, d0
    b_t_n = len(s); s += b"\xc8\x00"            # BEQ fr_next_row
    fr_t = len(s)
    s += b"\xf0\x5c"                            # MOVBU d3, (a0)
    s += b"\x20\x01"                            # ADD 1, a0
    s += b"\x28\xff"                            # ADD -1, d0
    s += b"\xa0\x00"                            # CMP 0, d0
    b_t_l = len(s); s += b"\xc9\x00"            # BNE fr_t
    fr_next_row = len(s)
    s += b"\x5c\x04"                            # MOV (4, SP), a0 (row ptr)
    s += b"\xf1\x68"                            # ADD d2, a0 (row += stride)
    s += b"\x43\x04"                            # MOV a0, (4, SP)
    s += b"\x58\x08"                            # MOV (8, SP), d0 (h)
    s += b"\x28\xff"                            # ADD -1, d0
    s += b"\x42\x08"                            # MOV d0, (8, SP)
    b_n_r = len(s); s += b"\xca\x00"            # BRA fr_row
    fr_done = len(s)
    s += b"\xf8\xfe\x10"                        # ADD 16, SP
    s += b"\xdf\x00\x00"                        # RET [], 0
    for b_idx, tgt, tag in [
        (b_fr_done, fr_done, "fr_done"),
        (b_hd_w, fr_words, "fr_words"),
        (b_hd_n, fr_next_row, "fr_head->next_row"),
        (b_hd_l, fr_head, "fr_head loop"),
        (b_w_t, fr_tail, "fr_tail"),
        (b_w_l, fr_w, "fr_w loop"),
        (b_t_n, fr_next_row, "fr_tail->next_row"),
        (b_t_l, fr_t, "fr_t loop"),
        (b_n_r, fr_row, "fr_row loop"),
    ]:
        s[b_idx + 1] = rel8(b_idx, tgt, f"fill_rect/{tag}")
    buf.extend(s)
    align4()

    # =========================================================================
    # Helper 2: blit_1bit(a0=dst_row0, a1=bmp_ptr, d0=row_bytes, d1=h, d2=stride, d3=color)
    # Draws 1-bit MSB-first bitmap at a0 with color d3 (transparent on 0 bits).
    # Preserves: a2, a3, d2, d3.
    # =========================================================================
    va_blit = base_va + len(buf)
    s = bytearray()
    # Stack frame (16B): (0,SP)=row_bytes, (4,SP)=dst_row, (8,SP)=byte_cnt, (12,SP)=bit_mask
    s += b"\xf8\xfe\xf0"                        # ADD -16, SP
    s += b"\x42\x00"                            # MOV d0, (0, SP) (save row_bytes)
    bl_row = len(s)
    s += b"\xa5\x00"                            # CMP 0, d1 (h == 0?)
    b_bl_done = len(s); s += b"\xc8\x00"        # BEQ bl_done
    s += b"\x43\x04"                            # MOV a0, (4, SP) (save dst_row)
    s += b"\x58\x00"                            # MOV (0, SP), d0 (reload row_bytes)
    s += b"\x42\x08"                            # MOV d0, (8, SP) (byte_cnt)
    bl_byte = len(s)
    s += b"\x58\x08"                            # MOV (8, SP), d0
    s += b"\xa0\x00"                            # CMP 0, d0
    b_bl_next = len(s); s += b"\xc8\x00"        # BEQ bl_next_row
    s += b"\x28\xff\x42\x08"                    # ADD -1, d0; MOV d0, (8, SP)
    s += b"\xf0\x41"                            # MOVBU (a1), d0 (src=a1->1, dst=d0->0 -> 0x41)
    s += b"\x21\x01"                            # ADD 1, a1 (bmp_ptr++)
    # Fast skip if byte == 0 -> ADD 8, a0!
    s += b"\xa0\x00"                            # CMP 0, d0
    b_bl_nz = len(s); s += b"\xc9\x00"          # BNE bl_bits
    s += b"\x20\x08"                            # ADD 8, a0
    s += bytes([0xca, (bl_byte - len(s)) & 0xFF])
    bl_bits = len(s)
    s[b_bl_nz + 1] = (bl_bits - b_bl_nz) & 0xFF
    # Test 8 bits (bit 7 down to bit 0) using d0 shifted left each step: test bit 7 (0x80)
    # Save h (d1) in (12, SP) so d1 can be bit loop counter (8)!
    s += b"\x46\x0c"                            # MOV d1, (12, SP)
    s += b"\x85\x08"                            # MOV 8, d1
    bl_bit = len(s)
    s += b"\xf8\xec\x80"                        # BTST 0x80, d0
    b_bl_sk = len(s); s += b"\xc8\x00"          # BEQ bl_bit_skip
    s += b"\xf0\x5c"                            # MOVBU d3, (a0) (src=3, dst=0 -> 0x5c)
    bl_bit_skip = len(s)
    s[b_bl_sk + 1] = (bl_bit_skip - b_bl_sk) & 0xFF
    s += b"\xf8\xc0\x01"                        # ASL 1, d0
    s += b"\x20\x01"                            # ADD 1, a0
    s += b"\x29\xff"                            # ADD -1, d1
    s += b"\xa5\x00"                            # CMP 0, d1
    s += bytes([0xc9, (bl_bit - len(s)) & 0xFF])
    s += b"\x59\x0c"                            # MOV (12, SP), d1 (restore h)
    s += bytes([0xca, (bl_byte - len(s)) & 0xFF])
    bl_next_row = len(s)
    s += b"\x5c\x04"                            # MOV (4, SP), a0 (reload dst_row: 0x5c = a0!)
    s += b"\xf1\x68"                            # ADD d2, a0 (dst_row += stride)
    s += b"\x29\xff"                            # ADD -1, d1 (h--)
    s += bytes([0xca, (bl_row - len(s)) & 0xFF])
    bl_done = len(s)
    s += b"\xf8\xfe\x10"                        # ADD 16, SP
    s += b"\xdf\x00\x00"                        # RET [], 0
    s[b_bl_done + 1] = rel8(b_bl_done, bl_done, "blit/done")
    s[b_bl_next + 1] = rel8(b_bl_next, bl_next_row, "blit/next_row")
    s[b_bl_nz + 1] = rel8(b_bl_nz, bl_bits, "blit/bits")
    s[b_bl_sk + 1] = rel8(b_bl_sk, bl_bit_skip, "blit/bit_skip")
    buf.extend(s)
    align4()

    # =========================================================================
    # Helper 3: draw_card_into_buf(a2=buf_origin (top-left of card!), d2=stride,
    #                              d0=slot, a0=name_ptr)
    # Note: MN103 CALL stores return PC at (0, SP), so locals start at (4, SP)!
    # =========================================================================
    va_draw_one = base_va + len(buf)
    s = bytearray()
    # 24B frame: (0,SP)=CALL ret slot, 4=slot, 8=name_ptr, 12=loop_i, 16=name_len, 20=cur_x
    s += b"\xf8\xfe\xe8"                        # ADD -24, SP
    s += b"\x42\x04"                            # MOV d0, (4, SP)  (slot 0..7)
    s += b"\x43\x08"                            # MOV a0, (8, SP)  (name_ptr)

    def emit_rect(rx, ry, rw, rh, col):
        # a0 = a2 + ry*stride + rx
        nonlocal s
        if ry == 0:
            s += b"\x98"                        # MOV a2, a0
        else:
            s += b"\x2c" + struct.pack("<H", ry) # MOV ry, d0
            s += b"\xf2\x48"                    # MUL d2, d0 (src=2, dst=0 -> 0x48)
            s += b"\x98\xf1\x60"                # MOV a2, a0; ADD d0, a0
        if rx > 0:
            s += b"\xfa\xd0" + struct.pack("<H", rx) # ADD rx, a0
        s += b"\x2c" + struct.pack("<H", rw)    # MOV rw, d0
        s += b"\x2d" + struct.pack("<H", rh)    # MOV rh, d1
        s += bytes([0x8f, col])                 # MOV col, d3
        s += _call32(va_draw_one + len(s), va_fill_rect, 0x00, 0x00)

    def emit_bmp(rx, ry, bmp_va, rb, rh, col):
        nonlocal s
        if ry == 0:
            s += b"\x98"
        else:
            s += b"\x2c" + struct.pack("<H", ry)
            s += b"\xf2\x48"
            s += b"\x98\xf1\x60"
        if rx > 0:
            s += b"\xfa\xd0" + struct.pack("<H", rx)
        s += b"\xfc\xdd" + struct.pack("<I", bmp_va) # MOV bmp_va, a1
        s += bytes([0x80, rb])                  # MOV rb, d0
        s += bytes([0x85, rh])                  # MOV rh, d1
        s += bytes([0x8f, col])                 # MOV col, d3
        s += _call32(va_draw_one + len(s), va_blit, 0x00, 0x00)

    # 1. Main Obsidian Translucent Glass body (with 2px chamfered rounded corners!)
    emit_rect(2, 0, CARD_W - 4, CARD_H, COL_GLASS)
    emit_rect(0, 2, 2, CARD_H - 4, COL_GLASS)
    emit_rect(CARD_W - 2, 2, 2, CARD_H - 4, COL_GLASS)
    # 2. Deep Charcoal Header Strip (y=2..30)
    emit_rect(2, 2, CARD_W - 4, 28, COL_HEADER)
    # 3. Sleek 1px Translucent White Border (sides + bottom) & 2px Top Accent Bar (Yellow if ON, Gray if OFF!)
    emit_rect(2, CARD_H - 1, CARD_W - 4, 1, COL_BORDER) # Bottom border
    emit_rect(0, 2, 1, CARD_H - 4, COL_BORDER)          # Left border
    emit_rect(CARD_W - 1, 2, 1, CARD_H - 4, COL_BORDER) # Right border
    # 4. Subtle Slate Divider between header and main title
    emit_rect(12, 30, CARD_W - 24, 1, COL_SLATE)
    # 5. Header Left: Top accent bar + [ LUT ] Pill (Yellow+Black if ON, Gray+White if OFF!) + '实时胶片 LUT'
    s += b"\x58\x04\xa0\x08"                            # MOV (4, SP), d0 (slot); CMP 8, d0
    b_is_off = len(s); s += b"\xc2\x00"                 # BGE is_off_chrome (slot >= 8 -> OFF!)
    emit_rect(2, 0, CARD_W - 4, 2, COL_AMBER)
    emit_rect(14, 7, 36, 16, COL_AMBER)
    emit_bmp(16, 8, va_pill, assets["pill"][3], assets["pill"][2], COL_BLACK)
    b_chrome_dn = len(s); s += b"\xca\x00"            # BRA chrome_done
    is_off_chrome = len(s)
    s[b_is_off + 1] = (is_off_chrome - b_is_off) & 0xFF
    emit_rect(2, 0, CARD_W - 4, 2, COL_GRAY)
    emit_rect(14, 7, 36, 16, COL_GRAY)
    emit_bmp(16, 8, va_pill, assets["pill"][3], assets["pill"][2], COL_WHITE)
    # Override name_ptr with "OFF (Stock)" when OFF!
    s += b"\xfc\xdc" + struct.pack("<I", va_off_str)    # MOV va_off_str, a0
    s += b"\x43\x08"                                    # MOV a0, (8, SP)
    chrome_done = len(s)
    s[b_chrome_dn + 1] = (chrome_done - b_chrome_dn) & 0xFF
    emit_bmp(58, 7, va_hdr, assets["hdr"][3], assets["hdr"][2], COL_SILVER)

    # 6. Header Right: 8 Slot Indicator Pills (x = 266 + i*18, y = 12)
    #    Active slot = glowing amber (14x6), Inactive = metallic gray (10x4)
    s += b"\x00\x42\x0c"                        # CLR d0; MOV d0, (12, SP) (i = 0)
    dot_loop = len(s)
    s += b"\x58\x0c"                            # MOV (12, SP), d0 (i)
    s += b"\xa0\x08"                            # CMP 8, d0
    b_dot_done = len(s); s += b"\xc8\x00"       # BEQ dot_done
    # Compute x = 266 + i*18 in d1 -> add to a2 + 12*stride
    s += b"\x85\x12\xf2\x44"                    # MOV 18, d1; MUL d1, d0 (d0 = i*18)
    s += b"\xfa\xc0\x0a\x01"                    # ADD 266, d0 (x)
    s += b"\x98\xf1\x60"                        # MOV a2, a0; ADD d0, a0 (a0 = a2 + x)
    s += b"\x80\x0c\xf2\x48"                    # MOV 12, d0; MUL d2, d0 (12 * stride)
    s += b"\xf1\x60"                            # ADD d0, a0 (a0 = a2 + 12*stride + x)
    # Compare i == slot
    s += b"\x58\x0c"                            # MOV (12, SP), d0 (i)
    s += b"\x59\x04"                            # MOV (4, SP), d1 (slot)
    s += b"\xf1\x04"                            # SUB d1, d0 (sets Z if i == slot)
    b_dot_act = len(s); s += b"\xc8\x00"        # BEQ dot_active
    # Inactive pill: offset (+2, +1), 10x4, COL_GRAY
    s += b"\x20\x02\xf1\x68"                    # ADD 2, a0; ADD stride, a0
    s += b"\x80\x0a\x85\x04"                    # w=10, h=4
    s += bytes([0x8f, COL_GRAY])
    b_dot_draw = len(s); s += b"\xca\x00"       # BRA dot_draw
    dot_active = len(s)
    s[b_dot_act + 1] = (dot_active - b_dot_act) & 0xFF
    s += b"\x80\x0e\x85\x06"                    # w=14, h=6
    s += bytes([0x8f, COL_AMBER])
    dot_draw = len(s)
    s[b_dot_draw + 1] = (dot_draw - b_dot_draw) & 0xFF
    s += _call32(va_draw_one + len(s), va_fill_rect, 0x00, 0x00)
    s += b"\x58\x0c\x28\x01\x42\x0c"            # i++
    s += bytes([0xca, (dot_loop - len(s)) & 0xFF])
    dot_done = len(s)
    s[b_dot_done + 1] = (dot_done - b_dot_done) & 0xFF

    # 7. Flanking Warm Amber Arrows (◀ @ x=22, ▶ @ x=386, y=44)
    emit_bmp(22, 44, va_arr_l, assets["arr_l"][3], assets["arr_l"][2], COL_AMBER)
    emit_bmp(386, 44, va_arr_r, assets["arr_r"][3], assets["arr_r"][2], COL_AMBER)

    # 8. Footer Chinese Hint ('拨盘 / 左右 切换 · 半按快门 / OK 确认' @ x=54, y=74)
    emit_bmp(54, 74, va_ftr, assets["ftr"][3], assets["ftr"][2], COL_SILVER)

    # 9. Dynamic Centered Full Mixed-Case LUT Name from SD card (y=41, 12x22 bold white!)
    #    If name_ptr[5] == '|', skip past '|' to display full name!
    s += b"\x5c\x08"                            # MOV (8, SP), a0 (name_ptr)
    s += b"\xf8\x40\x05"                        # MOVBU (5, a0), d0
    s += b"\xa0\x7c"                            # CMP '|', d0
    b_np = len(s); s += b"\xc9\x00"             # BNE no_pipe
    s += b"\x20\x06\x43\x08"                    # ADD 6, a0; MOV a0, (8, SP)
    no_pipe = len(s)
    s[b_np + 1] = (no_pipe - b_np) & 0xFF
    # Measure strlen (max 24 chars)
    s += b"\x00"                                # CLR d0 (len = 0)
    len_lp = len(s)
    s += b"\xa0\x18"                            # CMP 24, d0
    b_ldn1 = len(s); s += b"\xc8\x00"           # BEQ len_done
    s += b"\xf0\x44"                            # MOVBU (a0), d1
    s += b"\xa5\x00"                            # CMP 0, d1
    b_ldn2 = len(s); s += b"\xc8\x00"           # BEQ len_done
    s += b"\x20\x01\x28\x01"                    # a0++; d0++
    s += bytes([0xca, (len_lp - len(s)) & 0xFF])
    len_done = len(s)
    s[b_ldn1 + 1] = (len_done - b_ldn1) & 0xFF
    s[b_ldn2 + 1] = (len_done - b_ldn2) & 0xFF
    s += b"\x42\x10"                            # MOV d0, (16, SP) (save len)
    # Compute start_x = (420 - len*12) >> 1 = 210 - len*6
    s += b"\x85\x06\xf2\x44"                    # MOV 6, d1; MUL d1, d0 (len * 6)
    s += b"\xf2\x30\xfa\xc0\xd3\x00"            # NOT d0; ADD 211, d0 (= 210 - len*6)
    s += b"\x42\x14"                            # MOV d0, (20, SP) (cur_x)
    s += b"\x00\x42\x0c"                        # CLR d0; MOV d0, (12, SP) (char idx = 0)
    ch_lp = len(s)
    s += b"\x58\x0c\x59\x10\xf1\x04"            # d0 = idx; d1 = len; SUB d1, d0
    b_ch_dn = len(s); s += b"\xc8\x00"          # BEQ ch_done
    # Load char ch = name_ptr[idx]
    s += b"\x5c\x08\x58\x0c\xf1\x60"            # a0 = name_ptr + idx
    s += b"\xf0\x40"                            # MOVBU (a0), d0 (ch)
    s += b"\xa0\x20"                            # CMP 0x20, d0
    b_ch_sk1 = len(s); s += b"\xc0\x00"         # BLT ch_next
    s += b"\xa0\x7e"                            # CMP 0x7E, d0
    b_ch_sk2 = len(s); s += b"\xc1\x00"         # BGT ch_next
    s += b"\x28\xe0"                            # ADD -32, d0 (ch - 0x20)
    s += b"\x85\x2c\xf2\x44"                    # MOV 44, d1; MUL d1, d0 (glyph offset)
    s += b"\xfc\xdd" + struct.pack("<I", va_ascii) # MOV va_ascii, a1
    s += b"\xf1\x61"                            # ADD d0, a1 (src=0, dst=1 -> 0x61)
    # Compute dst = a2 + 41*stride + cur_x
    s += b"\x80\x29\xf2\x48"                    # MOV 41, d0; MUL d2, d0 (41 * stride)
    s += b"\x98\xf1\x60"                        # MOV a2, a0; ADD d0, a0
    s += b"\x58\x14\xf1\x60"                    # MOV (20, SP), d0 (cur_x); ADD d0, a0
    s += bytes([0x80, ASCII_STRIDE, 0x85, ASCII_H, 0x8f, COL_WHITE])
    s += _call32(va_draw_one + len(s), va_blit, 0x00, 0x00)
    ch_next = len(s)
    s[b_ch_sk1 + 1] = (ch_next - b_ch_sk1) & 0xFF
    s[b_ch_sk2 + 1] = (ch_next - b_ch_sk2) & 0xFF
    s += b"\x58\x14\x28\x0c\x42\x14"            # cur_x += 12
    s += b"\x58\x0c\x28\x01\x42\x0c"            # idx++
    s += bytes([0xca, (ch_lp - len(s)) & 0xFF])
    ch_done = len(s)
    s[b_ch_dn + 1] = (ch_done - b_ch_dn) & 0xFF

    s += b"\xf8\xfe\x18"                        # ADD 24, SP
    s += b"\xdf\x00\x00"                        # RET [], 0
    for b_idx, tgt, tag in [
        (b_is_off, is_off_chrome, "draw_one/is_off"),
        (b_chrome_dn, chrome_done, "draw_one/chrome_done"),
        (b_dot_done, dot_done, "draw_one/dot_done"),
        (b_dot_act, dot_active, "draw_one/dot_active"),
        (b_dot_draw, dot_draw, "draw_one/dot_draw"),
        (b_np, no_pipe, "draw_one/no_pipe"),
        (b_ldn1, len_done, "draw_one/len_done1"),
        (b_ldn2, len_done, "draw_one/len_done2"),
        (b_ch_dn, ch_done, "draw_one/ch_done"),
        (b_ch_sk1, ch_next, "draw_one/ch_next1"),
        (b_ch_sk2, ch_next, "draw_one/ch_next2"),
    ]:
        s[b_idx + 1] = rel8(b_idx, tgt, tag)
    buf.extend(s)
    align4()

    # =========================================================================
    # Helper 4: get_osd1_geom() -> returns a2 = card_origin_buf1, a3 = card_origin_buf2 (or 0), d2 = stride
    # Reads ONLY static uncached DRAM (0xa26d3cf4 = stock OSD1 active buffer pointer,
    # 0xa26d3ce4 = EVF active flag). ZERO VSC MMIO (0x9c00xxxx) reads — 100% real-hardware safe!
    # =========================================================================
    va_geom = base_va + len(buf)
    s = bytearray()
    s += b"\xfc\xa2\xf4\x3c\x6d\xa2"            # MOV (0xa26d3cf4), a2 (stock OSD1 front buf VA!)
    # Safety guard: a2 MUST be valid uncached DRAM (0xa0000000..0xbfffffff)!
    s += b"\xf1\xd8"                            # MOV a2, d0
    s += b"\xfc\xe0\x00\x00\x00\xe0"            # AND 0xE0000000, d0
    s += b"\xfc\xc8\x00\x00\x00\xa0"            # CMP 0xA0000000, d0
    b_bad0 = len(s); s += b"\xc9\x00"           # BNE geom_bad
    # Stride is always STRIDE (0x0480 = 18*64) on both TFT (720x480) and EVF (1024x768)
    s += b"\x2e" + struct.pack("<H", STRIDE)    # MOV STRIDE, d2
    # Compute sibling buffer a3: OSD1_BUF_B <-> OSD1_BUF_A
    s += b"\xf1\xd8"                            # MOV a2, d0
    s += b"\xfc\xc8" + struct.pack("<I", OSD1_BUF_B)   # CMP OSD1_BUF_B, d0
    b_is_e5 = len(s); s += b"\xc8\x00"          # BEQ is_e5
    s += b"\xfc\xc8" + struct.pack("<I", OSD1_BUF_A)   # CMP OSD1_BUF_A, d0
    b_is_ca = len(s); s += b"\xc8\x00"          # BEQ is_ca
    s += b"\x00\xf1\xe3"                        # CLR d0; MOV d0, a3 (a3 = 0)
    b_got_a3 = len(s); s += b"\xca\x00"         # BRA got_a3
    is_e5 = len(s)
    s[b_is_e5 + 1] = (is_e5 - b_is_e5) & 0xFF
    s += b"\xfc\xdf" + struct.pack("<I", OSD1_BUF_A)   # MOV OSD1_BUF_A, a3
    b_got_a3_2 = len(s); s += b"\xca\x00"
    is_ca = len(s)
    s[b_is_ca + 1] = (is_ca - b_is_ca) & 0xFF
    s += b"\xfc\xdf" + struct.pack("<I", OSD1_BUF_B)   # MOV OSD1_BUF_B, a3
    got_a3 = len(s)
    s[b_got_a3 + 1] = (got_a3 - b_got_a3) & 0xFF
    s[b_got_a3_2 + 1] = (got_a3 - b_got_a3_2) & 0xFF
    # Card X = CARD_X (logical OSD1 coordinate space is 720x480 on BOTH LCD and EVF; VSC scales EVF!)
    s += b"\x2c" + struct.pack("<H", CARD_X)     # MOV CARD_X, d0
    s += b"\x2d" + struct.pack("<H", CARD_Y)    # MOV CARD_Y, d1
    s += b"\xf2\x49"                            # MUL d2, d1 (CARD_Y * STRIDE)
    s += b"\xe4"                                # ADD d1, d0 (card_off = CARD_Y*STRIDE + CARD_X)
    s += b"\xf1\x62"                            # ADD d0, a2
    s += b"\xbf\x00"                            # CMP 0, a3
    b_no_a3 = len(s); s += b"\xc8\x00"          # BEQ no_a3
    s += b"\xf1\x63"                            # ADD d0, a3
    no_a3 = len(s)
    s[b_no_a3 + 1] = (no_a3 - b_no_a3) & 0xFF
    s += b"\xdf\x00\x00"                        # RET [], 0
    geom_bad = len(s)
    assert 0 < geom_bad - b_bad0 < 127, f"geom_bad branch overflow: {geom_bad - b_bad0}"
    s[b_bad0 + 1] = (geom_bad - b_bad0) & 0xFF
    s += b"\x00\xf1\xe2\xf1\xe3"                # a2 = 0, a3 = 0
    s += b"\xdf\x00\x00"                        # RET [], 0
    buf.extend(s)
    align4()

    # =========================================================================
    # Helper 5: program_amber_palette()
    # Programs unused OSD1 palette slot 20 (0x14) in BOTH VSC banks to the NOVA amber accent.
    # Shared by va_draw_card / va_draw_buf so the MMIO sequence exists exactly once.
    # Clobbers d0 only.
    # =========================================================================
    va_pal = base_va + len(buf)
    s = bytearray()
    s += b"\xfc\xcc\xd5\x07\x7f\x1f"            # MOV 0x1f7f07d5, d0
    s += b"\xfc\x81\x50\x08\x00\x9c"            # MOV d0, (0x9c000850)  (OSD1 bank 0, idx 20)
    s += b"\xfc\x81\x50\x0a\x00\x9c"            # MOV d0, (0x9c000a50)  (OSD1 bank 1, idx 20)
    s += b"\xdf\x00\x00"                        # RET [], 0
    buf.extend(s)
    align4()

    # =========================================================================
    # Helper 6: fb_name(d0=slot) -> a0 = built-in fallback name ptr
    # Used by every caller that cannot guarantee a live SD QLU40.BIN bank, so the card
    # NEVER dereferences a null bank_ptr / chunk2 and NEVER renders a blank name row.
    # d0 >= 8 (the "OFF" pseudo-slot) returns "OFF (Stock)".
    # Preserves d0..d3 and a1..a3; only a0 is written.
    # =========================================================================
    va_fb_name = base_va + len(buf)
    s = bytearray()
    s += b"\xf8\xfe\xe0"                        # ADD -32, SP
    s += b"\x42\x00\x46\x04\x4a\x08\x4e\x0c"    # save d0..d3
    s += b"\x47\x10\x4b\x14\x4f\x18"            # save a1..a3
    s += b"\xa0\x08"                            # CMP 8, d0
    b_fb_off = len(s); s += b"\xc2\x00"         # BGE fb_off
    s += b"\x85\x10"                            # MOV 16, d1 (FB_STRIDE)
    s += b"\xf2\x44"                            # MUL d1, d0  (d0 = slot * 16)
    s += b"\xfc\xdc" + struct.pack("<I", va_fb_names)  # MOV va_fb_names, a0
    s += b"\xf1\x60"                            # ADD d0, a0
    b_fb_ret = len(s); s += b"\xca\x00"         # BRA fb_ret
    fb_off = len(s)
    s += b"\xfc\xdc" + struct.pack("<I", va_off_str)   # MOV va_off_str, a0
    fb_ret = len(s)
    s += b"\x58\x00\x59\x04\x5a\x08\x5b\x0c"    # restore d0..d3
    s += b"\x5d\x10\x5e\x14\x5f\x18"            # restore a1..a3
    s += b"\xf8\xfe\x20"                        # ADD 32, SP
    s += b"\xdf\x00\x00"                        # RET [], 0
    s[b_fb_off + 1] = rel8(b_fb_off, fb_off, "fb_name/off")
    s[b_fb_ret + 1] = rel8(b_fb_ret, fb_ret, "fb_name/ret")
    buf.extend(s)
    align4()

    # =========================================================================
    # Public Entry 1: va_draw_card(d0=slot, a0=name_ptr)
    # Preserves ALL registers (d0..d3, a0..a3)! Leaves (0, SP) free for CALL ret!
    # =========================================================================
    va_draw_card = base_va + len(buf)
    s = bytearray()
    # Save d0..d3, a0..a3 at (4, SP)..(32, SP) (36B frame; (0, SP) reserved for CALL!)
    s += b"\xf8\xfe\xdc"                        # ADD -36, SP
    s += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"    # save d0..d3
    s += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"    # save a0..a3
    # Program unused OSD1 palette slot 20 (0x14) in both VSC banks (shared helper)
    s += _call32(va_draw_card + len(s), va_pal, 0x00, 0x00)
    s += _call32(va_draw_card + len(s), va_geom, 0x00, 0x00)
    s += b"\xba\x00"                            # CMP 0, a2
    b_dc_end = len(s); s += b"\xc8\x00"         # BEQ dc_end
    # Draw into buf1 (a2)
    s += b"\x58\x04\x5c\x14"                    # reload d0=slot, a0=name_ptr
    s += _call32(va_draw_card + len(s), va_draw_one, 0x00, 0x00)
    # Draw into buf2 (a3) if non-zero
    s += b"\xbf\x00"                            # CMP 0, a3
    b_dc_end2 = len(s); s += b"\xc8\x00"        # BEQ dc_end
    s += b"\x9e"                                # MOV a3, a2 (0x90 | 3<<2 | 2 = 0x9e)
    s += b"\x58\x04\x5c\x14"                    # reload d0=slot, a0=name_ptr
    s += _call32(va_draw_card + len(s), va_draw_one, 0x00, 0x00)
    dc_end = len(s)
    s[b_dc_end + 1] = (dc_end - b_dc_end) & 0xFF
    s[b_dc_end2 + 1] = (dc_end - b_dc_end2) & 0xFF
    s += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"    # restore d0..d3
    s += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"    # restore a0..a3
    s += b"\xf8\xfe\x24"                        # ADD 36, SP
    s += b"\xdf\x00\x00"                        # RET [], 0
    buf.extend(s)
    align4()

    # =========================================================================
    # Public Entry 1b: va_draw_buf(d0=slot, a0=name_ptr, a2=raw_buf_va)
    # Draws directly into caller-supplied OSD1 buffer `a2` (e.g. `d0` at 0x601a9a24 flip!).
    # Works with ANY real-hardware OSD1 buffer address (0x8xxxxxxx or 0xAxxxxxxx -> uncached).
    # Preserves ALL registers (d0..d3, a0..a3)!
    # =========================================================================
    va_draw_buf = base_va + len(buf)
    s = bytearray()
    s += b"\xf8\xfe\xdc"                        # ADD -36, SP
    s += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"    # save d0..d3
    s += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"    # save a0..a3
    # Validate a2 is DRAM (0x80000000..0xbfffffff) and force uncached (|= 0x20000000)
    s += b"\xf1\xd8"                            # MOV a2, d0
    s += b"\xfc\xe0\x00\x00\x00\xc0"            # AND 0xC0000000, d0
    s += b"\xfc\xc8\x00\x00\x00\x80"            # CMP 0x80000000, d0
    b_db_end = len(s); s += b"\xc9\x00"         # BNE db_end
    s += b"\xf1\xd8"                            # MOV a2, d0
    s += b"\xfc\xe4\x00\x00\x00\x20"            # OR 0x20000000, d0 (ensure uncached KSEG1!)
    s += b"\xf1\xe2"                            # MOV d0, a2
    # Program unused OSD1 palette slot 20 (0x14) in both VSC banks (shared helper)
    s += _call32(va_draw_buf + len(s), va_pal, 0x00, 0x00)
    # Offset a2 += CARD_Y * STRIDE + CARD_X
    s += b"\x2e\x80\x04"                        # MOV STRIDE, d2 (1152)
    s += b"\xfc\xcc" + struct.pack("<I", CARD_Y * STRIDE + CARD_X)  # MOV card_off, d0
    s += b"\xf1\x62"                            # ADD d0, a2 (card top-left in target buf!)
    s += b"\x58\x04\x5c\x14"                    # reload d0=slot, a0=name_ptr
    s += _call32(va_draw_buf + len(s), va_draw_one, 0x00, 0x00)
    db_end = len(s)
    assert 0 < db_end - b_db_end < 127
    s[b_db_end + 1] = (db_end - b_db_end) & 0xFF
    s += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    s += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    s += b"\xf8\xfe\x24"
    s += b"\xdf\x00\x00"
    buf.extend(s)
    align4()

    # =========================================================================
    # Public Entry 2: va_clear_card()
    # Clears the 420x96 card rect to COL_TRANS (0x1F) on both OSD1 buffers.
    # Preserves ALL registers (d0..d3, a0..a3)! Leaves (0, SP) free for CALL ret!
    # =========================================================================
    va_clear_card = base_va + len(buf)
    s = bytearray()
    s += b"\xf8\xfe\xdc"                        # ADD -36, SP
    s += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"    # save d0..d3
    s += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"    # save a0..a3
    s += _call32(va_clear_card + len(s), va_geom, 0x00, 0x00)
    s += b"\xba\x00"                            # CMP 0, a2
    b_cc_end = len(s); s += b"\xc8\x00"         # BEQ cc_end
    s += b"\x98"                                # MOV a2, a0
    s += b"\x2c" + struct.pack("<H", CARD_W)
    s += b"\x2d" + struct.pack("<H", CARD_H)
    s += bytes([0x8f, COL_TRANS])
    s += _call32(va_clear_card + len(s), va_fill_rect, 0x00, 0x00)
    s += b"\xbf\x00"                            # CMP 0, a3
    b_cc_end2 = len(s); s += b"\xc8\x00"        # BEQ cc_end
    s += b"\x9c"                                # MOV a3, a0
    s += b"\x2c" + struct.pack("<H", CARD_W)
    s += b"\x2d" + struct.pack("<H", CARD_H)
    s += bytes([0x8f, COL_TRANS])
    s += _call32(va_clear_card + len(s), va_fill_rect, 0x00, 0x00)
    cc_end = len(s)
    s[b_cc_end + 1] = (cc_end - b_cc_end) & 0xFF
    s[b_cc_end2 + 1] = (cc_end - b_cc_end2) & 0xFF
    s += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"    # restore d0..d3
    s += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"    # restore a0..a3
    s += b"\xf8\xfe\x24"                        # ADD 36, SP
    s += b"\xdf\x00\x00"                        # RET [], 0
    buf.extend(s)
    align4()

    return bytes(buf), va_draw_card, va_clear_card, va_draw_buf, va_fb_name


if __name__ == "__main__":
    payload, v_draw, v_clr, v_dbuf, v_fb = assemble_nova_lut_card(0x60247500)
    print(f"NOVA LUT Card payload: {len(payload)} bytes "
          f"(draw=0x{v_draw:08x}, clear=0x{v_clr:08x}, draw_buf=0x{v_dbuf:08x}, fb_name=0x{v_fb:08x})")
    print(f"  payload end = 0x{0x60247500 + len(payload):08x}")

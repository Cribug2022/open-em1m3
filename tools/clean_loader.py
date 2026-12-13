#!/usr/bin/env python3
"""Zero-LUT Clean SD Plugin Loader & CoreAPI for Olympus E-M1 Mark III (E139 v1.6).

Base Firmware Architecture (100% Zero LUT in Base Firmware):
  - Fixed 32KB Cache-Line-aligned RAM slot `g_plugin_ram`   @ 0x60580000..0x60588000
  - Fixed 32KB Cache-Line-aligned RAM slot `g_profiles_ram` @ 0x60588000..0x60590000
    (Both verified 100% unused 0xFF inside Section 2's 107KB static cave — zero BSS collision!)
  - Read-only `CoreAPI` (64B) @ 0x60249C00 + zero-initialized `CoreState` (64B) @ 0x60249D00
    + 32B CCM mirror @ 0x60249D40 (all inside Bank 1 < 0x6024A000, guaranteed boot-loaded!)
  - Physical Anti-Brick Fuse:
      * Holding/pressing MENU (0x02000089) or PLAY (0x02000087) during boot sets
        `safe_mode_bypass = 1` and skips plugin loading completely.
      * Missing/corrupt `SD:/PLUGINS/lut_plugin.bin` (magic "EM13PLG1", len <= 32KB, IEEE CRC32)
        silently skips loading, leaving 100% pure stock camera behavior.
  - Mandatory MN10300 Cache Sync: calls native `K_CFLUSH` (0x6006A6FE: D-Cache Flush + I-Cache
    Invalidate) after `fread` into `g_plugin_ram` and BEFORE jumping to `plg_init`.
  - All hook trampolines save/restore d0..d3 & a0..a3 with stack frames <= 64B (<< 256B limit).
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
from mn103 import mn103  # noqa: E402

# Fixed RAM & Bank 1 addresses
G_PLUGIN_RAM       = 0x60580000  # 32KB (0x8000), 32B Cache-Line aligned
G_PROFILES_RAM     = 0x60588000  # 32KB (0x8000), 32B Cache-Line aligned
G_RAM_SLOT_SIZE    = 0x8000

G_CORE_API_ADDR    = 0x60249C00  # 64B read-only CoreAPI table (Bank 1)
G_CORE_STATE_ADDR  = 0x60249D00  # 64B zero-initialized CoreState (Bank 1)
G_CCM_MIRROR_ADDR  = 0x60249D40  # 32B active CCM mirror (Bank 1)

# Native E-M1 Mark III (E139 v1.6) stock firmware addresses
FN_FOPEN           = 0x6066CBC3
FN_FCLOSE          = 0x6066CBCC
FN_FREAD           = 0x6066CD52
FN_FTELL           = 0x6066CDE0
FN_FSEEK           = 0x6066CE4A
FN_FWRITE          = 0x6066CEBE
FN_K_CFLUSH        = 0x6006A6FE  # Native whole D-Cache Flush + I-Cache Invalidate

OSD1_BUF_A         = 0xAFCA0000
OSD1_BUF_B         = 0xAFE50000
OSD1_STRIDE        = 1152

# Minimalist Carousel HUD clear band (W=432 @ X=144, H=58 @ Y=332)
HUD_X, HUD_Y, HUD_W, HUD_H = 144, 332, 432, 58

# Unused OSD1 VSC palette slots 0x14..0x17 (AYCbCr: (alpha5<<24)|(Cr<<16)|(Cb<<8)|Y)
PAL_AMBER_E5A93C   = 0x1F9848AF  # #E5A93C warm amber-gold (alpha 31/31)
PAL_BG_111111_A78  = 0x18808011  # #111111 translucent charcoal (~78% alpha = 24/31)
PAL_BORDER_333333  = 0x1F808033  # #333333 dark metallic gray 1px border (alpha 31/31)
PAL_GRAY_7A7A80    = 0x1F80837B  # #7A7A80 cool mid-gray secondary text (alpha 31/31)


def _rel8(branch_idx: int, target_idx: int, tag: str) -> int:
    d = target_idx - branch_idx
    assert -128 <= d <= 127, f"{tag}: rel8 disp {d} out of range"
    return d & 0xFF


def _mov32_d(reg: int, val: int) -> bytes:
    return bytes([0xFC, 0xCC + reg]) + struct.pack("<I", val & 0xFFFFFFFF)


def _mov32_a(reg: int, val: int) -> bytes:
    return bytes([0xFC, 0xDC + reg]) + struct.pack("<I", val & 0xFFFFFFFF)


def _jmp32(src_va: int, dst_va: int) -> bytes:
    return b"\xdc" + struct.pack("<i", dst_va - src_va)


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


def install_clean_plugin_loader(img: bytearray, base: int, alloc_s1, alloc_b1, log=print) -> dict:
    """Install ONLY the Zero-LUT generic SD plugin loader + CoreAPI + 2 minimal hooks."""
    # 0. Verify both 32KB RAM slots are 100% free 0xFF in pure stock E139 v1.6
    for name, va in (("g_plugin_ram", G_PLUGIN_RAM), ("g_profiles_ram", G_PROFILES_RAM)):
        assert (va & 31) == 0, f"{name} @ 0x{va:08x} not 32-byte aligned"
        off = va - base
        assert all(b == 0xFF for b in img[off:off + G_RAM_SLOT_SIZE]), f"{name} not free 0xFF"

    # Verify Bank 1 CoreAPI & CoreState (0x60249C00..0x60249E00) are free 0xFF & zero-init CoreState
    api_off = G_CORE_API_ADDR - base
    st_off = G_CORE_STATE_ADDR - base
    assert all(b == 0xFF for b in img[api_off:api_off + 0x200]), "Bank1 CoreAPI/State not free 0xFF"
    img[st_off:st_off + 96] = b"\x00" * 96  # CoreState (64B) + CCM mirror (32B) = all 0 at boot!

    # 1. String literals (file modes & plugin path fallback list)
    va_mode_rb = alloc_b1.take("str_rb", b"rb\x00\x00", align=4)
    va_mode_wb = alloc_b1.take("str_wb", b"wb\x00\x00", align=4)
    va_plugin_paths = alloc_b1.take(
        "str_plg_paths",
        b"C:\\PLUGINS\\lut_plugin.bin\x00"
        b"C:\\PLUGINS\\LUTPLG.BIN\x00"
        b"D:\\PLUGINS\\lut_plugin.bin\x00"
        b"D:\\PLUGINS\\LUTPLG.BIN\x00\x00",
        align=4,
    )

    # 2. va_core_crc32(a0 = buf, d0 = len, d1 = zero_field_off) -> d0 = IEEE CRC32
    #    Stack frame: 32 bytes (<< 256B limit). Preserves d2, d3, a2, a3.
    c = bytearray()
    c += b"\xf8\xfe\xe0"                             # ADD -32, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x42\x14\x46\x18"                         # (20)=len, (24)=zero_off
    c += b"\x92\x08"                                 # a2=buf, d2=0
    c += _mov32_d(3, 0xFFFFFFFF)                     # d3 = crc
    crc_byte_lp = len(c)
    c += b"\x58\x14\xa8"                             # d0=len; CMP d2, d0
    b_cdone = len(c); c += b"\xc7\x00"               # BLS crc_done
    c += b"\x59\x18\xa6"                             # d1=zero_off; CMP d1, d2
    b_rdb1 = len(c); c += b"\xc4\x00"                # BLO read_byte
    c += b"\x29\x04\xa6"                             # d1+=4; CMP d1, d2
    b_rdb2 = len(c); c += b"\xc6\x00"                # BHS read_byte
    c += b"\x00"                                     # CLR d0 (zeroed crc32 field)
    b_xor = len(c); c += b"\xca\x00"
    read_byte = len(c)
    c += b"\xf0\x42"                                 # MOVBU (a2), d0
    do_xor = len(c)
    c += b"\xf2\x23\x85\x08"                         # XOR d0, d3; d1 = 8
    crc_bit_lp = len(c)
    c += b"\x8c\xf8\xc7\x01\xf8\xec\x01"             # d0=d3; LSR 1,d3; BTST 1,d0
    b_nopoly = len(c); c += b"\xc8\x00"
    c += _mov32_d(0, 0xEDB88320) + b"\xf2\x23"
    no_poly = len(c)
    c += b"\x29\xff\xa5\x00"
    b_bitbk = len(c); c += b"\xc9\x00"
    c += b"\x49\x48"                                 # INC a2; INC d2
    b_bytebk = len(c); c += b"\xca\x00"
    crc_done = len(c)
    c += _mov32_d(0, 0xFFFFFFFF) + b"\xf2\x23\x8c"   # crc ^= 0xFFFFFFFF; d0 = crc
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x20\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_cdone, crc_done, "crc/done"), (b_rdb1, read_byte, "crc/r1"),
        (b_rdb2, read_byte, "crc/r2"), (b_xor, do_xor, "crc/xor"),
        (b_nopoly, no_poly, "crc/np"), (b_bitbk, crc_bit_lp, "crc/bb"),
        (b_bytebk, crc_byte_lp, "crc/by"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_core_crc32 = alloc_b1.take("core_crc32", c, align=4)
    _audit_decode(bytes(c), va_core_crc32, "core_crc32")

    # 3. va_core_memcpy(a0 = dst, a1 = src, d0 = len)
    #    Stack frame: 0B. Preserves d2, d3, a2, a3.
    c = bytearray()
    mc_lp = len(c)
    c += b"\xa0\x00"
    b_mc_done = len(c); c += b"\xc8\x00"
    c += b"\xf0\x45\xf0\x54"                         # MOVBU (a1), d1; MOVBU d1, (a0)
    c += b"\x45\x41\x28\xff"                         # INC a1; INC a0; ADD -1, d0
    b_mc_bk = len(c); c += b"\xca\x00"
    mc_done = len(c)
    c += b"\xdf\x00\x00"
    c[b_mc_done + 1] = _rel8(b_mc_done, mc_done, "mc/done")
    c[b_mc_bk + 1] = _rel8(b_mc_bk, mc_lp, "mc/bk")
    va_core_memcpy = alloc_b1.take("core_memcpy", c, align=4)
    _audit_decode(bytes(c), va_core_memcpy, "core_memcpy")

    # 4. va_core_read_file(a0 = path_list, a1 = dst_buf, d0 = max_len) -> d0 = bytes_read
    #    Stack frame: 36B. Preserves d2, d3, a2, a3.
    c = bytearray()
    c += b"\xf8\xfe\xdc"                             # ADD -36, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x47\x14\x42\x18\x92"                     # (20)=dst, (24)=max_len, a2=path_list
    rd_try = len(c)
    c += b"\xf0\x42\xa0\x00"
    b_rd_end = len(c); c += b"\xc8\x00"
    c += b"\x4b\x1c\x98"                             # (28)=cur_path, a0=cur_path
    c += _mov32_a(1, va_mode_rb)
    c += alloc_b1.call(len(c), FN_FOPEN, 0x00, 0x04)
    c += b"\xb0\x00"
    b_rd_openf = len(c); c += b"\xc8\x00"
    c += b"\x93\x00\x85\x01"                         # a3=fp, d0=0, d1=1(END)
    c += alloc_b1.call(len(c), FN_FSEEK, 0xF0, 0x14)
    c += b"\xa0\x00"
    b_rd_c1 = len(c); c += b"\xc9\x00"
    c += b"\x9c"                                     # a0=fp
    c += alloc_b1.call(len(c), FN_FTELL, 0xB0, 0x10)
    c += b"\xa0\x00"
    b_rd_c2 = len(c); c += b"\xc3\x00"               # size <= 0
    c += b"\x59\x18\xa4"                             # CMP max_len, size
    b_rd_c3 = len(c); c += b"\xc5\x00"               # size > max_len
    c += b"\x42\x20"                                 # (32)=file_size
    c += b"\x9c\x00\x85\x02"                         # fseek(fp, 0, SET=2)
    c += alloc_b1.call(len(c), FN_FSEEK, 0xF0, 0x14)
    c += b"\xa0\x00"
    b_rd_c4 = len(c); c += b"\xc9\x00"
    c += b"\x5c\x14\x9d\x80\x01\x59\x20"             # fread(dst, fp, 1, size)
    c += alloc_b1.call(len(c), FN_FREAD, 0xF0, 0x18)
    c += b"\x59\x20\xa4"
    b_rd_c5 = len(c); c += b"\xc9\x00"
    c += b"\x9c"
    c += alloc_b1.call(len(c), FN_FCLOSE, 0xB0, 0x10)
    c += b"\x58\x20"                                 # return file_size
    b_rd_ok = len(c); c += b"\xca\x00"
    rd_close = len(c)
    c += b"\x9c"
    c += alloc_b1.call(len(c), FN_FCLOSE, 0xB0, 0x10)
    rd_next = len(c)
    c += b"\x5e\x1c"
    rd_skip = len(c)
    c += b"\xf0\x42\x49\xa0\x00"
    b_rd_skbk = len(c); c += b"\xc9\x00"
    b_rd_trbk = len(c); c += b"\xca\x00"
    rd_zero = len(c)
    c += b"\x00"
    rd_ret = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x24\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_rd_end, rd_zero, "rd/end"), (b_rd_openf, rd_next, "rd/of"),
        (b_rd_c1, rd_close, "rd/c1"), (b_rd_c2, rd_close, "rd/c2"),
        (b_rd_c3, rd_close, "rd/c3"), (b_rd_c4, rd_close, "rd/c4"),
        (b_rd_c5, rd_close, "rd/c5"), (b_rd_ok, rd_ret, "rd/ok"),
        (b_rd_skbk, rd_skip, "rd/sk"), (b_rd_trbk, rd_try, "rd/tr"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_core_read_file = alloc_b1.take("core_read_file", c, align=4)
    _audit_decode(bytes(c), va_core_read_file, "core_read_file")

    # 5. va_core_write_file(a0 = path_list, a1 = src_buf, d0 = len) -> d0 = bytes_written
    #    Used ONLY during boot init to write SD:/LUT/boot_trace.txt and immediately fclose!
    #    Stack frame: 32B. Preserves d2, d3, a2, a3.
    c = bytearray()
    c += b"\xf8\xfe\xe0"                             # ADD -32, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += b"\x47\x14\x42\x18\x92"                     # (20)=src, (24)=len, a2=path_list
    wr_try = len(c)
    c += b"\xf0\x42\xa0\x00"
    b_wr_end = len(c); c += b"\xc8\x00"
    c += b"\x4b\x1c\x98"                             # (28)=cur_path, a0=cur_path
    c += _mov32_a(1, va_mode_wb)
    c += alloc_b1.call(len(c), FN_FOPEN, 0x00, 0x04)
    c += b"\xb0\x00"
    b_wr_openf = len(c); c += b"\xc8\x00"
    c += b"\x93"                                     # a3 = fp
    c += b"\x5c\x14\x9d\x80\x01\x59\x18"             # fwrite(src, fp, 1, len)
    c += alloc_b1.call(len(c), FN_FWRITE, 0xF0, 0x24)  # fwrite frame is 0x24 (RET df f0 24)!
    c += b"\x42\x18"                                 # save nwritten
    c += b"\x9c"                                     # a0 = fp
    c += alloc_b1.call(len(c), FN_FCLOSE, 0xB0, 0x10)
    c += b"\x58\x18"                                 # return nwritten
    b_wr_ok = len(c); c += b"\xca\x00"
    wr_next = len(c)
    c += b"\x5e\x1c"
    wr_skip = len(c)
    c += b"\xf0\x42\x49\xa0\x00"
    b_wr_skbk = len(c); c += b"\xc9\x00"
    b_wr_trbk = len(c); c += b"\xca\x00"
    wr_zero = len(c)
    c += b"\x00"
    wr_ret = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x20\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_wr_end, wr_zero, "wr/end"), (b_wr_openf, wr_next, "wr/of"),
        (b_wr_ok, wr_ret, "wr/ok"), (b_wr_skbk, wr_skip, "wr/sk"),
        (b_wr_trbk, wr_try, "wr/tr"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_core_write_file = alloc_b1.take("core_write_file", c, align=4)
    _audit_decode(bytes(c), va_core_write_file, "core_write_file")

    # 6. va_core_cache_sync() — calls native K_CFLUSH (0x6006A6FE) & increments cache_sync_count
    #    Stack frame: 40B. Preserves ALL regs d0..d3, a0..a3.
    c = bytearray()
    c += b"\xf8\xfe\xd8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += alloc_b1.call(len(c), FN_K_CFLUSH, 0x00, 0x00)
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    c += b"\xf8\x03\x1c\x40\xf8\x13\x1c"             # state->cache_sync_count++
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x28\xdf\x00\x00"
    va_core_cache_sync = alloc_b1.take("core_cache_sync", c, align=4)
    _audit_decode(bytes(c), va_core_cache_sync, "core_cache_sync")

    # 7. va_core_post_mode(d0 = slot_idx, a0 = ccm_ptr)
    #    Updates active CCM mirror in RAM (18B) + increments commit_count & isp_post_count
    #    without ever writing ISP hardware registers directly from key/draw hooks!
    #    Stack frame: 24B. Preserves d2, d3, a2, a3.
    c = bytearray()
    c += b"\xf8\xfe\xe8"                             # ADD -24, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    c += b"\xf8\x13\x20"                             # state->last_commit_slot = slot_idx
    c += b"\xf8\x07\x14\x44\xf8\x17\x14"             # state->commit_count++
    c += b"\xf8\x07\x2c\x44\xf8\x17\x2c"             # state->isp_post_count++
    c += b"\xb0\x00"                                 # CMP 0, a0 (ccm_ptr != NULL?)
    b_pm_noccm = len(c); c += b"\xc8\x00"
    c += b"\x91"                                     # a1 = src (ccm_ptr)
    c += _mov32_a(0, G_CCM_MIRROR_ADDR)              # a0 = dst (ccm_mirror)
    c += b"\x80\x12"                                 # d0 = 18 bytes
    c += alloc_b1.call(len(c), va_core_memcpy, 0x00, 0x00)
    pm_done = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10\xf8\xfe\x18\xdf\x00\x00"
    c[b_pm_noccm + 1] = _rel8(b_pm_noccm, pm_done, "pm/noccm")
    va_core_post_mode = alloc_b1.take("core_post_mode", c, align=4)
    _audit_decode(bytes(c), va_core_post_mode, "core_post_mode")

    # 8. va_core_osd_fill(a2 = buf, d0 = x, d1 = y, d2 = (w<<16)|h, d3 = color)
    #    Stack frame: 44B. Preserves ALL regs d0..d3, a0..a3.
    c = bytearray()
    c += b"\xf8\xfe\xd4"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += b"\x88\xf8\xc4\x10\x42\x24"                 # (36)=w
    c += b"\x88\xfa\xe0\xff\xff\x42\x28"             # (40)=h
    c += b"\x58\x08" + struct.pack("<BH", 0x2D, OSD1_STRIDE) + b"\xf2\x44"
    c += b"\x59\x04\xe4\x98\xf1\x60"                 # a0 = buf + y*1152 + x
    c += b"\x59\x28\x5b\x10"                         # d1 = h, d3 = color
    fr_row = len(c)
    c += b"\xa5\x00"
    b_fr_done = len(c); c += b"\xc8\x00"
    c += b"\x91\x5a\x24"                             # a1 = a0, d2 = w
    fr_col = len(c)
    c += b"\xaa\x00"
    b_fr_rn = len(c); c += b"\xc8\x00"
    c += b"\xf0\x5d\x45\x2a\xff"                     # MOVBU d3,(a1); INC a1; d2--
    b_fr_cbk = len(c); c += b"\xca\x00"
    fr_rn = len(c)
    c += struct.pack("<BBH", 0xFA, 0xD0, OSD1_STRIDE) + b"\x29\xff"
    b_fr_rbk = len(c); c += b"\xca\x00"
    fr_done = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x2c\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_fr_done, fr_done, "fr/d"), (b_fr_rn, fr_rn, "fr/rn"),
        (b_fr_cbk, fr_col, "fr/cb"), (b_fr_rbk, fr_row, "fr/rb"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_core_osd_fill = alloc_b1.take("core_osd_fill", c, align=4)
    _audit_decode(bytes(c), va_core_osd_fill, "core_osd_fill")

    # 9. va_core_osd_blit(a0=bmp, a2=buf, d0=(x<<16)|y, d1=(w<<16)|h, d2=rb, d3=col)
    #    Stack frame: 56B. Preserves ALL regs d0..d3, a0..a3.
    c = bytearray()
    c += b"\xf8\xfe\xc8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += b"\x4a\x30\x4e\x34"                         # (48)=rb, (52)=col
    c += b"\x84\xf8\xc4\x10\x42\x24"                 # (36)=w
    c += b"\x84\xfa\xe0\xff\xff\x42\x28"             # (40)=h
    c += b"\x58\x04\xfa\xe0\xff\xff" + struct.pack("<BH", 0x2D, OSD1_STRIDE) + b"\xf2\x44"
    c += b"\x59\x04\xf8\xc5\x10\xe4\x9b\xf1\x63\x4f\x2c"
    bl_row = len(c)
    c += b"\x59\x28\xa5\x00"
    b_bl_done = len(c); c += b"\xc8\x00"
    c += b"\x29\xff\x46\x28\x91\x5f\x2c\x5a\x24\x04"
    bl_px = len(c)
    c += b"\xaa\x00"
    b_bl_rn = len(c); c += b"\xc8\x00"
    c += b"\xa5\x00"
    b_bl_hb = len(c); c += b"\xc9\x00"
    c += b"\xf0\x41\x45\x2d\x80\x00"
    bl_hb = len(c)
    c += b"\x83\xf2\x07\xaf\x00"
    b_bl_sk = len(c); c += b"\xc8\x00"
    c += b"\x5b\x34\xf0\x5f"
    bl_sk = len(c)
    c += b"\x4d\xf8\xc5\x01\x2a\xff"
    b_bl_pb = len(c); c += b"\xca\x00"
    bl_rn = len(c)
    c += b"\x58\x30\xf1\x60\x5f\x2c" + struct.pack("<BBH", 0xFA, 0xD3, OSD1_STRIDE) + b"\x4f\x2c"
    b_bl_rb = len(c); c += b"\xca\x00"
    bl_done = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x38\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_bl_done, bl_done, "bl/d"), (b_bl_rn, bl_rn, "bl/rn"),
        (b_bl_hb, bl_hb, "bl/hb"), (b_bl_sk, bl_sk, "bl/sk"),
        (b_bl_pb, bl_px, "bl/pb"), (b_bl_rb, bl_row, "bl/rb"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_core_osd_blit = alloc_b1.take("core_osd_blit", c, align=4)
    _audit_decode(bytes(c), va_core_osd_blit, "core_osd_blit")

    # 10. va_core_osd_clear() — clears Carousel HUD rect on both OSD1 buffers to 0x1F
    #     Stack frame: 40B. Preserves ALL regs.
    c = bytearray()
    c += b"\xf8\xfe\xd8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    for buf_va in (OSD1_BUF_A, OSD1_BUF_B):
        c += _mov32_a(2, buf_va) + _mov32_d(0, HUD_X) + _mov32_d(1, HUD_Y)
        c += _mov32_d(2, (HUD_W << 16) | HUD_H) + _mov32_d(3, 0x1F)
        c += alloc_b1.call(len(c), va_core_osd_fill, 0x00, 0x00)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x28\xdf\x00\x00"
    va_core_osd_clear = alloc_b1.take("core_osd_clear", c, align=4)
    _audit_decode(bytes(c), va_core_osd_clear, "core_osd_clear")

    # 11. va_plugin_loader() — Safe UI-task SD plugin loader with physical bypass & K_CFLUSH!
    #     Checks safe_mode_bypass == 0, reads A:/B:/C:/PLUGINS/lut_plugin.bin -> g_plugin_ram,
    #     verifies "EM13PLG1" + load_addr == 0x60580000 + size <= 32KB + IEEE CRC32,
    #     executes K_CFLUSH (D-Cache Flush + I-Cache Invalidate), calls plg_init(CoreAPI*).
    #     Stack frame: 44B. Preserves ALL regs d0..d3, a0..a3.
    c = bytearray()
    c += b"\xf8\xfe\xd4"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    c += b"\x80\x01\xf8\x53\x00"                     # state->loader_done = 1
    c += b"\x00\xf8\x53\x02"                         # state->plugin_ready = 0
    # Physical MENU / PLAY bypass fuse!
    c += b"\xf8\x43\x01\xa0\x00"                     # safe_mode_bypass != 0?
    b_pl_go = len(c); c += b"\xc8\x00"               # BEQ pl_go (no bypass -> proceed)
    pl_done_early = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x2c\xdf\x00\x00"
    pl_go = len(c)
    c[b_pl_go + 1] = _rel8(b_pl_go, pl_go, "pl/go")
    # Read lut_plugin.bin into g_plugin_ram (0x60580000, max 32KB)
    c += _mov32_a(0, va_plugin_paths)
    c += _mov32_a(1, G_PLUGIN_RAM)
    c += _mov32_d(0, G_RAM_SLOT_SIZE)
    c += alloc_b1.call(len(c), va_core_read_file, 0x00, 0x00)
    c += b"\xa0\x30"                                 # CMP 48, d0 (header + entry table)
    b_pl_f1 = len(c); c += b"\xc4\x00"               # BLO pl_done
    c += b"\x42\x24"                                 # (36,SP) = read_len
    c += _mov32_a(2, G_PLUGIN_RAM)
    # Check 8-byte magic "EM13PLG1" (0x33314D45, 0x31474C50)
    c += b"\x72" + _mov32_d(1, 0x33314D45) + b"\xa4"
    b_pl_f2 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x02\x04" + _mov32_d(1, 0x31474C50) + b"\xa4"
    b_pl_f3 = len(c); c += b"\xc9\x00"
    # Check load_addr == G_PLUGIN_RAM & total_size == read_len
    c += b"\xf8\x02\x0c" + _mov32_d(1, G_PLUGIN_RAM) + b"\xa4"
    b_pl_f4 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x02\x10\x59\x24\xa4"
    b_pl_f5 = len(c); c += b"\xc9\x00"
    # Verify IEEE CRC32
    c += b"\x98\x58\x24\x85\x14"                     # a0=0x60580000, d0=size, d1=0x14
    c += alloc_b1.call(len(c), va_core_crc32, 0x00, 0x00)
    c += b"\xf8\x06\x14\xa4"
    b_pl_f6 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x13\x38"                             # state->plugin_crc32 = crc
    # MANDATORY MN10300 Cache Sync (D-Cache Flush + I-Cache Invalidate) BEFORE jumping into RAM!
    c += alloc_b1.call(len(c), va_core_cache_sync, 0x00, 0x00)
    # Call plg_init(CoreAPI*) @ *(0x60580020)
    c += _mov32_a(2, G_PLUGIN_RAM)
    c += b"\xf8\x26\x20\xb5\x00"                     # a1 = plg_init; CMP 0, a1
    b_pl_f7 = len(c); c += b"\xc8\x00"
    c += _mov32_a(0, G_CORE_API_ADDR)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    c += b"\x80\x01\xf8\x53\x02"                     # state->plugin_ready = 1
    pl_done = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x2c\xdf\x00\x00"
    for b_i, tgt, tag in [
        (b_pl_f1, pl_done_early, "pl/f1"), (b_pl_f2, pl_done_early, "pl/f2"),
        (b_pl_f3, pl_done_early, "pl/f3"), (b_pl_f4, pl_done, "pl/f4"),
        (b_pl_f5, pl_done, "pl/f5"), (b_pl_f6, pl_done, "pl/f6"),
        (b_pl_f7, pl_done, "pl/f7"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_plugin_loader = alloc_b1.take("plugin_loader", c, align=4)
    _audit_decode(bytes(c), va_plugin_loader, "plugin_loader")

    # 12. Populate Read-Only CoreAPI struct @ G_CORE_API_ADDR (0x60249C00, 64 bytes)
    img[api_off:api_off + 64] = struct.pack(
        "<16I",
        0x00020000,          # +0x00 api_version (2.0)
        va_core_read_file,   # +0x04 fn_read_file
        va_core_write_file,  # +0x08 fn_write_file
        va_core_crc32,       # +0x0C fn_crc32
        va_core_memcpy,      # +0x10 fn_memcpy
        va_core_cache_sync,  # +0x14 fn_cache_sync (K_CFLUSH)
        va_core_post_mode,   # +0x18 fn_post_mode_change
        va_core_osd_fill,    # +0x1C fn_osd_fill_rect
        va_core_osd_blit,    # +0x20 fn_osd_blit_1bit
        va_core_osd_clear,   # +0x24 fn_osd_clear_hud
        G_PLUGIN_RAM,        # +0x28 g_plugin_ram (0x60580000)
        G_PROFILES_RAM,      # +0x2C g_profiles_ram (0x60588000)
        OSD1_BUF_A,          # +0x30 osd1_buf_a
        OSD1_BUF_B,          # +0x34 osd1_buf_b
        G_CORE_STATE_ADDR,   # +0x38 state_ptr
        G_CCM_MIRROR_ADDR,   # +0x3C ccm_mirror_ptr
    )

    # 13. Hook 1: va_uiin_trampoline (Bank 1 @ alloc_s1, hooked @ 0x600467F3 — UI_IN task!)
    #     CRITICAL REAL-HARDWARE RULE: UI_IN has a tiny stack -> NEVER call fopen/fread here!
    #     - Early boot guard: if (0xa262a8ca) != 0x77 -> immediate stock return (0x60046854).
    #     - If loader_done == 0 and user presses MENU/PLAY -> latch safe_mode_bypass = 1!
    #     - When plugin_ready == 1 && debug_stage >= 2: calls pure-RAM plg_on_event(api, ev_code);
    #       if returns d0 != 0 -> SWALLOW (0x60046854), else PASS-THROUGH (0x600467F9)!
    #     Stack frame: 40B, SP strictly balanced, ZERO SD I/O!
    c = bytearray()
    c += bytes.fromhex("fca9caa862a2")               # Original MOVBU (0xa262a8ca), d1
    c += b"\xa5\x77"                                 # CMP 0x77, d1
    b_booted = len(c); c += b"\xc8\x00"              # BEQ ui_booted
    # Early boot: latch safe_mode_bypass=1 if MENU (0x02000089) or PLAY (0x02000087) held!
    c += b"\xfc\xcb\x89\x00\x00\x02"
    b_eb1 = len(c); c += b"\xc8\x00"
    c += b"\xfc\xcb\x87\x00\x00\x02"
    b_eb2 = len(c); c += b"\xc9\x00"
    eb_latch = len(c)
    c += b"\xf8\xfe\xf4\x42\x04\x4f\x08"             # save d0, a3
    c += _mov32_a(3, G_CORE_STATE_ADDR) + b"\x80\x01\xf8\x53\x01\xf8\x53\x00"
    c += b"\x58\x04\x5f\x08\xf8\xfe\x0c"
    eb_ret = len(c)
    c += alloc_s1.jmp(len(c), 0x60046854)
    ui_booted = len(c)
    c += b"\xf8\xfe\xd8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    # If plugin_ready == 0: ZERO-BOOT-INTRUSION Manual-Arm gate!
    #   - MENU/PLAY -> latch safe_mode_bypass = 1; loader_done = 1 (never load)
    #   - DELETE (0x02000084) -> latch state[0x30] = 1 (arm_load = 1 for CAM_APP)
    #   - Anything else -> immediate stock PASS-THROUGH (NO fopen in UI_IN!)
    c += b"\xf8\x43\x02\xa0\x00"                     # plugin_ready == 1?
    b_is_ready = len(c); c += b"\xc9\x00"            # BNE ui_chk_stage
    c += b"\xf8\x43\x00\xa0\x00"                     # loader_done != 0?
    b_pass0 = len(c); c += b"\xc9\x00"               # BNE ui_pass
    c += b"\x5b\x10"                                 # d3 = event code
    c += b"\xfc\xcb\x89\x00\x00\x02"                 # MENU?
    b_byp1 = len(c); c += b"\xc8\x00"
    c += b"\xfc\xcb\x87\x00\x00\x02"                 # PLAY?
    b_byp2 = len(c); c += b"\xc8\x00"
    c += b"\xfc\xcb\x84\x00\x00\x02"                 # DELETE (manual-arm trigger key)?
    b_arm_no = len(c); c += b"\xc9\x00"              # BNE ui_pass
    c += b"\x80\x01\xf8\x53\x30"                     # state->arm_load (offset 0x30) = 1
    b_arm_done = len(c); c += b"\xca\x00"            # BRA ui_pass
    set_byp = len(c)
    c += b"\x80\x01\xf8\x53\x01\xf8\x53\x00"         # safe_mode_bypass = 1; loader_done = 1
    b_bp_pass = len(c); c += b"\xca\x00"
    ui_chk_stage = len(c)
    c += b"\xf8\x43\x03\xa0\x02"                     # debug_stage >= 2? (stage 1 = no key hooks!)
    b_pass2 = len(c); c += b"\xc4\x00"               # BLO ui_pass
    # Call pure-RAM plg_on_event(a0=CoreAPI*, d0=ev_code)
    c += _mov32_a(2, G_PLUGIN_RAM)
    c += b"\xf8\x26\x24\xb5\x00"                     # a1 = plg_on_event
    b_pass3 = len(c); c += b"\xc8\x00"
    c += _mov32_a(0, G_CORE_API_ADDR)
    c += b"\x58\x10"                                 # d0 = ev_code (saved d3)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    c += b"\xa0\x00"                                 # d0 != 0 -> SWALLOW!
    b_pass4 = len(c); c += b"\xc8\x00"
    # SWALLOW
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x28"
    c += alloc_s1.jmp(len(c), 0x60046854)
    ui_pass = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x28"
    c += alloc_s1.jmp(len(c), 0x600467F9)
    for b_i, tgt, tag in [
        (b_booted, ui_booted, "ui/booted"),
        (b_eb1, eb_latch, "ui/eb1"), (b_eb2, eb_ret, "ui/eb2"),
        (b_is_ready, ui_chk_stage, "ui/rdy"), (b_pass0, ui_pass, "ui/p0"),
        (b_byp1, set_byp, "ui/b1"), (b_byp2, set_byp, "ui/b2"),
        (b_arm_no, ui_pass, "ui/ano"), (b_arm_done, ui_pass, "ui/adn"),
        (b_bp_pass, ui_pass, "ui/bp"), (b_pass2, ui_pass, "ui/p2"),
        (b_pass3, ui_pass, "ui/p3"), (b_pass4, ui_pass, "ui/p4"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_uiin_trampoline = alloc_s1.take("uiin_trampoline", c, align=4)
    _audit_decode(bytes(c), va_uiin_trampoline, "uiin_trampoline")

    # 13b. Hook 3: va_camapp_loader_hook (Bank 1 @ alloc_b1, hooked @ 0x60CA8A11 — CAM_APP GUI task!)
    #      ZERO-BOOT-INTRUSION RULE: ONLY runs va_plugin_loader() ONCE AFTER the user has
    #      explicitly pressed DELETE (state->arm_load[0x30] != 0), with loader_done == 0 and
    #      safe_mode_bypass == 0! During boot & normal shooting, ZERO SD I/O ever executes!
    c = bytearray()
    c += b"\xf8\xfe\xd8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    c += b"\xf8\x43\x00\xa0\x00"                     # loader_done != 0?
    b_ca_skip = len(c); c += b"\xc9\x00"
    c += b"\xf8\x43\x01\xa0\x00"                     # safe_mode_bypass != 0?
    b_ca_skip2 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x43\x30\xa0\x00"                     # arm_load == 0? (Zero-Boot-Intrusion!)
    b_ca_skip3 = len(c); c += b"\xc8\x00"            # BEQ ca_skip
    c += alloc_b1.call(len(c), va_plugin_loader, 0x00, 0x00)
    ca_skip = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x28"
    c += alloc_b1.call(len(c), 0x60CA8A5B, 0xE0, 0x10)  # Original CALL 0x60CA8A5B
    c += alloc_b1.jmp(len(c), 0x60CA8A16)
    c[b_ca_skip + 1] = _rel8(b_ca_skip, ca_skip, "ca/sk1")
    c[b_ca_skip2 + 1] = _rel8(b_ca_skip2, ca_skip, "ca/sk2")
    c[b_ca_skip3 + 1] = _rel8(b_ca_skip3, ca_skip, "ca/sk3")
    va_camapp_loader = alloc_b1.take("camapp_loader", c, align=4)
    _audit_decode(bytes(c), va_camapp_loader, "camapp_loader")

    # 14. Hook 2: va_osd1_trampoline (Bank 1 @ alloc_b1, hooked @ 0x601A9A24)
    #     100% NON-BLOCKING, ZERO SD I/O!
    #     When booted && plugin_ready == 1 && magic_alive == "PLG1":
    #       - Programs unused OSD1 palette slots 0x14..0x17 (#E5A93C, #111111@78%, #333333, #7A7A80)
    #       - Calls plg_on_osd_draw(a0=CoreAPI*, a2=osd1_buf)
    #     Stack frame: 40B, SP strictly balanced.
    c = bytearray()
    c += b"\xf8\xfe\xd8"
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += bytes.fromhex("fca9caa862a2") + b"\xa5\x77"
    b_of1 = len(c); c += b"\xc9\x00"
    c += _mov32_a(3, G_CORE_STATE_ADDR)
    c += b"\xf8\x43\x02\xa0\x00"                     # plugin_ready == 1?
    b_of2 = len(c); c += b"\xc8\x00"
    c += b"\xf8\x03\x3c" + _mov32_d(1, 0x31474C50) + b"\xa4"  # magic_alive == "PLG1"?
    b_of3 = len(c); c += b"\xc9\x00"
    # Program unused OSD1 palette slots 0x14..0x17 in both VSC banks
    for slot_off, word in (
        (0x50, PAL_AMBER_E5A93C),
        (0x54, PAL_BG_111111_A78),
        (0x58, PAL_BORDER_333333),
        (0x5C, PAL_GRAY_7A7A80),
    ):
        c += _mov32_d(0, word)
        c += b"\xfc\x81" + bytes([slot_off, 0x08, 0x00, 0x9C])  # bank 0
        c += b"\xfc\x81" + bytes([slot_off, 0x0A, 0x00, 0x9C])  # bank 1
    c += _mov32_a(1, G_PLUGIN_RAM)
    c += b"\xf8\x25\x28\xb5\x00"                     # a1 = plg_on_osd_draw
    b_of4 = len(c); c += b"\xc8\x00"
    c += _mov32_a(0, G_CORE_API_ADDR)
    c += b"\x5e\x04"                                 # a2 = exact OSD1 buffer being flipped
    c += b"\xf0\xf1"                                 # CALLS (a1)
    of_exit = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10\x5c\x14\x5d\x18\x5e\x1c\x5f\x20\xf8\xfe\x28"
    c += bytes.fromhex("fcdc4400009c")               # Original MOV 0x9c000044, a0
    c += alloc_b1.jmp(len(c), 0x601A9A2A)
    for b_i, tag in [(b_of1, "of/1"), (b_of2, "of/2"), (b_of3, "of/3"), (b_of4, "of/4")]:
        c[b_i + 1] = _rel8(b_i, of_exit, tag)
    va_osd1_trampoline = alloc_b1.take("osd1_trampoline", c, align=4)
    _audit_decode(bytes(c), va_osd1_trampoline, "osd1_trampoline")

    # 15. Patch ONLY 3 stock firmware sites (ZERO LUT hooks!)
    def patch_site(va: int, old_hex: str, new_bytes: bytes, label: str):
        old_b = bytes.fromhex(old_hex)
        assert len(new_bytes) == len(old_b), f"Site {label} len mismatch"
        off = va - base
        assert bytes(img[off:off + len(old_b)]) == old_b, (
            f"Site {label} stock mismatch @ 0x{va:08x}: got {img[off:off+len(old_b)].hex()}"
        )
        img[off:off + len(new_bytes)] = new_bytes

    patch_site(0x600467F3, "fca9caa862a2", _jmp32(0x600467F3, va_uiin_trampoline) + b"\xcb", "uiin_trampoline")
    patch_site(0x601A9A24, "fcdc4400009c", _jmp32(0x601A9A24, va_osd1_trampoline) + b"\xcb", "osd1_trampoline")
    patch_site(0x60CA8A11, "cd4a00e010",   _jmp32(0x60CA8A11, va_camapp_loader),             "camapp_loader")
    # Pure stock loader_bank1 @ 0x60046584: stock is `fccc30f42360` (0x6023f430) -> extend to 0x6024A000!
    off_lb1 = 0x60046584 - base
    lb1_cur = bytes(img[off_lb1:off_lb1 + 6])
    assert lb1_cur[:2] == b"\xfc\xcc", f"Unexpected loader_bank1 opcode: {lb1_cur.hex()}"
    img[off_lb1:off_lb1 + 6] = bytes.fromhex("fccc00a02460")

    log(f"  [CLEAN-BASE] g_plugin_ram     = 0x{G_PLUGIN_RAM:08x} (32KB, 32B Cache-Line aligned)")
    log(f"  [CLEAN-BASE] g_profiles_ram   = 0x{G_PROFILES_RAM:08x} (32KB, 32B Cache-Line aligned)")
    log(f"  [CLEAN-BASE] CoreAPI          = 0x{G_CORE_API_ADDR:08x}  CoreState = 0x{G_CORE_STATE_ADDR:08x}")
    log(f"  [CLEAN-BASE] plugin_loader    = 0x{va_plugin_loader:08x} (K_CFLUSH=0x{FN_K_CFLUSH:08x})")
    log(f"  [CLEAN-BASE] uiin_trampoline  = 0x{va_uiin_trampoline:08x} @ 0x600467F3 (40B frame)")
    log(f"  [CLEAN-BASE] osd1_trampoline  = 0x{va_osd1_trampoline:08x} @ 0x601A9A24 (40B frame)")

    return {
        "g_plugin_ram": G_PLUGIN_RAM,
        "g_profiles_ram": G_PROFILES_RAM,
        "g_core_api": G_CORE_API_ADDR,
        "g_core_state": G_CORE_STATE_ADDR,
        "g_ccm_mirror": G_CCM_MIRROR_ADDR,
        "k_cflush": FN_K_CFLUSH,
        "plugin_loader": va_plugin_loader,
        "camapp_loader": va_camapp_loader,
        "uiin_trampoline": va_uiin_trampoline,
        "osd1_trampoline": va_osd1_trampoline,
        "manual_arm_zero_boot": True,
        "core_read_file": va_core_read_file,
        "core_write_file": va_core_write_file,
        "core_crc32": va_core_crc32,
        "core_cache_sync": va_core_cache_sync,
        "core_post_mode": va_core_post_mode,
        "core_osd_fill": va_core_osd_fill,
        "core_osd_blit": va_core_osd_blit,
        "core_osd_clear": va_core_osd_clear,
        "hooks": {
            "uiin_event": {"site": "0x600467f3", "target": f"0x{va_uiin_trampoline:08x}", "stack_bytes": 40},
            "osd1_flip":  {"site": "0x601a9a24", "target": f"0x{va_osd1_trampoline:08x}", "stack_bytes": 40},
            "loader_bank1": {"site": "0x60046584", "target": "0x6024a000", "stack_bytes": 0},
        },
        "hud": {"x": HUD_X, "y": HUD_Y, "w": HUD_W, "h": HUD_H, "stride": OSD1_STRIDE, "buf_a": OSD1_BUF_A, "buf_b": OSD1_BUF_B},
    }

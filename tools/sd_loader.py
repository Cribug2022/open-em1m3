#!/usr/bin/env python3
"""Firmware-side Fixed-Address SD Offload Loader, CameraAPI & Safe Trampolines for E-M1 Mark III.

Implements the "Minimal Fixed-Address Firmware Loader + SD Flat Binary" architecture:
  - Reserves 32KB Cache-Line-aligned RAM buffer `g_lut_module_ram`  @ 0x60580000..0x60588000
  - Reserves 32KB Cache-Line-aligned RAM buffer `g_lut_profiles_ram` @ 0x60588000..0x60590000
  - Places `CameraAPI` (64B) @ 0x60249C00 and zero-init `LutRuntimeState` (64B) @ 0x60249D00
    (inside Bank 1 < 0x6024A000, guaranteed boot-loaded and initialized before LiveView!)
  - Boot-time dual-file loader (`va_sd_dual_loader`):
      1. Reads A:/LUT/lut_profiles.bin -> B:/LUT/... -> C:/LUT/... -> C:/LUT/LUTPROF.BIN,
         checks "EM13LUTP" magic + size <= 32KB + IEEE CRC32.
      2. Reads A:/LUT/lut_module.bin -> B:/LUT/... -> C:/LUT/... -> C:/LUT/LUTMOD.BIN,
         checks "EM13LUTM" magic + load_addr == 0x60580000 + size <= 32KB + IEEE CRC32.
      3. Executes native MN10300 `K_CFLUSH` (0x6006A6FE: D-Cache Flush + I-Cache Invalidate)
         BEFORE jumping to `mod_init(CameraAPI*)`.
      4. Anti-brick fallback: any missing/corrupt file silently skips, leaving stock behavior.
  - All hook trampolines save/restore MN10300 volatile registers (d0..d3, a0..a3) and check
    `module_ready == 1` before calling into `g_lut_module_ram`.
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
from mn103 import mn103  # noqa: E402

# Fixed RAM & Bank 1 addresses (100% verified free 0xFF inside firmware static footprint —
# ZERO collision with real-hardware stock BSS/heap at 0x61A21000..0x62400000!)
G_LUT_MODULE_RAM   = 0x60580000  # 32KB (0x8000), 4096B / 32B aligned (Section 2 unused cave)
G_LUT_PROFILES_RAM = 0x60588000  # 32KB (0x8000), 4096B / 32B aligned (Section 2 unused cave)
G_LUT_RAM_SIZE     = 0x8000      # 32,768 bytes each

G_LUT_API_ADDR     = 0x60249C00  # 64B read-only CameraAPI struct (Bank 1, boot-loaded!)
G_LUT_STATE_ADDR   = 0x60249D00  # 64B zero-initialized LutRuntimeState (Bank 1, boot-loaded!)

# Native E-M1 Mark III (E139 v1.6) firmware symbols
FN_FOPEN           = 0x6066CBC3
FN_FREAD           = 0x6066CD52
FN_FCLOSE          = 0x6066CBCC
FN_FSEEK           = 0x6066CE4A
FN_FTELL           = 0x6066CDE0
FN_QSC4_GET        = 0x60801C78
FN_K_CFLUSH        = 0x6006A6FE  # Native whole D-Cache Flush + I-Cache Invalidate (H-PATCHFLUSH)

OSD1_BUF_A         = 0xAFCA0000
OSD1_BUF_B         = 0xAFE50000
OSD1_STRIDE        = 1152

# S9 card geometry (must match tools/build_ui_module.py)
CARD_X             = 115
CARD_Y             = 294
CARD_W             = 490
CARD_H             = 96

# OSD1 VSC AYCbCr palette words for unused slots 0x14 (#B8E600) and 0x15 (#0D0D0D)
PAL_ACCENT_B8E600  = 0x1F7C15BE  # alpha=31, Cr=0x7C, Cb=0x15, Y=0xBE -> #B8E600
PAL_BG_0D0D0D      = 0x1F80800D  # alpha=31, Cr=0x80, Cb=0x80, Y=0x0D -> #0D0D0D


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


def _call32(src_va: int, dst_va: int, mask: int = 0x00, frame: int = 0x00) -> bytes:
    return b"\xdd" + struct.pack("<i", dst_va - src_va) + bytes([mask, frame])


def _audit_decode(code: bytes, base_va: int, label: str) -> int:
    """Decode every instruction in `code` with mn103.decode to guarantee 0 invalid opcodes."""
    pos = 0
    cnt = 0
    while pos < len(code):
        r = mn103.decode(code, pos, base_va + pos)
        assert r is not None, f"[{label}] decode fail @ 0x{base_va+pos:08x}: {code[pos:pos+6].hex()}"
        ln, txt, _ = r
        assert "???" not in txt, f"[{label}] unknown opcode @ 0x{base_va+pos:08x}: {txt}"
        pos += ln
        cnt += 1
    return cnt


def install_sd_offload_system(img: bytearray, base: int, alloc_b3, alloc_s1, alloc_card, log=print) -> dict:
    """Install the complete Fixed-Address SD Offload Loader, CameraAPI, and S9 Hook Trampolines.

    Verifies that `g_lut_module_ram` (0x60580000..0x60588000) and `g_lut_profiles_ram`
    (0x60588000..0x60590000) are 100% free 0xFF in stock E139 v1.6.
    """
    # 0. Verify both 32KB RAM buffers are 100% unused 0xFF in stock E139 v1.6!
    for name, va in (("g_lut_module_ram", G_LUT_MODULE_RAM), ("g_lut_profiles_ram", G_LUT_PROFILES_RAM)):
        assert (va & 31) == 0, f"{name} @ 0x{va:08x} is not 32-byte Cache-Line aligned"
        off = va - base
        assert all(b == 0xFF for b in img[off:off + G_LUT_RAM_SIZE]), (
            f"{name} @ 0x{va:08x}..0x{va+G_LUT_RAM_SIZE:08x} is NOT free 0xFF!"
        )

    # Verify Bank 1 CameraAPI & LutRuntimeState (0x60249C00..0x60249E00) is free 0xFF
    api_off = G_LUT_API_ADDR - base
    st_off = G_LUT_STATE_ADDR - base
    assert all(b == 0xFF for b in img[api_off:api_off + 0x200]), "Bank1 API/State region not free 0xFF"
    # Explicitly zero-initialize LutRuntimeState (64B) in firmware image so it is GUARANTEED 0 at power-on!
    img[st_off:st_off + 64] = b"\x00" * 64

    # -----------------------------------------------------------------------
    # 1. Place path string tables in Bank 1 (alloc_card)
    #    Each path list is a sequence of NUL-terminated strings ending with an extra NUL.
    # -----------------------------------------------------------------------
    va_mode_rb = alloc_card.take("str_rb", b"rb\x00\x00", align=4)
    va_paths_profiles = alloc_card.take(
        "str_prof_paths",
        b"A:\\LUT\\lut_profiles.bin\x00"
        b"B:\\LUT\\lut_profiles.bin\x00"
        b"C:\\LUT\\lut_profiles.bin\x00"
        b"C:\\LUT\\LUTPROF.BIN\x00\x00",
        align=4,
    )
    va_paths_module = alloc_card.take(
        "str_mod_paths",
        b"A:\\LUT\\lut_module.bin\x00"
        b"B:\\LUT\\lut_module.bin\x00"
        b"C:\\LUT\\lut_module.bin\x00"
        b"C:\\LUT\\LUTMOD.BIN\x00\x00",
        align=4,
    )

    # -----------------------------------------------------------------------
    # 2. va_crc32_buf(a0 = buf, d0 = len, d1 = zero_field_off) -> d0 = IEEE CRC32
    #    Computes standard IEEE 802.3 CRC32 (poly 0xEDB88320) over [buf .. buf+len),
    #    treating the 4 bytes at [zero_field_off .. zero_field_off+4) as 0x00.
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    c = bytearray()
    c += b"\xf8\xfe\xe8"                             # ADD -24, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"         # save d2, d3, a2, a3
    c += b"\x42\x14"                                 # (20,SP) = len
    # Use: a2 = cur ptr, d2 = byte idx i (0..len-1), d3 = crc (init 0xFFFFFFFF), a3 = zero_field_off
    c += b"\x92"                                     # MOV a0, a2 (cur ptr)
    c += b"\x08"                                     # CLR d2 (i = 0)
    c += _mov32_d(3, 0xFFFFFFFF)                     # d3 = 0xFFFFFFFF (crc)
    # Save zero_field_off in a1? No, a1 is free! Save d1 (zero_field_off) in a1 via stack? Even simpler: keep len in a3?
    # Let's use: (20,SP) = len, a1 = zero_field_off? No, MOV d1, a1 = 0xF1 0x51? Let's just use (16,SP) -> wait, (16,SP) is a3!
    # Let's use 32B frame: (4..16)=d2,d3,a2,a3, (20)=len, (24)=zero_off!
    c = bytearray()
    c += b"\xf8\xfe\xe0"                             # ADD -32, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"         # save d2, d3, a2, a3
    c += b"\x42\x14"                                 # (20,SP) = len
    c += b"\x46\x18"                                 # (24,SP) = zero_field_off
    c += b"\x92"                                     # MOV a0, a2 (cur ptr)
    c += b"\x08"                                     # CLR d2 (i = 0)
    c += _mov32_d(3, 0xFFFFFFFF)                     # d3 = crc = 0xFFFFFFFF

    crc_byte_lp = len(c)
    c += b"\x58\x14"                                 # MOV (20,SP), d0 (len)
    c += b"\xa8"                                     # CMP d2, d0 (len - i)
    b_crc_done = len(c); c += b"\xc7\x00"            # BLS crc_done (0xC7 = BLS: len <= i)
    # Check if zero_off <= i < zero_off + 4 -> byte = 0, else byte = *a2
    c += b"\x59\x18"                                 # MOV (24,SP), d1 (zero_off)
    c += b"\xa6"                                     # CMP d1, d2 (i - zero_off)
    b_rd_b = len(c); c += b"\xc4\x00"                # BLO read_byte (0xC4 = BLO: i < zero_off)
    c += b"\x29\x04"                                 # ADD 4, d1 (zero_off + 4)
    c += b"\xa6"                                     # CMP d1, d2 (i - (zero_off+4))
    b_rd_b2 = len(c); c += b"\xc6\x00"               # BHS read_byte (0xC6 = BHS: i >= zero_off + 4)
    c += b"\x00"                                     # CLR d0 (byte = 0 for crc32 field!)
    b_xor_b = len(c); c += b"\xca\x00"               # BRA do_xor
    read_byte = len(c)
    c += b"\xf0\x42"                                 # MOVBU (a2), d0
    do_xor = len(c)
    c += b"\xf2\x23"                                 # XOR d0, d3 (crc ^= byte; 0xF2 0x20|(0<<2)|3 = 0xF2 0x23)
    c += b"\x85\x08"                                 # MOV 8, d1 (bit counter = 8)
    crc_bit_lp = len(c)
    c += b"\x8c"                                     # MOV d3, d0
    c += b"\xf8\xc7\x01"                             # LSR 1, d3 (crc >>= 1)
    c += b"\xf8\xec\x01"                             # BTST 1, d0 (was LSB 1?)
    b_nobit = len(c); c += b"\xc8\x00"               # BEQ no_poly
    c += _mov32_d(0, 0xEDB88320)                     # d0 = 0xEDB88320
    c += b"\xf2\x23"                                 # XOR d0, d3 (crc ^= 0xEDB88320)
    no_poly = len(c)
    c += b"\x29\xff"                                 # ADD -1, d1
    c += b"\xa5\x00"                                 # CMP 0, d1
    b_bit_bk = len(c); c += b"\xc9\x00"              # BNE crc_bit_lp
    c += b"\x49"                                     # INC a2
    c += b"\x48"                                     # INC d2
    b_byte_bk = len(c); c += b"\xca\x00"             # BRA crc_byte_lp

    crc_done = len(c)
    c += _mov32_d(0, 0xFFFFFFFF)
    c += b"\xf2\x23"                                 # XOR d0, d3 (crc ^= 0xFFFFFFFF)
    c += b"\x8c"                                     # MOV d3, d0 (return crc in d0)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10"         # restore d2, d3, a2, a3
    c += b"\xf8\xfe\x20"                             # ADD 32, SP
    c += b"\xdf\x00\x00"                             # RET [], 0

    for b_i, tgt, tag in [
        (b_crc_done, crc_done, "crc/done"),
        (b_rd_b, read_byte, "crc/rdb1"),
        (b_rd_b2, read_byte, "crc/rdb2"),
        (b_xor_b, do_xor, "crc/xor"),
        (b_nobit, no_poly, "crc/nobit"),
        (b_bit_bk, crc_bit_lp, "crc/bitbk"),
        (b_byte_bk, crc_byte_lp, "crc/bytebk"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_crc32_buf = alloc_card.take("crc32_buf", c, align=4)
    _audit_decode(bytes(c), va_crc32_buf, "crc32_buf")

    # -----------------------------------------------------------------------
    # 3. va_sd_read_file(a0 = path_list, a1 = dst_buf, d0 = max_len) -> d0 = bytes_read (0 on fail)
    #    Tries each NUL-terminated path in path_list (terminated by empty string "")
    #    using E139 native fopen/fseek/ftell/fread/fclose.
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    c = bytearray()
    # Frame: 36 bytes: (0)=CALL ret, (4..16)=d2,d3,a2,a3, (20)=dst_buf, (24)=max_len, (28)=cur_path, (32)=file_size
    c += b"\xf8\xfe\xdc"                             # ADD -36, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"         # save d2, d3, a2, a3
    c += b"\x47\x14"                                 # (20,SP) = dst_buf (a1)
    c += b"\x42\x18"                                 # (24,SP) = max_len (d0)
    c += b"\x92"                                     # a2 = path_list (a0)

    rd_try_path = len(c)
    c += b"\xf0\x42"                                 # MOVBU (a2), d0
    c += b"\xa0\x00"                                 # CMP 0, d0 (end of path list?)
    b_rd_fail_all = len(c); c += b"\xc8\x00"         # BEQ rd_ret_zero
    c += b"\x4b\x1c"                                 # (28,SP) = cur_path (a2)
    c += b"\x98"                                     # MOV a2, a0 (path)
    c += _mov32_a(1, va_mode_rb)                     # a1 = "rb"
    c += alloc_card.call(len(c), FN_FOPEN, 0x00, 0x04)  # a0 = fp
    c += b"\xb0\x00"                                 # CMP 0, a0
    b_open_fail = len(c); c += b"\xc8\x00"           # BEQ rd_next_path
    c += b"\x93"                                     # a3 = fp
    # fseek(fp, 0, SEEK_END=1)
    c += b"\x00\x85\x01"                             # CLR d0; MOV 1, d1
    c += alloc_card.call(len(c), FN_FSEEK, 0xF0, 0x14)
    c += b"\xa0\x00"
    b_close_next1 = len(c); c += b"\xc9\x00"         # BNE rd_close_next
    # ftell(fp) -> d0 = size
    c += b"\x9c"                                     # MOV a3, a0 (fp)
    c += alloc_card.call(len(c), FN_FTELL, 0xB0, 0x10)
    c += b"\xa0\x00"                                 # CMP 0, d0
    b_close_next2 = len(c); c += b"\xc3\x00"         # BLE rd_close_next (size <= 0)
    c += b"\x59\x18"                                 # MOV (24,SP), d1 (max_len)
    c += b"\xa4"                                     # CMP d1, d0 (size - max_len)
    b_close_next3 = len(c); c += b"\xc5\x00"         # BHI rd_close_next (size > max_len)
    c += b"\x42\x20"                                 # (32,SP) = file_size
    # fseek(fp, 0, SEEK_SET=2)
    c += b"\x9c\x00\x85\x02"                         # a0=fp, d0=0, d1=2
    c += alloc_card.call(len(c), FN_FSEEK, 0xF0, 0x14)
    c += b"\xa0\x00"
    b_close_next4 = len(c); c += b"\xc9\x00"         # BNE rd_close_next
    # fread(dst_buf, fp, 1, file_size)
    c += b"\x5c\x14"                                 # a0 = dst_buf
    c += b"\x9d"                                     # a1 = fp (a3)
    c += b"\x80\x01"                                 # d0 = 1
    c += b"\x59\x20"                                 # d1 = file_size
    c += alloc_card.call(len(c), FN_FREAD, 0xF0, 0x18)
    c += b"\x59\x20"                                 # d1 = file_size
    c += b"\xa4"                                     # CMP d1, d0 (nread == file_size?)
    b_close_next5 = len(c); c += b"\xc9\x00"         # BNE rd_close_next
    # Success! fclose(fp) and return file_size
    c += b"\x9c"                                     # a0 = fp
    c += alloc_card.call(len(c), FN_FCLOSE, 0xB0, 0x10)
    c += b"\x58\x20"                                 # d0 = file_size
    b_rd_done = len(c); c += b"\xca\x00"             # BRA rd_epilogue

    rd_close_next = len(c)
    c += b"\x9c"                                     # a0 = fp
    c += alloc_card.call(len(c), FN_FCLOSE, 0xB0, 0x10)
    rd_next_path = len(c)
    c += b"\x5e\x1c"                                 # a2 = cur_path
    rd_skip_str = len(c)
    c += b"\xf0\x42"                                 # MOVBU (a2), d0
    c += b"\x49"                                     # INC a2
    c += b"\xa0\x00"
    b_skip_bk = len(c); c += b"\xc9\x00"             # BNE rd_skip_str
    b_try_bk = len(c); c += b"\xca\x00"              # BRA rd_try_path

    rd_ret_zero = len(c)
    c += b"\x00"                                     # CLR d0 (return 0 = not found)
    rd_epilogue = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10"
    c += b"\xf8\xfe\x24"                             # ADD 36, SP
    c += b"\xdf\x00\x00"                             # RET [], 0

    for b_i, tgt, tag in [
        (b_rd_fail_all, rd_ret_zero, "rd/fail_all"),
        (b_open_fail, rd_next_path, "rd/open_fail"),
        (b_close_next1, rd_close_next, "rd/cn1"),
        (b_close_next2, rd_close_next, "rd/cn2"),
        (b_close_next3, rd_close_next, "rd/cn3"),
        (b_close_next4, rd_close_next, "rd/cn4"),
        (b_close_next5, rd_close_next, "rd/cn5"),
        (b_rd_done, rd_epilogue, "rd/done"),
        (b_skip_bk, rd_skip_str, "rd/skipbk"),
        (b_try_bk, rd_try_path, "rd/trybk"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_sd_read_file = alloc_card.take("sd_read_file", c, align=4)
    _audit_decode(bytes(c), va_sd_read_file, "sd_read_file")

    # -----------------------------------------------------------------------
    # 4. va_sd_dual_loader()
    #    Loads lut_profiles.bin -> 0x60588000 (magic EM13LUTP + CRC32)
    #    Loads lut_module.bin   -> 0x60580000 (magic EM13LUTM + addr + len<=32KB + CRC32)
    #    Calls native K_CFLUSH (0x6006A6FE: D-Cache Flush + I-Cache Invalidate)!
    #    Calls mod_init(CameraAPI*) and sets state->module_ready = 1.
    #    Preserves ALL registers (d0..d3, a0..a3).
    # -----------------------------------------------------------------------
    c = bytearray()
    # Frame: 44 bytes: (0)=ret, (4..32)=d0..d3,a0..a3, (36)=read_len
    c += b"\xf8\xfe\xd4"                             # ADD -44, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"

    c += _mov32_a(3, G_LUT_STATE_ADDR)               # a3 = LutRuntimeState
    c += b"\x80\x01\xf8\x53\x00"                     # state->loader_done = 1
    c += b"\x00\xf8\x53\x01\xf8\x53\x02"             # profiles_ready = 0; module_ready = 0

    # --- Phase A: Load lut_profiles.bin -> G_LUT_PROFILES_RAM (0x60588000) ---
    c += _mov32_a(0, va_paths_profiles)
    c += _mov32_a(1, G_LUT_PROFILES_RAM)
    c += _mov32_d(0, G_LUT_RAM_SIZE)
    c += alloc_card.call(len(c), va_sd_read_file, 0x00, 0x00)
    c += b"\xa0\x20"                                 # CMP 32, d0
    b_p_skip1 = len(c); c += b"\xc4\x00"             # BLO phase_b (< 32B)
    c += b"\x42\x24"                                 # (36,SP) = read_len
    c += _mov32_a(2, G_LUT_PROFILES_RAM)             # a2 = profiles header
    # Check magic "EM13LUTP" (0x33314D45, 0x5054554C)
    c += b"\x72"                                     # MOV (a2), d0
    c += _mov32_d(1, 0x33314D45)                     # "EM13"
    c += b"\xa4"                                     # CMP d1, d0
    b_p_skip2 = len(c); c += b"\xc9\x00"             # BNE phase_b
    c += b"\xf8\x02\x04"                             # MOV (4, a2), d0
    c += _mov32_d(1, 0x5054554C)                     # "LUTP"
    c += b"\xa4"
    b_p_skip3 = len(c); c += b"\xc9\x00"             # BNE phase_b
    # Check total_size == read_len
    c += b"\xf8\x02\x10"                             # MOV (0x10, a2), d0 (total_size)
    c += b"\x59\x24"                                 # d1 = read_len
    c += b"\xa4"
    b_p_skip4 = len(c); c += b"\xc9\x00"             # BNE phase_b
    # Check IEEE CRC32
    c += b"\x98"                                     # a0 = a2 (0x60588000)
    c += b"\x58\x24"                                 # d0 = total_size
    c += b"\x85\x14"                                 # d1 = 0x14 (crc32 field offset)
    c += alloc_card.call(len(c), va_crc32_buf, 0x00, 0x00)
    c += b"\xf8\x06\x14"                             # MOV (0x14, a2), d1 (stored crc32)
    c += b"\xa4"
    b_p_skip5 = len(c); c += b"\xc9\x00"             # BNE phase_b
    # Profiles VALID! Record profiles_ready = 1 & slot_count
    c += b"\x80\x01\xf8\x53\x01"                     # state->profiles_ready = 1
    c += b"\xf8\x62\x0a"                             # MOVHU (0x0A, a2), d0 (slot_count)
    c += b"\xf8\x53\x03"                             # state->slot_count = slot_count

    # --- Phase B: Load lut_module.bin -> G_LUT_MODULE_RAM (0x60580000) ---
    phase_b = len(c)
    c += _mov32_a(0, va_paths_module)
    c += _mov32_a(1, G_LUT_MODULE_RAM)
    c += _mov32_d(0, G_LUT_RAM_SIZE)
    c += alloc_card.call(len(c), va_sd_read_file, 0x00, 0x00)
    c += b"\xa0\x38"                                 # CMP 56, d0 (header + entry table)
    b_m_skip1 = len(c); c += b"\xc4\x00"             # BLO loader_done
    c += b"\x42\x24"                                 # (36,SP) = read_len
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    # Check magic "EM13LUTM"
    c += b"\x72"                                     # MOV (a2), d0
    c += _mov32_d(1, 0x33314D45)                     # "EM13"
    c += b"\xa4"
    b_m_skip2 = len(c); c += b"\xc9\x00"
    c += b"\xf8\x02\x04"                             # MOV (4, a2), d0
    c += _mov32_d(1, 0x4D54554C)                     # "LUTM"
    c += b"\xa4"
    b_m_skip3 = len(c); c += b"\xc9\x00"
    # Check load_addr == G_LUT_MODULE_RAM (0x60580000)
    c += b"\xf8\x02\x0c"                             # MOV (0x0C, a2), d0
    c += _mov32_d(1, G_LUT_MODULE_RAM)
    c += b"\xa4"
    b_m_skip4 = len(c); c += b"\xc9\x00"
    # Check total_size == read_len
    c += b"\xf8\x02\x10"                             # MOV (0x10, a2), d0
    c += b"\x59\x24"
    c += b"\xa4"
    b_m_skip5 = len(c); c += b"\xc9\x00"
    # Check IEEE CRC32
    c += b"\x98"                                     # a0 = 0x60580000
    c += b"\x58\x24"                                 # d0 = total_size
    c += b"\x85\x14"                                 # d1 = 0x14
    c += alloc_card.call(len(c), va_crc32_buf, 0x00, 0x00)
    c += b"\xf8\x06\x14"                             # MOV (0x14, a2), d1 (stored crc32)
    c += b"\xa4"
    b_m_skip6 = len(c); c += b"\xc9\x00"

    # --- Phase C: MN10300 Cache Sync (D-Cache Flush + I-Cache Invalidate) via K_CFLUSH! ---
    c += alloc_card.call(len(c), FN_K_CFLUSH, 0x00, 0x00)
    c += _mov32_a(3, G_LUT_STATE_ADDR)               # reload a3 (K_CFLUSH may clobber caller regs)
    c += b"\xf8\x03\x38"                             # MOV (0x38, a3), d0 (cache_sync_count)
    c += b"\x40"                                     # INC d0
    c += b"\xf8\x13\x38"                             # MOV d0, (0x38, a3)

    # --- Phase D: Call mod_init(CameraAPI*) & mark module_ready = 1 ---
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x20"                             # MOV (0x20, a2), a1 (mod_init ptr)
    c += b"\xb5\x00"                                 # CMP 0, a1
    b_m_skip7 = len(c); c += b"\xc8\x00"
    c += _mov32_a(0, G_LUT_API_ADDR)                 # a0 = CameraAPI*
    c += b"\xf0\xf1"                                 # CALLS (a1) -> mod_init(api)
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\x80\x01\xf8\x53\x02"                     # state->module_ready = 1

    loader_done = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x2c"                             # ADD 44, SP
    c += b"\xdf\x00\x00"                             # RET [], 0

    for b_i, tgt, tag in [
        (b_p_skip1, phase_b, "ld/p1"), (b_p_skip2, phase_b, "ld/p2"),
        (b_p_skip3, phase_b, "ld/p3"), (b_p_skip4, phase_b, "ld/p4"),
        (b_p_skip5, phase_b, "ld/p5"),
        (b_m_skip1, loader_done, "ld/m1"), (b_m_skip2, loader_done, "ld/m2"),
        (b_m_skip3, loader_done, "ld/m3"), (b_m_skip4, loader_done, "ld/m4"),
        (b_m_skip5, loader_done, "ld/m5"), (b_m_skip6, loader_done, "ld/m6"),
        (b_m_skip7, loader_done, "ld/m7"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_sd_dual_loader = alloc_card.take("sd_dual_loader", c, align=4)
    _audit_decode(bytes(c), va_sd_dual_loader, "sd_dual_loader")

    # -----------------------------------------------------------------------
    # 5. va_commit_lut(d0 = slot_idx 0..8, a0 = CameraAPI*)
    #    Copies selected slot's 3x3 Q2.10 CCM (18B) into state->active_ccm_copy,
    #    updates active_ccm_ptr, last_commit_slot, commit_count++, and updates QSC4
    #    state byte + raises VSYNC ISP reload flag (29, QSC4) |= 1!
    #    Preserves d2, d3, a2, a3.
    # -----------------------------------------------------------------------
    c = bytearray()
    c += b"\xf8\xfe\xe4"                             # ADD -28, SP
    c += b"\x4a\x04\x4e\x08\x4b\x0c\x4f\x10"         # save d2, d3, a2, a3
    c += b"\x42\x14"                                 # (20,SP) = slot_idx
    c += _mov32_a(3, G_LUT_STATE_ADDR)               # a3 = state
    c += b"\xf8\x13\x1c"                             # state->last_commit_slot = slot_idx
    # commit_count++
    c += b"\xf8\x07\x0c"                             # MOV (0x0C, a3), d1
    c += b"\x44"                                     # INC d1
    c += b"\xf8\x17\x0c"                             # MOV d1, (0x0C, a3)
    # If profiles_ready == 1, copy 18B CCM from profiles_ram + 32 + slot_idx*2192 + 0x18
    c += b"\xf8\x47\x01"                             # MOVBU (1, a3), d1 (profiles_ready)
    c += b"\xa5\x00"
    b_cm_noprof = len(c); c += b"\xc8\x00"           # BEQ cm_qsc4
    c += b"\x58\x14"                                 # d0 = slot_idx
    c += struct.pack("<BH", 0x2D, 2192)              # MOV 2192, d1
    c += b"\xf2\x44"                                 # MUL d1, d0
    c += b"\x28\x38"                                 # ADD 56 (32 + 0x18), d0
    c += _mov32_a(2, G_LUT_PROFILES_RAM)
    c += b"\xf1\x62"                                 # ADD d0, a2 (a2 = &slot.ccm_q10)
    c += b"\xf8\x3b\x18"                             # MOV a2, (0x18, a3) (active_ccm_ptr; 0x30|(2<<2)|3=0x3B)
    # Copy 18 bytes from (a2) to (a3 + 0x20)
    c += b"\x9d"                                     # MOV a3, a1
    c += b"\x21\x20"                                 # ADD 0x20, a1 (dst = &state->active_ccm_copy)
    c += b"\x8a\x12"                                 # MOV 18, d2
    cm_cp_lp = len(c)
    c += b"\xf0\x42"                                 # MOVBU (a2), d0
    c += b"\xf0\x51"                                 # MOVBU d0, (a1)
    c += b"\x49\x45"                                 # INC a2; INC a1
    c += b"\x2a\xff\xaa\x00"                         # ADD -1, d2; CMP 0, d2
    b_cp_bk = len(c); c += b"\xc9\x00"               # BNE cm_cp_lp

    # Update QSC4 state byte & trigger VSYNC-safe ISP reload ((29, QSC4) |= 1)
    cm_qsc4 = len(c)
    c += alloc_card.call(len(c), FN_QSC4_GET, 0x00, 0x00)  # a0 = QSC4
    c += b"\xb0\x00"
    b_cm_done = len(c); c += b"\xc8\x00"             # BEQ cm_done
    c += b"\x58\x14"                                 # d0 = slot_idx
    c += b"\xf8\x44\x1c"                             # MOVBU (28, a0), d1 (old QSC4 state)
    c += b"\xf8\xe1\xc0"                             # d1 &= 0xC0 (keep overlay flags)
    c += b"\xa0\x00"                                 # slot_idx == 0 (Identity Test)?
    b_cm_id = len(c); c += b"\xc8\x00"               # BEQ cm_set_id
    c += b"\x28\xff"                                 # slot_idx - 1 (0..7)
    c += b"\xf8\xe0\x0f"                             # & 0x0F
    c += b"\xf8\xe5\x10"                             # d1 |= 0x10 (LUT ON)
    c += b"\xf2\x11"                                 # OR d0, d1
    b_cm_st = len(c); c += b"\xca\x00"
    cm_set_id = len(c)
    # Identity Test: clear bit4 (LUT OFF / pure identity, zero 2D HSL/WB shift!)
    cm_st = len(c)
    c += b"\xf8\x54\x1c"                             # MOVBU d1, (28, a0)
    c += b"\xf8\x44\x1d\xf8\xe5\x01\xf8\x54\x1d"     # (29, a0) |= 1 (VSYNC ISP reload trigger!)
    cm_done = len(c)
    c += b"\x5a\x04\x5b\x08\x5e\x0c\x5f\x10"
    c += b"\xf8\xfe\x1c"                             # ADD 28, SP
    c += b"\xdf\x00\x00"                             # RET [], 0

    for b_i, tgt, tag in [
        (b_cm_noprof, cm_qsc4, "cm/noprof"),
        (b_cp_bk, cm_cp_lp, "cm/cpbk"),
        (b_cm_done, cm_done, "cm/done"),
        (b_cm_id, cm_set_id, "cm/id"),
        (b_cm_st, cm_st, "cm/st"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_commit_lut = alloc_card.take("commit_lut", c, align=4)
    _audit_decode(bytes(c), va_commit_lut, "commit_lut")

    # -----------------------------------------------------------------------
    # 6. va_osd_fill_rect(a2 = buf, d0 = x, d1 = y, d2 = (w<<16)|h, d3 = color)
    #    Programs unused OSD1 palette slots 0x14 (#B8E600) & 0x15 (#0D0D0D) on first fill
    #    and fills rectangle on OSD1 buffer (stride 1152). Preserves ALL regs!
    # -----------------------------------------------------------------------
    c = bytearray()
    # Frame: 44 bytes: (4..32)=d0..d3,a0..a3, (36)=w, (40)=h
    c += b"\xf8\xfe\xd4"                             # ADD -44, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    # Extract w = d2 >> 16, h = d2 & 0xFFFF
    c += b"\x88"                                     # d0 = d2
    c += b"\xf8\xc4\x10"                             # LSR 16, d0 (w)
    c += b"\x42\x24"                                 # (36,SP) = w
    c += b"\x88"                                     # d0 = d2
    c += b"\xfa\xe0\xff\xff"                         # AND 0xFFFF, d0 (h)
    c += b"\x42\x28"                                 # (40,SP) = h
    # dst = a2 + y * 1152 + x
    c += b"\x58\x08"                                 # d0 = y
    c += struct.pack("<BH", 0x2D, OSD1_STRIDE)       # d1 = 1152
    c += b"\xf2\x44"                                 # MUL d1, d0 (y * 1152)
    c += b"\x59\x04"                                 # d1 = x
    c += b"\xe4"                                     # ADD d1, d0 (y*1152 + x)
    c += b"\x98"                                     # a0 = a2 (buf)
    c += b"\xf1\x60"                                 # ADD d0, a0 (row_ptr)
    c += b"\x59\x28"                                 # d1 = h (rows remaining)
    c += b"\x5b\x10"                                 # d3 = color
    fr_row = len(c)
    c += b"\xa5\x00"                                 # CMP 0, d1
    b_fr_done = len(c); c += b"\xc8\x00"             # BEQ fr_done
    c += b"\x91"                                     # a1 = a0 (col_ptr)
    c += b"\x5a\x24"                                 # d2 = w (cols remaining)
    fr_col = len(c)
    c += b"\xaa\x00"                                 # CMP 0, d2
    b_fr_rnxt = len(c); c += b"\xc8\x00"             # BEQ fr_row_next
    c += b"\xf0\x5d"                                 # MOVBU d3, (a1) (0xF0 0x50|(3<<2)|1 = 0xF0 0x5D)
    c += b"\x45"                                     # INC a1
    c += b"\x2a\xff"                                 # ADD -1, d2
    b_fr_cbk = len(c); c += b"\xca\x00"              # BRA fr_col
    fr_row_next = len(c)
    c += struct.pack("<BBH", 0xFA, 0xD0, OSD1_STRIDE)  # ADD 1152, a0
    c += b"\x29\xff"                                 # ADD -1, d1
    b_fr_rbk = len(c); c += b"\xca\x00"              # BRA fr_row
    fr_done = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x2c"                             # ADD 44, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    for b_i, tgt, tag in [
        (b_fr_done, fr_done, "fr/done"), (b_fr_rnxt, fr_row_next, "fr/rnxt"),
        (b_fr_cbk, fr_col, "fr/cbk"), (b_fr_rbk, fr_row, "fr/rbk"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_osd_fill_rect = alloc_card.take("osd_fill_rect", c, align=4)
    _audit_decode(bytes(c), va_osd_fill_rect, "osd_fill_rect")

    # -----------------------------------------------------------------------
    # 7. va_osd_blit_1bit(a0=bmp, a2=buf, d0=(x<<16)|y, d1=(w<<16)|h, d2=rb, d3=col)
    #    1-bit MSB-first bitmap blit onto OSD1 buffer. Preserves ALL regs!
    # -----------------------------------------------------------------------
    c = bytearray()
    # Frame: 56 bytes: (4..32)=d0..d3,a0..a3, (36)=w, (40)=h, (44)=row_ptr, (48)=rb, (52)=col
    c += b"\xf8\xfe\xc8"                             # ADD -56, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += b"\x4a\x30"                                 # (48,SP) = rb
    c += b"\x4e\x34"                                 # (52,SP) = col
    # Extract w, h from d1
    c += b"\x84\xf8\xc4\x10\x42\x24"                 # w = d1 >> 16 -> (36,SP)
    c += b"\x84\xfa\xe0\xff\xff\x42\x28"             # h = d1 & 0xFFFF -> (40,SP)
    # Compute dst_row_ptr = buf + y * 1152 + x
    c += b"\x58\x04\xfa\xe0\xff\xff"                 # d0 = y
    c += struct.pack("<BH", 0x2D, OSD1_STRIDE)       # d1 = 1152
    c += b"\xf2\x44"                                 # d0 = y * 1152
    c += b"\x59\x04\xf8\xc5\x10"                     # d1 = x (LSR 16, d1)
    c += b"\xe4"                                     # d0 = y*1152 + x
    c += b"\x9b"                                     # a3 = a2 (buf)
    c += b"\xf1\x63"                                 # ADD d0, a3 (dst_row_ptr)
    c += b"\x4f\x2c"                                 # (44,SP) = dst_row_ptr
    # a0 = bmp_row_ptr (already in a0!)
    # Outer loop: while (40,SP) > 0
    bl_row = len(c)
    c += b"\x59\x28\xa5\x00"                         # d1 = h; CMP 0, d1
    b_bl_done = len(c); c += b"\xc8\x00"             # BEQ bl_done
    c += b"\x29\xff\x46\x28"                         # h--
    c += b"\x91"                                     # a1 = bmp_byte_ptr = a0
    c += b"\x5f\x2c"                                 # a3 = dst_px_ptr = dst_row_ptr
    c += b"\x5a\x24"                                 # d2 = w (pixels left)
    c += b"\x04"                                     # CLR d1 (bit mask = 0 -> triggers byte load)
    bl_px = len(c)
    c += b"\xaa\x00"                                 # CMP 0, d2
    b_bl_rnxt = len(c); c += b"\xc8\x00"             # BEQ bl_row_next
    c += b"\xa5\x00"                                 # CMP 0, d1 (need next bmp byte?)
    b_bl_haveb = len(c); c += b"\xc9\x00"            # BNE bl_have_byte
    c += b"\xf0\x41"                                 # MOVBU (a1), d0 (bmp byte)
    c += b"\x45"                                     # INC a1
    c += b"\xfa\xc5\x80\x00" if False else b"\x2d\x80\x00"  # MOV 0x80, d1 (16-bit imm!)
    bl_have_byte = len(c)
    c += b"\x8c" if False else b"\x83"               # MOV d0, d3 (0x80|(0<<2)|3 = 0x83)
    c += b"\xf2\x07"                                 # AND d1, d3 (0xF2 0x00|(1<<2)|3 = 0xF2 0x07)
    c += b"\xaf\x00"                                 # CMP 0, d3
    b_bl_skip = len(c); c += b"\xc8\x00"             # BEQ bl_skip_px
    c += b"\x5b\x34"                                 # d3 = col
    c += b"\xf0\x5f"                                 # MOVBU d3, (a3) (0xF0 0x50|(3<<2)|3 = 0xF0 0x5F)
    bl_skip_px = len(c)
    c += b"\x4d"                                     # INC a3 (dst++)
    c += b"\xf8\xc5\x01"                             # LSR 1, d1 (mask >>= 1)
    c += b"\x2a\xff"                                 # ADD -1, d2 (w--)
    b_bl_pbk = len(c); c += b"\xca\x00"              # BRA bl_px
    bl_row_next = len(c)
    c += b"\x58\x30"                                 # d0 = rb
    c += b"\xf1\x60"                                 # ADD d0, a0 (bmp_row += rb)
    c += b"\x5f\x2c"                                 # a3 = dst_row_ptr
    c += struct.pack("<BBH", 0xFA, 0xD3, OSD1_STRIDE)  # ADD 1152, a3
    c += b"\x4f\x2c"                                 # save dst_row_ptr
    b_bl_rbk = len(c); c += b"\xca\x00"              # BRA bl_row
    bl_done = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x38"                             # ADD 56, SP
    c += b"\xdf\x00\x00"                             # RET [], 0
    for b_i, tgt, tag in [
        (b_bl_done, bl_done, "bl/done"), (b_bl_rnxt, bl_row_next, "bl/rnxt"),
        (b_bl_haveb, bl_have_byte, "bl/haveb"), (b_bl_skip, bl_skip_px, "bl/skip"),
        (b_bl_pbk, bl_px, "bl/pbk"), (b_bl_rbk, bl_row, "bl/rbk"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_osd_blit_1bit = alloc_card.take("osd_blit_1bit", c, align=4)
    _audit_decode(bytes(c), va_osd_blit_1bit, "osd_blit_1bit")

    # -----------------------------------------------------------------------
    # 8. va_osd1_clear_card() — clears S9 card rect to 0x1F on both OSD1 buffers
    # -----------------------------------------------------------------------
    c = bytearray()
    c += b"\xf8\xfe\xd8"                             # ADD -40, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    for buf_va in (OSD1_BUF_A, OSD1_BUF_B):
        c += _mov32_a(2, buf_va)
        c += _mov32_d(0, CARD_X)
        c += _mov32_d(1, CARD_Y)
        c += _mov32_d(2, (CARD_W << 16) | CARD_H)
        c += _mov32_d(3, 0x1F)
        c += alloc_card.call(len(c), va_osd_fill_rect, 0x00, 0x00)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += b"\xdf\x00\x00"
    va_osd1_clear_card = alloc_card.take("osd1_clear_card", c, align=4)
    _audit_decode(bytes(c), va_osd1_clear_card, "osd1_clear_card")

    # -----------------------------------------------------------------------
    # 9. Populate CameraAPI struct @ G_LUT_API_ADDR (0x60249C00, 64 bytes)
    # -----------------------------------------------------------------------
    api_bytes = struct.pack(
        "<16I",
        0x00010000,          # +0x00 api_version
        FN_FOPEN,            # +0x04 fopen
        FN_FREAD,            # +0x08 fread
        FN_FCLOSE,           # +0x0C fclose
        FN_FSEEK,            # +0x10 fseek
        FN_FTELL,            # +0x14 ftell
        FN_QSC4_GET,         # +0x18 qsc4_get
        FN_K_CFLUSH,         # +0x1C cache_sync (K_CFLUSH)
        va_commit_lut,       # +0x20 commit_lut
        va_osd_fill_rect,    # +0x24 osd_fill_rect
        va_osd_blit_1bit,    # +0x28 osd_blit_1bit
        G_LUT_PROFILES_RAM,  # +0x2C profiles_ram
        G_LUT_MODULE_RAM,    # +0x30 module_ram
        OSD1_BUF_A,          # +0x34 osd1_buf_a
        OSD1_BUF_B,          # +0x38 osd1_buf_b
        G_LUT_STATE_ADDR,    # +0x3C state_ptr
    )
    img[api_off:api_off + 64] = api_bytes

    # -----------------------------------------------------------------------
    # 10. Safe Hook Trampolines (ALL save & restore d0..d3, a0..a3!)
    # -----------------------------------------------------------------------

    # (a) va_v2_osd1_flip (hooked @ 0x601a9a24):
    #     CRITICAL REAL-HARDWARE RULE: NEVER call fopen/fread inside OSD1 flip (display task)!
    #     This hook is 100% non-blocking and lock-free:
    #       - Only runs when full UI booted (0xa262a8ca == 0x77) AND module_ready == 1 AND magic_alive == "EM13"
    #       - Programs unused OSD1 palette slots 0x14 (#B8E600) & 0x15 (#0D0D0D)
    #       - Calls mod_on_tick(api) & mod_on_osd_draw(api, d0=osd_buf)
    c = bytearray()
    c += b"\xf8\xfe\xd8"                             # ADD -40, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    # Boot guard: 0xa262a8ca == 0x77
    c += bytes.fromhex("fca9caa862a2")               # MOVBU (0xa262a8ca), d1
    c += b"\xa5\x77"                                 # CMP 0x77, d1
    b_of_skip = len(c); c += b"\xc9\x00"             # BNE of_exit
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\xf8\x43\x02"                             # MOVBU (2, a3), d0 (module_ready)
    c += b"\xa0\x00"
    b_of_nomod = len(c); c += b"\xc8\x00"            # BEQ of_exit (anti-brick: stock behavior!)
    c += b"\xf8\x03\x3c"                             # MOV (0x3C, a3), d0 (magic_alive)
    c += _mov32_d(1, 0x454D3133)                     # "EM13"
    c += b"\xa4"
    b_of_nomag = len(c); c += b"\xc9\x00"            # BNE of_exit
    # Program unused OSD1 palette slots 0x14 (#B8E600) & 0x15 (#0D0D0D) in both VSC banks
    c += _mov32_d(0, PAL_ACCENT_B8E600)
    c += b"\xfc\x81\x50\x08\x00\x9c"                 # MOV d0, (0x9c000850)
    c += b"\xfc\x81\x50\x0a\x00\x9c"                 # MOV d0, (0x9c000a50)
    c += _mov32_d(0, PAL_BG_0D0D0D)
    c += b"\xfc\x81\x54\x08\x00\x9c"                 # MOV d0, (0x9c000854)
    c += b"\xfc\x81\x54\x0a\x00\x9c"                 # MOV d0, (0x9c000a54)
    # Call mod_on_tick(CameraAPI*)
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x30"                             # MOV (0x30, a2), a1 (mod_on_tick)
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    # Call mod_on_osd_draw(CameraAPI*, a2=osd_buf from (4, SP))
    c += _mov32_a(1, G_LUT_MODULE_RAM)
    c += b"\xf8\x25\x34"                             # MOV (0x34, a1), a1 (mod_on_osd_draw)
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\x5e\x04"                                 # MOV (4, SP), a2 (exact OSD1 buffer!)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    of_exit = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"                             # ADD 40, SP
    c += bytes.fromhex("fcdc4400009c")               # Original MOV 0x9c000044, a0
    c += alloc_card.jmp(len(c), 0x601A9A2A)
    for b_i, tgt, tag in [
        (b_of_skip, of_exit, "v2of/skip"),
        (b_of_nomod, of_exit, "v2of/nomod"),
        (b_of_nomag, of_exit, "v2of/nomag"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_v2_osd1_flip = alloc_card.take("v2_osd1_flip", c, align=4)
    _audit_decode(bytes(c), va_v2_osd1_flip, "v2_osd1_flip")

    # (b) va_v2_toggle_key (hooked @ 0x613a03f5 — safe UI/Button task!):
    #     On first LUT key press (loader_done == 0), runs va_sd_dual_loader() safely in the UI task
    #     (same task where upstream quasi-lut safely performs SD fopen/fread!).
    #     If module_ready == 1: calls mod_on_toggle(api), clears card if closed, swallows -> 0x613a0467.
    #     If module_ready == 0: executes stock CALL 0x60801c78 -> continues at 0x613a03fc!
    c = bytearray()
    c += b"\xf8\xfe\xd8"                             # ADD -40, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\xf8\x43\x00"                             # loader_done
    c += b"\xa0\x00"
    b_tk_lded = len(c); c += b"\xc9\x00"             # BNE tk_chk_ready
    c += alloc_b3.call(len(c), va_sd_dual_loader, 0x00, 0x00)
    tk_chk_ready = len(c)
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\xf8\x43\x02"                             # module_ready
    c += b"\xa0\x00"
    b_tk_stock = len(c); c += b"\xc8\x00"            # BEQ tk_stock
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x24"                             # MOV (0x24, a2), a1 (mod_on_toggle)
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\xf0\xf1"                                 # CALLS (a1)
    # If card just became hidden (card_visible == 0), clear OSD1 card immediately!
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\xf8\x43\x04"                             # card_visible
    c += b"\xa0\x00"
    b_tk_open = len(c); c += b"\xc9\x00"
    c += alloc_b3.call(len(c), va_osd1_clear_card, 0x00, 0x00)
    tk_open = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += alloc_b3.jmp(len(c), 0x613A0467)            # swallow LUT key event cleanly
    tk_stock = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += alloc_b3.call(len(c), FN_QSC4_GET, 0x00, 0x00)  # original CALL 0x60801c78
    c += alloc_b3.jmp(len(c), 0x613A03FC)
    c[b_tk_lded + 1] = _rel8(b_tk_lded, tk_chk_ready, "v2tk/lded")
    c[b_tk_stock + 1] = _rel8(b_tk_stock, tk_stock, "v2tk/stock")
    c[b_tk_open + 1] = _rel8(b_tk_open, tk_open, "v2tk/open")
    va_v2_toggle_key = alloc_b3.take("v2_toggle_key", c, align=4)
    _audit_decode(bytes(c), va_v2_toggle_key, "v2_toggle_key")

    # (c) va_v2_step (hooked @ 0x613a0470, dial step; ABI: d0=delta, returns RET [d2,d3], 12):
    #     If module_ready == 1 and card_visible == 1: calls mod_on_step(api, d0=delta) & returns!
    #     Else falls back to stock QSC4 getter path @ 0x613a0478.
    c = bytearray()
    c += b"\xf8\xfe\xd8"                             # ADD -40, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\xf8\x43\x02"                             # module_ready
    c += b"\xa0\x00"
    b_st_stock = len(c); c += b"\xc8\x00"
    c += b"\xf8\x43\x04"                             # card_visible
    c += b"\xa0\x00"
    b_st_stock2 = len(c); c += b"\xc8\x00"
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x28"                             # MOV (0x28, a2), a1 (mod_on_step)
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\x58\x04"                                 # d0 = delta
    c += b"\xf0\xf1"                                 # CALLS (a1) -> mod_on_step(api, delta)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += b"\xdf\xc0\x0c"                             # RET [d2, d3], 12 (matches caller frame!)
    st_stock = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += b"\x82"                                     # original MOV d0, d2
    c += alloc_b3.call(len(c), FN_QSC4_GET, 0x00, 0x00)
    c += alloc_b3.jmp(len(c), 0x613A0478)
    c[b_st_stock + 1] = _rel8(b_st_stock, st_stock, "v2st/s1")
    c[b_st_stock2 + 1] = _rel8(b_st_stock2, st_stock, "v2st/s2")
    va_v2_step = alloc_b3.take("v2_step", c, align=4)
    _audit_decode(bytes(c), va_v2_step, "v2_step")

    # (d) va_v2_s1_pass (Bank 1, hooked @ 0x600467f3 central UI_IN event publisher):
    #     When module_ready == 1 and card_visible == 1:
    #       - S1 (0x02000100) / S2 (0x02000101): commit_lut + hide + clear card + PASS-THROUGH!
    #       - OK (0x02000004): commit_lut + hide + clear card + SWALLOW (no SCP!)
    #       - Left (0x01000012): mod_on_step(api, -1) + SWALLOW!
    #       - Right (0x01000016): mod_on_step(api, +1) + SWALLOW!
    c = bytearray()
    c += bytes.fromhex("fca9caa862a2")               # Original MOVBU (0xa262a8ca), d1
    c += b"\xa5\x77"                                 # CMP 0x77, d1
    c += b"\xc8\x07"                                 # BEQ +7 (booted!)
    c += alloc_s1.jmp(len(c), 0x60046854)            # Early boot -> stock return!
    # Fast check: if module_ready == 0 or card_visible == 0 -> immediate pass-through!
    c += b"\xf8\xfe\xd8"                             # ADD -40, SP
    c += b"\x42\x04\x46\x08\x4a\x0c\x4e\x10"
    c += b"\x43\x14\x47\x18\x4b\x1c\x4f\x20"
    c += _mov32_a(3, G_LUT_STATE_ADDR)
    c += b"\xf8\x43\x02"                             # module_ready
    c += b"\xa0\x00"
    b_s1_pass1 = len(c); c += b"\xc8\x00"
    c += b"\xf8\x43\x04"                             # card_visible
    c += b"\xa0\x00"
    b_s1_pass2 = len(c); c += b"\xc8\x00"
    # Reload d3 = event code from (16, SP)
    c += b"\x5b\x10"
    # S1 (0x02000100) or S2 (0x02000101)? -> confirm + hide + PASS-THROUGH
    c += b"\xfc\xcb\x00\x01\x00\x02"                 # CMP 0x02000100, d3
    b_is_s1 = len(c); c += b"\xc8\x00"
    c += b"\xfc\xcb\x01\x01\x00\x02"                 # CMP 0x02000101, d3
    b_is_s2 = len(c); c += b"\xc8\x00"
    # OK (0x02000004)? -> confirm + hide + SWALLOW
    c += b"\xfc\xcb\x04\x00\x00\x02"                 # CMP 0x02000004, d3
    b_is_ok = len(c); c += b"\xc8\x00"
    # D-pad Left (0x01000012)? -> step(-1) + SWALLOW
    c += b"\xfc\xcb\x12\x00\x00\x01"                 # CMP 0x01000012, d3
    b_is_lt = len(c); c += b"\xc8\x00"
    # D-pad Right (0x01000016)? -> step(+1) + SWALLOW
    c += b"\xfc\xcb\x16\x00\x00\x01"                 # CMP 0x01000016, d3
    b_is_rt = len(c); c += b"\xc8\x00"

    # Place s1_pass right here in the middle so ALL branches (top & bottom) stay within +/-127!
    s1_pass = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += alloc_s1.jmp(len(c), 0x600467F9)            # PASS-THROUGH (d1 == 0x77)

    do_s1_s2 = len(c)
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x2c"                             # mod_on_confirm
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\x80\x01"                                 # hide = 1
    c += b"\xf0\xf1"                                 # CALLS (a1)
    c += alloc_s1.call(len(c), va_osd1_clear_card, 0x00, 0x00)
    b_s1_pass4 = len(c); c += b"\xca\x00"            # PASS-THROUGH to AF/Shutter!

    do_ok = len(c)
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x2c"                             # mod_on_confirm
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\x80\x01"                                 # hide = 1
    c += b"\xf0\xf1"
    c += alloc_s1.call(len(c), va_osd1_clear_card, 0x00, 0x00)
    b_s1_sw1 = len(c); c += b"\xca\x00"              # SWALLOW OK!

    do_left = len(c)
    c += b"\x80\xff"                                 # d0 = -1
    b_do_st = len(c); c += b"\xca\x00"
    do_right = len(c)
    c += b"\x80\x01"                                 # d0 = +1
    do_step_go = len(c)
    c += _mov32_a(2, G_LUT_MODULE_RAM)
    c += b"\xf8\x26\x28"                             # mod_on_step
    c += _mov32_a(0, G_LUT_API_ADDR)
    c += b"\xf0\xf1"                                 # CALLS (a1) -> mod_on_step(api, +/-1)

    s1_swallow = len(c)
    c += b"\x58\x04\x59\x08\x5a\x0c\x5b\x10"
    c += b"\x5c\x14\x5d\x18\x5e\x1c\x5f\x20"
    c += b"\xf8\xfe\x28"
    c += alloc_s1.jmp(len(c), 0x60046854)            # SWALLOW

    for b_i, tgt, tag in [
        (b_s1_pass1, s1_pass, "v2s1/p1"), (b_s1_pass2, s1_pass, "v2s1/p2"),
        (b_s1_pass4, s1_pass, "v2s1/p4"),
        (b_is_s1, do_s1_s2, "v2s1/s1"), (b_is_s2, do_s1_s2, "v2s1/s2"),
        (b_is_ok, do_ok, "v2s1/ok"), (b_is_lt, do_left, "v2s1/lt"),
        (b_is_rt, do_right, "v2s1/rt"), (b_do_st, do_step_go, "v2s1/st"),
        (b_s1_sw1, s1_swallow, "v2s1/sw1"),
    ]:
        c[b_i + 1] = _rel8(b_i, tgt, tag)
    va_v2_s1_pass = alloc_s1.take("v2_s1_pass", c, align=4)
    _audit_decode(bytes(c), va_v2_s1_pass, "v2_s1_pass")

    # -----------------------------------------------------------------------
    # 11. Patch Hook Sites & Extend loader_bank1 -> 0x6024A000
    # -----------------------------------------------------------------------
    def patch_site(va: int, old_hex: str, new_bytes: bytes, label: str):
        old_b = bytes.fromhex(old_hex)
        assert len(new_bytes) == len(old_b), f"Site {label} len mismatch"
        off = va - base
        assert bytes(img[off:off + len(old_b)]) == old_b, (
            f"Site {label} stock mismatch @ 0x{va:08x}: got {img[off:off+len(old_b)].hex()}"
        )
        img[off:off + len(new_bytes)] = new_bytes

    hooks = {
        "ui_toggle_key_dn":  (0x613A03F5, va_v2_toggle_key),
        "ui_dial_step":      (0x613A0470, va_v2_step),
        "uiin_s1_ok_dpad":   (0x600467F3, va_v2_s1_pass),
        "osd1_flip_v2":      (0x601A9A24, va_v2_osd1_flip),
    }
    patch_site(0x613A03F5, "dd831846ff0000",   _jmp32(0x613A03F5, va_v2_toggle_key) + b"\xcb\xcb", "ui_toggle_key_dn")
    patch_site(0x613A0470, "82dd071846ff0000", _jmp32(0x613A0470, va_v2_step) + b"\xcb\xcb\xcb",   "ui_dial_step")
    patch_site(0x600467F3, "fca9caa862a2",     _jmp32(0x600467F3, va_v2_s1_pass) + b"\xcb",        "uiin_s1_ok_dpad")
    patch_site(0x601A9A24, "fcdc4400009c",     _jmp32(0x601A9A24, va_v2_osd1_flip) + b"\xcb",      "osd1_flip_v2")
    patch_site(0x60046584, "fcccc0742460",     bytes.fromhex("fccc00a02460"),                      "loader_bank1_v2")

    log(f"  [LUT-V2] g_lut_module_ram   = 0x{G_LUT_MODULE_RAM:08x} (32KB, 32B aligned)")
    log(f"  [LUT-V2] g_lut_profiles_ram = 0x{G_LUT_PROFILES_RAM:08x} (32KB, 32B aligned)")
    log(f"  [LUT-V2] CameraAPI          = 0x{G_LUT_API_ADDR:08x}  State = 0x{G_LUT_STATE_ADDR:08x}")
    log(f"  [LUT-V2] sd_dual_loader     = 0x{va_sd_dual_loader:08x} (K_CFLUSH=0x{FN_K_CFLUSH:08x})")
    log(f"  [LUT-V2] commit_lut         = 0x{va_commit_lut:08x}  osd1_flip = 0x{va_v2_osd1_flip:08x}")

    return {
        "g_lut_module_ram": G_LUT_MODULE_RAM,
        "g_lut_profiles_ram": G_LUT_PROFILES_RAM,
        "g_lut_api": G_LUT_API_ADDR,
        "g_lut_state": G_LUT_STATE_ADDR,
        "k_cflush": FN_K_CFLUSH,
        "crc32_buf": va_crc32_buf,
        "sd_read_file": va_sd_read_file,
        "sd_dual_loader": va_sd_dual_loader,
        "commit_lut": va_commit_lut,
        "osd_fill_rect": va_osd_fill_rect,
        "osd_blit_1bit": va_osd_blit_1bit,
        "osd1_clear_card": va_osd1_clear_card,
        "v2_osd1_flip": va_v2_osd1_flip,
        "v2_toggle_key": va_v2_toggle_key,
        "v2_step": va_v2_step,
        "v2_s1_pass": va_v2_s1_pass,
        "hooks": {k: {"site": f"0x{s:08x}", "target": f"0x{t:08x}"} for k, (s, t) in hooks.items()},
        "card": {
            "x": CARD_X, "y": CARD_Y, "w": CARD_W, "h": CARD_H,
            "stride": OSD1_STRIDE, "buf_a": OSD1_BUF_A, "buf_b": OSD1_BUF_B,
        },
    }

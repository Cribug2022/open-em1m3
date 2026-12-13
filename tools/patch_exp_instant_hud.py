#!/usr/bin/env python3
"""Surgical 22-byte fix on top of real-hardware-proven `build/E1399999_EXP.BIN`.

Root cause of "color switches immediately, bottom-right LUT name doesn't update":
  - `stepper` (0x613a0470) writes `(28, a0)` (ISP immediately switches color) and returns,
    WITHOUT setting bit 0 of `(29, a0)` (the bottom-right HUD badge dirty flag checked by
    `hud_refresh` @ 0x616406b0).
  - The D-pad handler (0x607f1b66) manually set `(29, a0) |= 1` after calling `stepper`,
    but the dial-spin handlers called `stepper` directly and left `(29, a0)` bit 0 = 0
    until the LUT key was released!

Surgical Fix (ONLY 22 bytes in Block 0; 0 bytes changed in boot/UI_IN/OSD1/SD/Blocks 1..5):
  - 0x613a04a2 (8B before untouched RET @ 0x613a04aa):
      JMP 0x607f1d40; NOP; NOP; NOP
  - 0x607f1d40 (22B in already-loaded 0xFF cave next to 0x607f1c00):
      OR 48, d1
      OR d0, d1
      MOVBU d1, (28, a0)
      MOVBU (29, a0), d1
      OR 1, d1
      MOVBU d1, (29, a0)
      JMP 0x613a04aa
"""
from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
sys.path.insert(0, str(ROOT))

import modcore  # noqa: E402
import olyfw  # noqa: E402
from mn103 import mn103  # noqa: E402
from build_custom_e139 import write_om_emu_patch_json  # noqa: E402

BASE = modcore.BASE  # 0x60021020
STOCK = ROOT / "stock" / "OLY_E_139_1600_0000_0000.BIN"
EXP_IN = ROOT / "build" / "E1399999_EXP.BIN"
OUT_BUILD = ROOT / "build" / "E1399999_EXP_FASTNAME.BIN"
OUT_TRY = Path(r"D:\奥林巴斯_em13_try\E1399999_EXP_FASTNAME.BIN")
SESSION_MJS = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"

HOOK_VA = 0x613A04A2
RET_VA  = 0x613A04AA
STUB_VA = 0x607F1D40


def jmp32(src: int, dst: int) -> bytes:
    return b"\xdc" + struct.pack("<i", dst - src)


def decode_verify(buf: bytes, va0: int, label: str) -> None:
    pos = 0
    print(f"  [{label}] disassembly @ 0x{va0:08x} ({len(buf)}B):")
    while pos < len(buf):
        r = mn103.decode(buf, pos, va0 + pos)
        assert r is not None, f"Decode failed at 0x{va0+pos:08x}"
        ln, txt, _ = r
        assert "???" not in txt, f"Unknown opcode at 0x{va0+pos:08x}: {txt}"
        print(f"    0x{va0+pos:08x}: {buf[pos:pos+ln].hex():<14s} {txt}")
        pos += ln


def main() -> int:
    assert EXP_IN.exists(), f"Missing {EXP_IN}"
    exp_bytes = olyfw.read(str(EXP_IN))
    blocks = olyfw.unpack_blocks(exp_bytes)
    assert len(blocks) == 6 and all(b["stored"] == b["calc"] for b in blocks), "Bad EXP input checksums"

    main_raw = blocks[0]["plain"]
    img_before = modcore.runtime_image(main_raw)
    img = bytearray(img_before)

    # 1. Verify exact bytes in EXP before patching
    hook_off = HOOK_VA - BASE
    ret_off  = RET_VA - BASE
    stub_off = STUB_VA - BASE
    exp_hook = bytes.fromhex("f8e530f211f8541c")  # OR 48,d1; OR d0,d1; MOVBU d1,(28,a0)
    exp_ret  = bytes.fromhex("dfc00c")            # RET [d2,d3],12
    assert bytes(img[hook_off:hook_off + 8]) == exp_hook, f"Hook mismatch: {img[hook_off:hook_off+8].hex()}"
    assert bytes(img[ret_off:ret_off + 3]) == exp_ret, f"RET mismatch: {img[ret_off:ret_off+3].hex()}"
    assert all(b == 0xFF for b in img[stub_off:stub_off + 32]), "Cave 0x607f1d40 not free 0xFF!"

    # 2. Assemble surgical 8B hook + 22B stub (0 stack bytes, 0 extra regs clobbered)
    hook_patch = jmp32(HOOK_VA, STUB_VA) + b"\xcb\xcb\xcb"  # JMP 0x607f1d40; NOP; NOP; NOP
    stub = bytearray()
    stub += bytes.fromhex("f8e530")  # OR 48, d1
    stub += bytes.fromhex("f211")    # OR d0, d1
    stub += bytes.fromhex("f8541c")  # MOVBU d1, (28, a0)
    stub += bytes.fromhex("f8441d")  # MOVBU (29, a0), d1
    stub += bytes.fromhex("f8e501")  # OR 1, d1  <-- immediately mark bottom-right LUT name dirty!
    stub += bytes.fromhex("f8541d")  # MOVBU d1, (29, a0)
    stub += jmp32(STUB_VA + len(stub), RET_VA)  # JMP 0x613a04aa (untouched RET)

    assert len(hook_patch) == 8
    assert len(stub) == 22
    decode_verify(hook_patch, HOOK_VA, "hook")
    decode_verify(bytes(stub), STUB_VA, "stub")

    img[hook_off:hook_off + len(hook_patch)] = hook_patch
    img[stub_off:stub_off + len(stub)] = stub

    # Verify EXACT diff vs E1399999_EXP.BIN is ONLY those 2 tiny sites!
    diff_bytes = sum(a != b for a, b in zip(img_before, img))
    print(f"  Total Block-0 runtime bytes changed vs E1399999_EXP.BIN: {diff_bytes} bytes")
    assert diff_bytes <= 31, f"Unexpected diff size: {diff_bytes}"

    # 3. Rebuild Block 0 and repack all 6 blocks (Blocks 1..5 byte-for-byte identical to EXP!)
    out_main = modcore.rebuild_main(main_raw, img)
    out = bytearray()
    for i, b in enumerate(blocks):
        plain = out_main if i == 0 else b["plain"]
        out += olyfw.build_block(b["head"], plain, b["tail"])

    assert len(out) == len(exp_bytes), "Output size mismatch!"
    OUT_BUILD.write_bytes(out)
    again = olyfw.unpack_blocks(OUT_BUILD.read_bytes())
    assert len(again) == 6 and all(b["stored"] == b["calc"] for b in again), "Output checksum FAIL!"
    for i in range(1, 6):
        assert again[i]["plain"] == blocks[i]["plain"], f"Block {i} unexpectedly changed!"

    # Export om-emu overlay for boot verification
    stock_bytes = olyfw.read(str(STOCK))
    stock_img = modcore.runtime_image(olyfw.unpack_blocks(stock_bytes)[0]["plain"])
    patch_json = OUT_BUILD.with_suffix(".om_emu_patch.json")
    write_om_emu_patch_json(stock_bytes, stock_img, img, patch_json)

    # Copy to D:\奥林巴斯_em13_try
    OUT_TRY.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(OUT_BUILD, OUT_TRY)
    sha = hashlib.sha256(out).hexdigest()
    print(f"SUCCESS: wrote {OUT_BUILD} & {OUT_TRY}")
    print(f"  Size={len(out)} B, SHA-256={sha}, Blocks 1..5 identical to E1399999_EXP.BIN")

    # 4. Run om-emu boot + zero-fault check
    emu_out = ROOT / "build" / "verify_exp_fastname"
    emu_out.mkdir(parents=True, exist_ok=True)
    sc = emu_out / "session.txt"
    sc.write_text("wait:3000\nok:down\nwait:200\nok:up\nwait:300\nmenu:down\nwait:200\nmenu:up\nwait:300\n", encoding="utf-8")
    r = subprocess.run(
        ["node", str(SESSION_MJS), "--model", "E139", "--patch", f"{patch_json}#custom_e139",
         "--no-card", "--out", str(emu_out), "--script", str(sc)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    (emu_out / "run.log").write_text(r.stdout + "\n" + r.stderr, encoding="utf-8")
    print(f"  om-emu clean boot check: exit={r.returncode}")
    assert r.returncode == 0, f"om-emu failed: {r.stderr[-400:]}"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

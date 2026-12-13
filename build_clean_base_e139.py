#!/usr/bin/env python3
"""Build Zero-LUT Clean Plugin-Loader Base Firmware + Non-LUT Mods for E-M1 Mark III (E139 v1.6).

Starts from 100% pure stock `stock/OLY_E_139_1600_0000_0000.BIN`, strips ALL LUT tables,
old UI popups, and unstable LUT shortcut hooks (Zero LUT in Base Firmware), applies ONLY
the user-selected non-LUT enhancements:
  - wifi-5ghz       (5 GHz Wi-Fi hotspot unlock)
  - iso_auto_low    (Auto ISO low floor unlock)
  - stack_any_lens  (Focus stacking on any lens)
  - ring-native     (Native Panasonic/Leica physical aperture ring support)
  - panorama (xpan) (Hasselblad XPAN 65:24 aspect ratio + XPAN icons)
  - high-bitrate    (4K 160M / 1080p SF 100M / F 60M H.264 video bitrate)
and injects the minimal generic SD Card Plugin Loader + CoreAPI + 2 register-safe trampolines.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))

import modcore  # noqa: E402
import olyfw  # noqa: E402
import clean_loader  # noqa: E402
import fw_safety_gate  # noqa: E402
from build_custom_e139 import (  # noqa: E402
    MODS_JSON,
    PROFILE_JSON,
    CaveAllocator,
    apply_video_bitrate_mod,
    load_source_a_edits,
    write_om_emu_patch_json,
)

BASE = modcore.BASE  # 0x60021020
STOCK_DEFAULT = ROOT / "stock" / "OLY_E_139_1600_0000_0000.BIN"


def _apply_non_lut_source_b(img: bytearray, plains: list[bytearray], owner: dict, log=print):
    """Apply ONLY non-LUT Source B features (ring-native, wifi-5ghz) from em1iii_profile.json."""
    prof = json.loads(PROFILE_JSON.read_text(encoding="utf-8"))
    loader_bank1_off = 0x60046584 - BASE
    counts = {}
    for feat in prof["features"]:
        fid = feat["id"]
        if fid not in ("ring-native", "wifi-5ghz"):
            continue
        for p in feat["patches"]:
            blk = p.get("block", 0)
            off = p["offset"]
            old = base64.b64decode(p["old"])
            new = base64.b64decode(p["new"])
            # Let clean_loader extend loader_bank1 (0x60046584) directly to 0x6024A000 (>= 0x60240000)
            if blk == 0 and off == loader_bank1_off:
                assert bytes(img[off:off + len(old)]) == old, "loader_bank1 stock mismatch"
                continue
            buf = img if blk == 0 else plains[blk]
            assert bytes(buf[off:off + len(old)]) == old, f"Stock mismatch in {fid} @ blk={blk} off=0x{off:x}"
            for pos in range(off, off + len(new)):
                prev = owner.get((blk, pos))
                assert prev is None or prev == fid, f"Overlap at blk={blk} off=0x{pos:x}: {prev} vs {fid}"
                owner[(blk, pos)] = fid
            buf[off:off + len(new)] = new
            counts[fid] = counts.get(fid, 0) + 1
    for fid, cnt in counts.items():
        log(f"  + {fid}: {cnt} patches applied (all before-bytes verified)")


def build_clean_base(
    stock_path: Path,
    output_path: Path,
    version: int = 0x1602,
    include_non_lut_mods: bool = False,
    high_bitrate: bool = False,
    xpan: bool = False,
    run_emu_gate: bool = False,
    allow_multi_block: bool = False,
    log=print,
) -> Path:
    stock_path = Path(stock_path).resolve()
    output_path = Path(output_path).resolve()
    assert stock_path != output_path, "Refusing to overwrite stock firmware!"

    log(f"1. Reading & verifying pure stock firmware: {stock_path}")
    stock_bytes = olyfw.read(str(stock_path))
    modcore.verify_stock(stock_bytes)
    blocks = olyfw.unpack_blocks(stock_bytes)
    assert all(b["stored"] == b["calc"] for b in blocks), "Bad stock block checksum"

    main_raw = blocks[0]["plain"]
    stock_img = modcore.runtime_image(main_raw)
    img = bytearray(stock_img)
    plains = [bytearray(b["plain"]) for b in blocks]
    owner: dict[tuple[int, int], str] = {}

    if include_non_lut_mods:
        src_a_ids = ["iso_auto_low", "stack_any_lens"]
        if xpan:
            src_a_ids.append("panorama")
        log(f"2a. Applying Non-LUT Source A patches ({', '.join(src_a_ids)})...")
        src_a = load_source_a_edits(MODS_JSON, ids=tuple(src_a_ids))
        for mid, stock_sha, edits in src_a:
            assert modcore.stock_digest(img, edits, plains) == stock_sha, f"Source A digest mismatch: {mid}"
            for blk, addr, new in edits:
                off = addr - BASE if blk == 0 else addr
                buf = img if blk == 0 else plains[blk]
                for pos in range(off, off + len(new)):
                    prev = owner.get((blk, pos))
                    assert prev is None or prev == mid, f"Overlap at blk={blk} off=0x{pos:x}: {prev} vs {mid}"
                    owner[(blk, pos)] = mid
                buf[off:off + len(new)] = new
            log(f"  + {mid}: {len(edits)} edits applied")

        log("2b. Applying Non-LUT Source B patches (ring-native, wifi-5ghz; ZERO LUT)...")
        _apply_non_lut_source_b(img, plains, owner, log=log)

        if high_bitrate:
            log("2c. Applying H.264 high-bitrate video mod (4K 160M / 1080p SF 100M / F 60M)...")
            apply_video_bitrate_mod(img, plains, log=log)

    log("3. Installing Zero-LUT Clean SD Plugin Loader + CoreAPI (ONLY 3 loader patch sites)...")
    alloc_s1 = CaveAllocator(img, "bank1.uiin", 0x60247380, 0x60247500)
    alloc_b1 = CaveAllocator(img, "bank1.core", 0x60247500, 0x60249C00)
    symbols = clean_loader.install_clean_plugin_loader(img, BASE, alloc_s1, alloc_b1, log=log)
    symbols["base"] = BASE
    symbols["version"] = version
    symbols["zero_lut_base"] = True
    symbols["non_lut_mods"] = (
        ["wifi-5ghz", "iso_auto_low", "stack_any_lens", "ring-native"]
        + (["xpan"] if xpan else [])
        + (["high-bitrate"] if high_bitrate else [])
    ) if include_non_lut_mods else []

    n_br = alloc_s1.verify() + alloc_b1.verify()
    log(f"4. Cave audit OK: {n_br} CALL/JMP targets verified; "
        f"bank1.uiin {alloc_s1.remaining()}B / bank1.core {alloc_b1.remaining()}B free")

    log("5. Recompressing Block 0 & exporting om-emu patch + symbols...")
    out_main = modcore.rebuild_main(main_raw, img)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    write_om_emu_patch_json(stock_bytes, stock_img, img, output_path.with_suffix(".om_emu_patch.json"), log=log)

    sym_path = output_path.with_suffix(".symbols.json")
    sym_path.write_text(json.dumps(symbols, indent=2, sort_keys=True), encoding="utf-8")

    log(f"6. Repacking 6 firmware blocks (version=0x{version:04x})...")
    out = bytearray()
    for i, b in enumerate(blocks):
        head, tail = bytearray(b["head"]), bytearray(b["tail"])
        plain = out_main if i == 0 else bytes(plains[i])
        if i == 0:
            struct.pack_into("<H", head, 16, version)
            struct.pack_into("<H", tail, 16, version)
        out += olyfw.build_block(bytes(head), plain, bytes(tail))

    assert len(out) == len(stock_bytes), "Output firmware size mismatch!"
    output_path.write_bytes(out)
    again = olyfw.unpack_blocks(output_path.read_bytes())
    assert all(b["stored"] == b["calc"] for b in again), "Output checksum verification FAILED!"

    sha = hashlib.sha256(out).hexdigest()
    log(f"7. Running mandatory Anti-Brick Safety Gate on {output_path.name}...")
    rep = fw_safety_gate.run_safety_gate(
        output_path,
        stock_path=stock_path,
        allow_multi_block=allow_multi_block,
        allow_extra_hooks=include_non_lut_mods,
        run_emu=run_emu_gate,
    )
    log(rep.render())
    if not rep.ok:
        output_path.unlink(missing_ok=True)
        raise RuntimeError("ANTI-BRICK SAFETY GATE FAILED — unsafe .BIN deleted and blocked!")

    log(f"SUCCESS: wrote {output_path} ({len(out)} B, SHA-256={sha})")
    return output_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Build Zero-LUT Clean Base Firmware (Safe Single-Block Default)")
    ap.add_argument("--stock", default=str(STOCK_DEFAULT))
    ap.add_argument("--output", default=str(ROOT / "build" / "E1399999_CLEAN_BASE.BIN"))
    ap.add_argument("--version", default="0x1602")
    ap.add_argument("--with-mods", action="store_true", help="Include non-LUT mods (requires explicit opt-in)")
    ap.add_argument("--with-high-bitrate", action="store_true", help="Include Block 1 H.264 bitrate mod")
    ap.add_argument("--with-xpan", action="store_true", help="Include Block 1/2 XPAN panorama mod")
    ap.add_argument("--allow-multi-block", action="store_true", help="Allow Blocks 1..5 modifications in safety gate")
    ap.add_argument("--run-emu-gate", action="store_true", help="Also run dynamic om-emu Zero-Boot-Intrusion gate")
    args = ap.parse_args()
    build_clean_base(
        Path(args.stock),
        Path(args.output),
        version=int(args.version, 0),
        include_non_lut_mods=args.with_mods,
        high_bitrate=args.with_high_bitrate,
        xpan=args.with_xpan,
        run_emu_gate=args.run_emu_gate,
        allow_multi_block=args.allow_multi_block,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

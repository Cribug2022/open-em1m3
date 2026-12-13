#!/usr/bin/env python3
"""PC-side Color Pipeline & LUT Pack Generator (`build_lut_pack.py`) for E-M1 Mark III.

Generates:
  - `SD:/LUT/lut_profiles.bin` (+ FAT32 8.3 alias `LUTPROF.BIN`):
      * Magic `"EM13LUTP"` + slot_count + IEEE CRC32
      * Slot 00: `Identity Test` (exact unit 3x3 CCM [1024,0,0; 0,1024,0; 0,0,1024],
        pure linear 1D RGB & Master curves, zero 2D Hue/Sat/WB offsets)
      * Slots 01..08: 8 curated film presets (or user-supplied `.cube` files) converted via
        sRGB/Rec.709 EOTF -> Linear RGB -> row-sum=1024 constrained 3x3 CCM (0 LSB error!)
  - `SD:/LUT/config.ini` (+ FAT32 8.3 alias `CONFIG.INI`):
      * Default `debug_stage=1` (safe 4-stage hardware bring-up switch)

Usage:
    python build_lut_pack.py --out-dir build/sd_clean
    python build_lut_pack.py --out-dir build/sd_clean --stage 4 --cubes film1.cube ...
"""
from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_profiles  # noqa: E402


DEFAULT_CONFIG_TEMPLATE = """# E-M1 Mark III External LUT Plugin Configuration
# debug_stage (1..4):
#   1 = Loader alive test (ONLY draws 12x12 warm amber square at top-left; no keys, no LUT, no ISP)
#   2 = Pure Carousel HUD + keys test (3 built-in dummy names + 2px countdown bar; ISP disabled)
#   3 = Data parser test (preloads lut_profiles.bin + CRC32, shows real 9 LUT names; ISP disabled)
#   4 = Full operation (real 9 LUTs + VSYNC ISP mode commit)
debug_stage={stage}
"""


def write_config_ini(out_dir: Path, stage: int = 1) -> Path:
    lut_dir = Path(out_dir) / "LUT"
    lut_dir.mkdir(parents=True, exist_ok=True)
    text = DEFAULT_CONFIG_TEMPLATE.format(stage=stage)
    p = lut_dir / "config.ini"
    p.write_text(text, encoding="ascii")
    (lut_dir / "CONFIG.INI").write_text(text, encoding="ascii")
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build SD:/LUT/lut_profiles.bin & config.ini")
    ap.add_argument("--out-dir", default=str(ROOT / "build" / "sd_clean"))
    ap.add_argument("--stage", type=int, choices=(1, 2, 3, 4), default=1, help="Initial debug_stage in config.ini")
    ap.add_argument("--cubes", nargs="*", default=[], help="Optional up to 8 .cube files")
    args = ap.parse_args(argv)

    out_dir = Path(args.out_dir)
    cubes = [Path(c) for c in args.cubes] if args.cubes else None
    build_profiles.build_all_profiles(out_dir, cubes)
    cfg_p = write_config_ini(out_dir, stage=args.stage)
    print(f"Wrote {cfg_p} (debug_stage={args.stage})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

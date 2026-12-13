#!/usr/bin/env python3
"""Standalone SD Card Color Profile Builder (`build_profiles.py`) for E-M1 Mark III.

Generates `SD:/LUT/lut_profiles.bin` ("EM13LUTP" + IEEE CRC32) containing:
  - Slot 0: `Identity Test` (exact unit 3x3 CCM [1024,0,0; 0,1024,0; 0,0,1024], pure linear
            1D R/G/B/Master curves, zero 2D Hue/Sat/WB offsets) for instant zero-tint verification.
  - Slots 1..8: 8 curated film presets (or user-supplied `.cube` files) converted via the
            Linear-RGB Neutral-Constrained CCM + 1D Tone Curve pipeline:
              1. Classic Chrome
              2. Classic Neg
              3. Ricoh Neg
              4. Ricoh Pos
              5. Portra 400
              6. Gold 200
              7. Kodachrome 64
              8. CineStill 800T

Also exports compatible `QLU40.BIN` / `QLU41.BIN` (QSB4) with exact Q2.10 row-sum=1024 CCMs.

Usage:
    python build_profiles.py --out-dir build/sd_lut
    python build_profiles.py --out-dir build/sd_lut --cubes film1.cube film2.cube ...
"""
from __future__ import annotations

import argparse
import copy
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
for _p in (ROOT / "tools", ROOT / "scratch" / "om_c_extract", ROOT / "E-M1-Miii" / "tools"):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import color_pipeline as cp  # noqa: E402
import quasi_lut  # noqa: E402
import quasi_bank_v4  # noqa: E402
import quasi_camera  # noqa: E402
import e139_lut_tool  # noqa: E402


# Curated 8-film linear-light chromatic character matrices (pre-constrained; exact row-sum=1024
# is enforced by `fit_ccm_linear_constrained` after rendering the full film recipe in linear RGB).
FILM_LINEAR_ACCENTS = {
    "Classic Chrome": np.array([
        [ 0.96,  0.04,  0.00],
        [ 0.02,  0.96,  0.02],
        [ 0.01,  0.05,  0.94],
    ], dtype=np.float64),
    "Classic Neg": np.array([
        [ 1.04, -0.02, -0.02],
        [-0.03,  0.99,  0.04],
        [ 0.02,  0.03,  0.95],
    ], dtype=np.float64),
    "Ricoh Neg": np.array([
        [ 0.97,  0.03,  0.00],
        [ 0.01,  0.97,  0.02],
        [ 0.00,  0.04,  0.96],
    ], dtype=np.float64),
    "Ricoh Pos": np.array([
        [ 1.06, -0.04, -0.02],
        [-0.02,  1.04, -0.02],
        [-0.02, -0.03,  1.05],
    ], dtype=np.float64),
    "Portra 400": np.array([
        [ 1.02,  0.01, -0.03],
        [ 0.01,  0.99,  0.00],
        [ 0.02,  0.02,  0.96],
    ], dtype=np.float64),
    "Gold 200": np.array([
        [ 1.05,  0.01, -0.06],
        [ 0.02,  0.99, -0.01],
        [ 0.00,  0.04,  0.96],
    ], dtype=np.float64),
    "Kodachrome 64": np.array([
        [ 1.07, -0.05, -0.02],
        [-0.02,  1.01,  0.01],
        [-0.01,  0.03,  0.98],
    ], dtype=np.float64),
    "CineStill 800T": np.array([
        [ 1.03, -0.01, -0.02],
        [-0.01,  0.98,  0.03],
        [-0.04,  0.02,  1.02],
    ], dtype=np.float64),
}


# Short 5-char non-colliding HUD badge labels for E1399999_EXP_FASTNAME.BIN
SHORT_HUD_NAMES = {
    "Classic Chrome": "1:CC",
    "Classic Neg": "2:CN",
    "Ricoh Neg": "3:RGN",
    "Ricoh Pos": "4:RGP",
    "Portra 400": "5:P40",
    "Gold 200": "6:GLD",
    "Kodachrome 64": "7:K64",
    "CineStill 800T": "8:800",
}


def _accent_to_q10(accent: np.ndarray) -> list[int]:
    """Convert a 3x3 linear accent matrix to exact Q2.10 with row-sum == 1024."""
    q = []
    for r in range(3):
        row = np.round(accent[r] * 1024.0).astype(int)
        row[r] += 1024 - int(row.sum())
        q.extend(int(v) for v in row)
    return q
def _recipe_to_slot(title: str, rec: dict) -> tuple[dict, dict]:
    """Convert a film recipe through Linear-RGB neutral-constrained CCM + 1D curves.

    Returns (em13lutp_slot, qsb4_recipe).
    IMPORTANT: For QSB4 (`QLU40.BIN`), NEVER stack fitted `curves` + double-fitted `ccm_q10`
    on top of `rec`'s own `k` (split-tone) + `hue/sat_native/light` — that double-applies
    split-tone & saturation on TruePic IX hardware! Instead, QSB4 uses the clean single-pass
    recipe + subtle neutral-locked linear accent matrix (`row-sum == 1024`) only.
    """
    eff = quasi_lut.effective_recipe(rec)
    # Build a synthetic 3D color transform combining the recipe's look + linear accent
    accent = FILM_LINEAR_ACCENTS.get(title, np.eye(3, dtype=np.float64))

    def _film_transform(rgb_srgb: np.ndarray) -> np.ndarray:
        lin = cp.srgb_to_linear(rgb_srgb)
        lin_m = np.clip(lin @ accent.T, 0.0, 1.0)
        srgb_m = cp.linear_to_srgb(lin_m)
        # Apply quasi_camera's tone/HSL simulation cleanly
        try:
            rendered = quasi_camera.render(srgb_m, eff, validate=False)
            return np.clip(rendered, 0.0, 1.0)
        except Exception:
            return srgb_m

    # Sample 11x11x11 3D lattice in sRGB, fit 1D curves + Linear-RGB constrained 3x3 CCM
    g = np.linspace(0.0, 1.0, 11, dtype=np.float64)
    rr, gg, bb = np.meshgrid(g, g, g, indexing="ij")
    pts = np.stack([rr.ravel(), gg.ravel(), bb.ravel()], axis=1)
    out = _film_transform(pts)

    cr, cg, cb, cm = cp.fit_1d_curves_from_transform(_film_transform, neutral_lock=True)
    t257 = np.linspace(0.0, 1.0, 257, dtype=np.float64)
    avg_curve = np.maximum.accumulate((np.array(cr) + np.array(cg) + np.array(cb)) / (3.0 * 4095.0))
    out_decurved = np.column_stack([np.interp(out[:, c], avg_curve, t257) for c in range(3)])
    _, ccm_q10 = cp.fit_ccm_linear_constrained(pts, out_decurved)

    # Extract 12-sector HSL (already in QSB4 order)
    hue = eff.get("hue", [0] * 12)
    light = eff.get("light", [0] * 12)
    sat = eff.get("sat_native", [0] * 12)
    hsl_q = []
    for r in range(12):
        s = quasi_lut.PERM[r]
        hsl_q.extend([-1000 * int(hue[s]), int(sat[s]), int(quasi_lut.LIGHT_RAW[int(light[s]) + 7])])

    half = quasi_lut._uses_half_split(eff)
    if "k" in eff:
        tone_k = tuple(int(x) for x in eff["k"])
    else:
        tone_k = tuple(
            list(quasi_lut._tone_k(eff.get("shadows"), half=half))
            + list(quasi_lut._tone_k(eff.get("highlights"), half=half))
        )
    tone_bw = (
        int(eff.get("blacks", 0)),
        int(eff.get("whites", 0)),
        int(eff.get("tone_balance", 0)),
        1 if half else 0,
    )

    slot = {
        "name": title[:23],
        "ccm_q10": ccm_q10,
        "flags": 0x07,  # has_ccm | has_curves | has_hsl
        "hsl_q": tuple(hsl_q),
        "tone_k": tone_k,
        "tone_bw": tone_bw,
        "curve_r": cr,
        "curve_g": cg,
        "curve_b": cb,
        "curve_m": cm,
    }

    qsb_rec = copy.deepcopy(rec)
    qsb_rec["name"] = SHORT_HUD_NAMES.get(title, title[:18])
    qsb_rec["modes"] = list(quasi_lut.DEFAULT_MODES)  # includes 0 (i-Enhance)!
    qsb_rec["matrix_q10"] = _accent_to_q10(accent)
    # TruePic IX 12-sector HSL safety: large positive sat_native (>+60) amplifies tiny 1-2%
    # reflections on white/neutral highlights into neon-yellow/purple halos! Keep negative
    # selective desaturation intact, cap positive sat_native <= +50, and let the neutral-locked
    # 3x3 Linear CCM handle clean multiplicative vibrancy with ZERO white-highlight fringes.
    if "sat_native" in qsb_rec:
        qsb_rec["sat_native"] = [min(int(v), 50) for v in qsb_rec["sat_native"]]
    # Remove any redundant per-channel curves so TruePic IX doesn't double-apply split-tone on top of `k`!
    qsb_rec.pop("curves", None)
    return slot, qsb_rec


def build_all_profiles(out_dir: Path, cube_paths: list[Path] | None = None, log=print) -> dict:
    """Build `LUT/lut_profiles.bin` (9 slots incl. Slot 0 Identity Test) + `QLU40.BIN`/`QLU41.BIN`."""
    out_dir = Path(out_dir)
    lut_dir = out_dir / "LUT"
    lut_dir.mkdir(parents=True, exist_ok=True)

    slots = [cp.make_identity_slot()]
    qsb_profiles = []

    if cube_paths:
        for idx, cp_path in enumerate(cube_paths[:8], 1):
            cube = cp.CubeLUT.load(cp_path)
            title = cube.title[:23] or cp_path.stem[:23]
            slot = cp.fit_cube_to_slot(cube, title)
            slots.append(slot)
            qsb_profiles.append({
                "name": title[:18],
                "modes": list(quasi_lut.DEFAULT_MODES),
                "art": True,
                "hue": [0] * 12,
                "light": [0] * 12,
                "sat_native": [0] * 12,
                "matrix_q10": list(slot["ccm_q10"]),
                "curves": {
                    "r": list(slot["curve_r"]),
                    "g": list(slot["curve_g"]),
                    "b": list(slot["curve_b"]),
                    "master": list(cp.IDENTITY_CURVE_10),
                },
            })
            log(f"  [Slot {idx}] .cube -> {title}: CCM={slot['ccm_q10']}")
    else:
        presets = e139_lut_tool.build_default_presets()
        for idx, item in enumerate(presets, 1):
            title = item["name"]
            slot, qsb_rec = _recipe_to_slot(title, item["recipe"])
            slots.append(slot)
            qsb_profiles.append(qsb_rec)
            r0 = sum(slot["ccm_q10"][0:3])
            r1 = sum(slot["ccm_q10"][3:6])
            r2 = sum(slot["ccm_q10"][6:9])
            log(f"  [Slot {idx}] {title:<15s} CCM_rows=({r0},{r1},{r2}) diag=({slot['ccm_q10'][0]},{slot['ccm_q10'][4]},{slot['ccm_q10'][8]})")

    profiles_bytes = cp.pack_profiles_bin(slots, clear_native_hsl=True)
    decoded = cp.unpack_profiles_bin(profiles_bytes)

    prof_path = lut_dir / "lut_profiles.bin"
    prof_path.write_bytes(profiles_bytes)
    # Also write 8.3 alias for FAT32 cards
    (lut_dir / "LUTPROF.BIN").write_bytes(profiles_bytes)

    # Export QSB4 bank (QLU40.BIN / QLU41.BIN) with the 8 film presets (exact row-sum=1024 CCMs)
    cfg = quasi_lut.normalise({"profiles": qsb_profiles, "default": {"on": False, "profile": 1}}, allow_empty=True)
    bank_bytes = quasi_bank_v4.encode(cfg, 1)
    (out_dir / "QLU40.BIN").write_bytes(bank_bytes)
    (out_dir / "QLU41.BIN").write_bytes(bank_bytes)

    log(f"Wrote {prof_path} ({len(profiles_bytes)} B, {decoded['slot_count']} slots, CRC32=0x{decoded['crc32']})")
    log(f"Wrote {out_dir / 'QLU40.BIN'} & QLU41.BIN ({len(bank_bytes)} B)")
    return decoded


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build SD:/LUT/lut_profiles.bin for E-M1 Mark III")
    ap.add_argument("--out-dir", default=str(ROOT / "build" / "sd_lut"), help="SD card output root directory")
    ap.add_argument("--cubes", nargs="*", default=[], help="Optional up to 8 .cube files (replaces default 8 films)")
    args = ap.parse_args(argv)
    cubes = [Path(p) for p in args.cubes] if args.cubes else None
    build_all_profiles(Path(args.out_dir), cubes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Stress-test arbitrary .cube (3D, 1D+3D) and Lightroom .xmp -> QLU40.BIN color accuracy."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "scratch" / "om_c_extract"))

import color_pipeline as cp
import quasi_camera as qc
import quasi_lut as ql
import quasi_fit
import e139_lut_tool


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="e139_cube_xmp_"))

    # 1. Realistic film 3D .cube (S-curve + teal shadows + warm highlights + 3x3 matrix)
    size = 17
    g = np.linspace(0.0, 1.0, size)
    M_true = np.array([[1.08, -0.04, -0.04], [-0.02, 1.02, 0.00], [-0.03, 0.05, 0.98]])

    def apply_true_cube(rgb):
        lin = cp.srgb_to_linear(rgb)
        lin_m = np.clip(lin @ M_true.T, 0.0, 1.0)
        s = cp.linear_to_srgb(lin_m)
        s = np.clip(s - 0.08 * np.sin(2.0 * np.pi * s), 0.0, 1.0)
        sh = (1.0 - s) ** 2
        hi = s ** 2
        s[:, 0] = np.clip(s[:, 0] - 0.03 * sh[:, 0] + 0.03 * hi[:, 0], 0, 1)
        s[:, 2] = np.clip(s[:, 2] + 0.03 * sh[:, 2] - 0.03 * hi[:, 2], 0, 1)
        return s

    cube_p = tmp / "test_film.cube"
    lines = ['TITLE "Test Film"', f"LUT_3D_SIZE {size}"]
    for b in g:
        for gr in g:
            for r in g:
                o = apply_true_cube(np.array([[r, gr, b]]))[0]
                lines.append(f"{o[0]:.6f} {o[1]:.6f} {o[2]:.6f}")
    cube_p.write_text("\n".join(lines), encoding="utf-8")

    cube = cp.CubeLUT.load(cube_p)
    slot = cp.fit_cube_to_slot(cube, "Test Film")
    rec_cur = {
        "name": "Test Film", "modes": list(ql.DEFAULT_MODES), "art": True,
        "hue": [0] * 12, "light": [0] * 12, "sat_native": [0] * 12,
        "matrix_q10": list(slot["ccm_q10"]),
        "curves": {
            "r": list(slot["curve_r"]), "g": list(slot["curve_g"]),
            "b": list(slot["curve_b"]), "master": list(slot["curve_m"]),
        },
    }
    rec_fix = dict(
        rec_cur,
        curves={
            "r": list(slot["curve_r"]), "g": list(slot["curve_g"]),
            "b": list(slot["curve_b"]), "master": list(cp.IDENTITY_CURVE_10),
        },
    )

    gt = np.linspace(0.05, 0.95, 9)
    rr, gg, bb = np.meshgrid(gt, gt, gt, indexing="ij")
    pts = np.stack([rr.ravel(), gg.ravel(), bb.ravel()], axis=1)
    target = cube.sample(pts) * 255.0

    out_cur = np.clip(qc.render(pts, ql.effective_recipe(rec_cur), validate=False), 0, 1) * 255.0
    out_fix = np.clip(qc.render(pts, ql.effective_recipe(rec_fix), validate=False), 0, 1) * 255.0
    print(f"[.cube TEST] CURRENT (duplicate master S-curve): mean_err={np.abs(out_cur - target).mean():.2f}/255, max_err={np.abs(out_cur - target).max():.1f}/255")
    print(f"[.cube TEST] FIXED   (master=identity):          mean_err={np.abs(out_fix - target).mean():.2f}/255, max_err={np.abs(out_fix - target).max():.1f}/255")

    # 2. Test green-tinted cinematic .cube (e.g. Fuji Classic Neg / Matrix style) with neutral_lock=True vs False
    def apply_teal_green_cube(rgb):
        s = np.clip(rgb.copy(), 0, 1)
        sh = (1.0 - s) ** 2
        s[:, 1] = np.clip(s[:, 1] + 0.04 * sh[:, 1], 0, 1)  # intentional gentle green shadows
        return s

    cr_t, cg_t, cb_t, _ = cp.fit_1d_curves_from_transform(apply_teal_green_cube, neutral_lock=True)
    cr_f, cg_f, cb_f, _ = cp.fit_1d_curves_from_transform(apply_teal_green_cube, neutral_lock=False)
    # At 25% gray (index 64): true G-R is +0.04 * 0.5625 * 4095 = +92
    print(f"[.cube GREEN SHADOW] neutral_lock=True  G-R@25% = {cg_t[64] - cr_t[64]:+d} (stripped 85% of intentional look!)")
    print(f"[.cube GREEN SHADOW] neutral_lock=False G-R@25% = {cg_f[64] - cr_f[64]:+d} (preserves intentional look!)")

    # 3. Test realistic Lightroom .xmp preset
    xmp_p = tmp / "test_lr.xmp"
    xmp_p.write_text(
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"\n'
        '   crs:Contrast2012="+25" crs:Highlights2012="-30" crs:Shadows2012="+20"\n'
        '   crs:Saturation="+15" crs:HueAdjustmentBlue="-25" crs:SaturationAdjustmentOrange="-15"\n'
        '   crs:SplitToningShadowHue="205" crs:SplitToningShadowSaturation="25"\n'
        '   crs:SplitToningHighlightHue="40" crs:SplitToningHighlightSaturation="20"/>\n'
        ' </rdf:RDF>\n'
        '</x:xmpmeta>\n',
        encoding="utf-8",
    )
    grade = quasi_fit.load_grade(str(xmp_p))
    res = quasi_fit.fit(grade, level="full", quality="fast")
    rec_xmp_orig = dict(res["recipe"])
    rec_xmp_bug = dict(rec_xmp_orig)
    em_s = e139_lut_tool._recipe_to_em13_slot("test_lr", rec_xmp_bug)
    rec_xmp_bug["matrix_q10"] = list(em_s["ccm_q10"])

    xmp_tgt = np.clip(grade(pts), 0, 1) * 255.0 if callable(grade) else None
    print("[.xmp TEST] quasi_fit matrix_q10:    ", rec_xmp_orig.get("matrix_q10"))
    print("[.xmp TEST] overwritten bug matrix:  ", rec_xmp_bug.get("matrix_q10"))
    print("[.xmp TEST] quasi_fit sat_native:    ", rec_xmp_orig.get("sat_native"))
    print("[.xmp TEST] quasi_fit k:", rec_xmp_orig.get("k"), "has_curves:", "curves" in rec_xmp_orig)
    if xmp_tgt is not None:
        xo = np.clip(qc.render(pts, ql.effective_recipe(rec_xmp_orig), validate=False), 0, 1) * 255.0
        xb = np.clip(qc.render(pts, ql.effective_recipe(rec_xmp_bug), validate=False), 0, 1) * 255.0
        print(f"[.xmp TEST] quasi_fit direct mean_err={np.abs(xo - xmp_tgt).mean():.2f}/255 vs overwritten-matrix bug mean_err={np.abs(xb - xmp_tgt).mean():.2f}/255")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

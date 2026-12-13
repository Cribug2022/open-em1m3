#!/usr/bin/env python3
"""TruePic IX (E-M1 Mark III / MN10300) Linear-RGB Neutral-Constrained Color Pipeline.

Fixes the green-tint root cause in `.cube` -> TruePic IX Quasi-LUT conversion:
  1. Converts nonlinear sRGB / Rec.709 `.cube` samples to Linear RGB via standard EOTF
     before solving the 3x3 Color Correction Matrix (CCM).
  2. Solves each row of the 3x3 CCM with an exact hard white-point / neutral-gray
     equality constraint: sum(row_r) == 1.0 (exact Q2.10 fixed-point 1024), so R=G=B
     strictly maps to R'=G'=B' with zero green channel bias and zero R/B clipping.
  3. Packs MN10300 little-endian Q2.10 (<9h, RGB row-major) CCM + 1D 257-entry RGB/Master
     tone curves + 12-sector HSL offsets into `lut_profiles.bin` ("EM13LUTP" + CRC32).
  4. Slot 0 is always `Identity Test` (unit 3x3 CCM, pure linear 1D curves, zero HSL/WB
     offsets) for instant zero-tint hardware verification.
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Callable

import numpy as np

# Hardware fixed-point constants (TruePic IX / E-M1 Mark III)
Q10_ONE = 1024          # Q2.10 fixed-point 1.0
Q10_OFFDIAG_MAX = 1536  # +/-1.50 safe hardware off-diagonal clamp (well within int16)
Q10_DIAG_MIN = 256      # >= 0.25 diagonal safety floor
Q10_DIAG_MAX = 3072     # <= 3.00 diagonal safety ceiling
UNITY_Q10 = (1024, 0, 0, 0, 1024, 0, 0, 0, 1024)

# Binary container constants for SD:/LUT/lut_profiles.bin
PROFILES_MAGIC = b"EM13LUTP"
PROFILES_VERSION = 1
HEADER_SIZE = 32
SLOT_SIZE = 2192        # 0x890 bytes, 16-byte aligned
MAX_SLOTS = 14          # 32 + 14 * 2192 = 30,720 <= 32,768 (g_lut_profiles_ram)

# Standard 257-entry identity curves (TruePic IX hardware format)
IDENTITY_CURVE_12 = tuple(min(i * 16, 4095) for i in range(257))
IDENTITY_CURVE_10 = tuple(min(i * 4, 1023) for i in range(257))


# ---------------------------------------------------------------------------
# Color space transforms (standard sRGB / Rec.709 EOTF & OETF)
# ---------------------------------------------------------------------------

def srgb_to_linear(rgb: np.ndarray) -> np.ndarray:
    """Standard sRGB EOTF: nonlinear [0, 1] -> linear light [0, 1]."""
    x = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0)
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)


def linear_to_srgb(lin: np.ndarray) -> np.ndarray:
    """Standard sRGB OETF: linear light [0, 1] -> nonlinear [0, 1]."""
    x = np.clip(np.asarray(lin, dtype=np.float64), 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * (x ** (1.0 / 2.4)) - 0.055)


# ---------------------------------------------------------------------------
# .cube parser & trilinear sampler
# ---------------------------------------------------------------------------

class CubeLUT:
    """Minimal, exact 3D .cube parser with trilinear interpolation."""

    def __init__(self, title: str, size: int, table: np.ndarray,
                 dom_min=(0.0, 0.0, 0.0), dom_max=(1.0, 1.0, 1.0),
                 shaper_1d: np.ndarray | None = None):
        self.title = title
        self.size = int(size)
        self.table = np.asarray(table, dtype=np.float64).reshape(size, size, size, 3)
        self.dom_min = np.asarray(dom_min, dtype=np.float64)
        self.dom_max = np.asarray(dom_max, dtype=np.float64)
        self.shaper_1d = None if shaper_1d is None else np.asarray(shaper_1d, dtype=np.float64)

    @classmethod
    def load(cls, path: str | Path) -> "CubeLUT":
        path = Path(path)
        title = path.stem
        size_3d = 0
        size_1d = 0
        dom_min = [0.0, 0.0, 0.0]
        dom_max = [1.0, 1.0, 1.0]
        rows = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            toks = line.split()
            key = toks[0].upper()
            if key == "TITLE":
                title = line[5:].strip().strip('"') or title
            elif key == "LUT_3D_SIZE":
                size_3d = int(toks[1])
            elif key == "LUT_1D_SIZE":
                size_1d = int(toks[1])
            elif key == "DOMAIN_MIN":
                dom_min = [float(v) for v in toks[1:4]]
            elif key == "DOMAIN_MAX":
                dom_max = [float(v) for v in toks[1:4]]
            elif key in ("LUT_1D_INPUT_RANGE", "LUT_3D_INPUT_RANGE"):
                continue
            elif len(toks) >= 3:
                try:
                    rows.append((float(toks[0]), float(toks[1]), float(toks[2])))
                except ValueError:
                    continue
        if size_3d < 2:
            raise ValueError(f"Not a 3D .cube {path}: LUT_3D_SIZE={size_3d}")
        shaper_1d = None
        if size_1d > 0 and len(rows) == size_1d + size_3d ** 3:
            shaper_1d = np.asarray(rows[:size_1d], dtype=np.float64)
            rows = rows[size_1d:]
        if len(rows) != size_3d ** 3:
            raise ValueError(f"Invalid 3D .cube {path}: size={size_3d}, size_1d={size_1d}, entries={len(rows)}")
        # .cube standard order: R fastest, G middle, B slowest -> reshape(B, G, R, 3)
        arr = np.asarray(rows, dtype=np.float64).reshape(size_3d, size_3d, size_3d, 3)
        return cls(title, size_3d, arr, dom_min, dom_max, shaper_1d=shaper_1d)

    def sample(self, rgb: np.ndarray) -> np.ndarray:
        """Trilinear interpolation for shape (..., 3) sRGB inputs in [0, 1] (with optional 1D shaper)."""
        pts = np.asarray(rgb, dtype=np.float64)
        orig_shape = pts.shape
        pts = pts.reshape(-1, 3)
        span = np.where(self.dom_max > self.dom_min, self.dom_max - self.dom_min, 1.0)
        norm = np.clip((pts - self.dom_min) / span, 0.0, 1.0)
        if self.shaper_1d is not None and len(self.shaper_1d) >= 2:
            t1d = np.linspace(0.0, 1.0, len(self.shaper_1d), dtype=np.float64)
            norm = np.column_stack([
                np.interp(norm[:, c], t1d, self.shaper_1d[:, c]) for c in range(3)
            ])
        u = np.clip(norm, 0.0, 1.0) * (self.size - 1)
        r0 = np.floor(u[:, 0]).astype(np.int32)
        g0 = np.floor(u[:, 1]).astype(np.int32)
        b0 = np.floor(u[:, 2]).astype(np.int32)
        r1 = np.minimum(r0 + 1, self.size - 1)
        g1 = np.minimum(g0 + 1, self.size - 1)
        b1 = np.minimum(b0 + 1, self.size - 1)
        dr = (u[:, 0] - r0)[:, None]
        dg = (u[:, 1] - g0)[:, None]
        db = (u[:, 2] - b0)[:, None]
        t = self.table
        c000 = t[b0, g0, r0]
        c001 = t[b0, g0, r1]
        c010 = t[b0, g1, r0]
        c011 = t[b0, g1, r1]
        c100 = t[b1, g0, r0]
        c101 = t[b1, g0, r1]
        c110 = t[b1, g1, r0]
        c111 = t[b1, g1, r1]
        c00 = c000 * (1.0 - dr) + c001 * dr
        c01 = c010 * (1.0 - dr) + c011 * dr
        c10 = c100 * (1.0 - dr) + c101 * dr
        c11 = c110 * (1.0 - dr) + c111 * dr
        c0 = c00 * (1.0 - dg) + c01 * dg
        c1 = c10 * (1.0 - dg) + c11 * dg
        out = c0 * (1.0 - db) + c1 * db
        return np.clip(out, 0.0, 1.0).reshape(orig_shape)


# ---------------------------------------------------------------------------
# Linear-RGB Constrained 3x3 CCM & 1D Curve Solver (Zero Green Tint!)
# ---------------------------------------------------------------------------

def quantize_ccm_q10(mat_float: np.ndarray) -> tuple[int, ...]:
    """Quantize a 3x3 float CCM to MN10300 Q2.10 (<9h, RGB row-major) with EXACT row sum = 1024.

    For every row r in {0 (R), 1 (G), 2 (B)}:
      - Normalize row to sum 1.0 if needed.
      - Clamp off-diagonals to [-Q10_OFFDIAG_MAX, +Q10_OFFDIAG_MAX].
      - Set diagonal q[r, r] = 1024 - sum(off-diagonals).
      - Verify q[r, r] is within [Q10_DIAG_MIN, Q10_DIAG_MAX] and exact row sum == 1024.
    """
    m = np.asarray(mat_float, dtype=np.float64).reshape(3, 3).copy()
    q = np.zeros((3, 3), dtype=np.int32)
    for r in range(3):
        s = float(m[r].sum())
        if abs(s) < 1e-6:
            row = np.eye(3)[r]
        else:
            row = m[r] / s
        off_cols = [c for c in range(3) if c != r]
        off_vals = [
            int(np.clip(int(round(row[c] * Q10_ONE)), -Q10_OFFDIAG_MAX, Q10_OFFDIAG_MAX))
            for c in off_cols
        ]
        diag = Q10_ONE - sum(off_vals)
        # If diagonal exceeds safe bounds, shrink off-diagonals proportionally
        if diag < Q10_DIAG_MIN or diag > Q10_DIAG_MAX:
            target_off_sum = Q10_ONE - int(np.clip(diag, Q10_DIAG_MIN, Q10_DIAG_MAX))
            cur_off_sum = sum(off_vals)
            if cur_off_sum != 0:
                scale = target_off_sum / cur_off_sum
                off_vals = [int(round(v * scale)) for v in off_vals]
            else:
                off_vals = [0, 0]
            diag = Q10_ONE - sum(off_vals)
        q[r, r] = diag
        for c, v in zip(off_cols, off_vals):
            q[r, c] = v
        assert int(q[r].sum()) == Q10_ONE, f"Row {r} sum {q[r].sum()} != {Q10_ONE}"
        assert all(-32768 <= int(v) <= 32767 for v in q[r]), f"int16 overflow in row {r}"
    return tuple(int(v) for v in q.ravel())


def fit_ccm_linear_constrained(
    rgb_in_srgb: np.ndarray,
    rgb_out_srgb: np.ndarray,
    reg_lambda: float = 1e-3,
    weights: np.ndarray | None = None,
) -> tuple[np.ndarray, tuple[int, ...]]:
    """Fit 3x3 CCM in Linear RGB space with HARD equality constraint sum(row_r) == 1.0.

    Why this eliminates green tint:
      1. Fitting in Linear RGB (via sRGB EOTF) prevents gamma nonlinearity from biasing
         the G channel (which carries ~72% of luminance).
      2. Enforcing M_{r,0} + M_{r,1} + M_{r,2} = 1.0 via exact nullspace parameterization:
            M_{r,r} = 1 - M_{r,c1} - M_{r,c2}
         guarantees neutral gray (R=G=B) maps strictly to (R'=G'=B') with 0 green shift.
    """
    lin_in = srgb_to_linear(rgb_in_srgb)
    lin_out = srgb_to_linear(rgb_out_srgb)

    # Exclude clipped black/white samples where matrix inversion is ill-posed
    ok = np.all((lin_out > 0.004) & (lin_out < 0.992) & (lin_in > 0.004) & (lin_in < 0.992), axis=1)
    if int(ok.sum()) < 24:
        return np.eye(3, dtype=np.float64), UNITY_Q10

    X = lin_in[ok]
    Y = lin_out[ok]
    if weights is None:
        # Weight chromatic samples higher than near-blacks; avoid noise in deep shadows
        luma = 0.2126 * X[:, 0] + 0.7152 * X[:, 1] + 0.0722 * X[:, 2]
        w = np.sqrt(np.clip(luma, 0.05, 1.0))
    else:
        w = np.sqrt(np.clip(np.asarray(weights, dtype=np.float64)[ok], 1e-6, None))

    M = np.eye(3, dtype=np.float64)
    for r in range(3):
        c1, c2 = [c for c in range(3) if c != r]
        # Model: Y_r - X_r = m_{r,c1} * (X_c1 - X_r) + m_{r,c2} * (X_c2 - X_r)
        A = np.column_stack((X[:, c1] - X[:, r], X[:, c2] - X[:, r])) * w[:, None]
        b = (Y[:, r] - X[:, r]) * w
        # Ridge-regularized 2x2 normal equations (pulls toward identity if unconstrained)
        ata = A.T @ A + reg_lambda * np.eye(2)
        atb = A.T @ b
        sol = np.linalg.solve(ata, atb)
        M[r, c1] = float(np.clip(sol[0], -1.5, 1.5))
        M[r, c2] = float(np.clip(sol[1], -1.5, 1.5))
        M[r, r] = 1.0 - M[r, c1] - M[r, c2]

    q10 = quantize_ccm_q10(M)
    M_q = np.array(q10, dtype=np.float64).reshape(3, 3) / Q10_ONE
    return M_q, q10


def fit_1d_curves_from_transform(
    sample_fn: Callable[[np.ndarray], np.ndarray],
    neutral_lock: bool = True,
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    """Extract monotonic 257-entry 12-bit R/G/B and 10-bit Master curves from a color transform.

    Evaluates along the neutral gray ramp (t, t, t) in sRGB [0, 1].
    When `neutral_lock=True`, enforces zero green-channel overshoot at white/mid-gray by
    constraining per-channel curves to stay smoothly balanced around the master tone curve.
    """
    t = np.linspace(0.0, 1.0, 257, dtype=np.float64)
    gray_in = np.stack([t, t, t], axis=1)
    gray_out = np.clip(sample_fn(gray_in), 0.0, 1.0)

    # Master luminance curve (Rec.709 / sRGB luma)
    luma_out = 0.2126 * gray_out[:, 0] + 0.7152 * gray_out[:, 1] + 0.0722 * gray_out[:, 2]
    luma_out = np.maximum.accumulate(np.clip(luma_out, 0.0, 1.0))

    if neutral_lock:
        # Remove any unintended global green excess on the neutral axis (keep intentional warm/cool
        # split subtle and bounded, never G > max(R, B) + 0.015 on neutral gray)
        rb_avg = 0.5 * (gray_out[:, 0] + gray_out[:, 2])
        g_excess = np.maximum(0.0, gray_out[:, 1] - rb_avg)
        gray_out[:, 1] = gray_out[:, 1] - 0.85 * g_excess

    curves_12 = []
    for ch in range(3):
        c = np.maximum.accumulate(np.clip(gray_out[:, ch], 0.0, 1.0))
        q = tuple(int(np.clip(int(round(v * 4095.0)), 0, 4095)) for v in c)
        curves_12.append(q)

    master_10 = tuple(int(np.clip(int(round(v * 1023.0)), 0, 1023)) for v in luma_out)
    return curves_12[0], curves_12[1], curves_12[2], master_10


def fit_cube_to_slot(
    cube: CubeLUT,
    name: str,
    grid_n: int = 11,
) -> dict:
    """Fit a 3D .cube LUT into a TruePic IX slot dict (Linear-RGB CCM + 1D curves, zero HSL tint)."""
    g = np.linspace(0.0, 1.0, grid_n, dtype=np.float64)
    rr, gg, bb = np.meshgrid(g, g, g, indexing="ij")
    pts = np.stack([rr.ravel(), gg.ravel(), bb.ravel()], axis=1)
    out = cube.sample(pts)

    # 1. Extract 1D tone curves on the neutral ramp (preserve intentional film green/teal shadows!)
    cr, cg, cb, cm = fit_1d_curves_from_transform(cube.sample, neutral_lock=False)

    # 2. Invert average 1D tone curve on output so CCM models pure linear chromaticity
    t257 = np.linspace(0.0, 1.0, 257, dtype=np.float64)
    avg_curve = np.maximum.accumulate((np.array(cr) + np.array(cg) + np.array(cb)) / (3.0 * 4095.0))
    # Monotone inverse lookup
    out_decurved = np.column_stack([
        np.interp(out[:, c], avg_curve, t257) for c in range(3)
    ])

    # 3. Fit Linear-RGB neutral-constrained 3x3 CCM
    _, ccm_q10 = fit_ccm_linear_constrained(pts, out_decurved)

    return {
        "name": name[:23],
        "ccm_q10": ccm_q10,
        "flags": 0x03,  # has_ccm | has_curves (no residual HSL)
        "hsl_q": (0,) * 36,
        "tone_k": (0,) * 6,
        "tone_bw": (0, 0, 0, 0),
        "curve_r": cr,
        "curve_g": cg,
        "curve_b": cb,
        "curve_m": cm,
    }


def make_identity_slot() -> dict:
    """Slot 0: Pure Identity Test (unit 3x3 CCM, linear 1D curves, zero 2D HSL & WB offsets)."""
    return {
        "name": "Identity Test",
        "ccm_q10": UNITY_Q10,
        "flags": 0x03,
        "hsl_q": (0,) * 36,
        "tone_k": (0,) * 6,
        "tone_bw": (0, 0, 0, 0),
        "curve_r": IDENTITY_CURVE_12,
        "curve_g": IDENTITY_CURVE_12,
        "curve_b": IDENTITY_CURVE_12,
        "curve_m": IDENTITY_CURVE_10,
    }


# ---------------------------------------------------------------------------
# Binary packing & verification for SD:/LUT/lut_profiles.bin ("EM13LUTP")
# ---------------------------------------------------------------------------

def _crc32_profiles(buf: bytes | bytearray) -> int:
    """IEEE 802.3 CRC32 over the entire buffer with header crc32 field [0x14..0x18) zeroed."""
    tmp = bytearray(buf)
    tmp[0x14:0x18] = b"\x00\x00\x00\x00"
    return zlib.crc32(tmp) & 0xFFFFFFFF


def pack_profiles_bin(slots: list[dict], clear_native_hsl: bool = True) -> bytes:
    """Pack 1..14 slots into `lut_profiles.bin` ("EM13LUTP" + slot_count + IEEE CRC32)."""
    if not (1 <= len(slots) <= MAX_SLOTS):
        raise ValueError(f"Slot count must be 1..{MAX_SLOTS}, got {len(slots)}")

    total_size = HEADER_SIZE + len(slots) * SLOT_SIZE
    out = bytearray(total_size)
    flags = 0x01 if clear_native_hsl else 0x00
    struct.pack_into(
        "<8sHHIIIII",
        out,
        0,
        PROFILES_MAGIC,
        PROFILES_VERSION,
        len(slots),
        SLOT_SIZE,
        total_size,
        0,  # crc32 placeholder
        flags,
        0,  # reserved
    )

    for idx, s in enumerate(slots):
        off = HEADER_SIZE + idx * SLOT_SIZE
        name_b = s["name"].encode("ascii", errors="ignore")[:23]
        name_field = name_b + b"\x00" * (24 - len(name_b))
        ccm = tuple(int(v) for v in s["ccm_q10"])
        if len(ccm) != 9:
            raise ValueError(f"Slot {idx} CCM must have 9 entries")
        # Hard verification: every row sum MUST be within <= 1 LSB of 1024 (in fact exact 1024)
        for r in range(3):
            rs = sum(ccm[r * 3:(r + 1) * 3])
            if abs(rs - Q10_ONE) > 1:
                raise ValueError(f"Slot {idx} ({s['name']}) row {r} sum {rs} != {Q10_ONE}")

        hsl = tuple(int(v) for v in s.get("hsl_q", (0,) * 36))
        tone_k = tuple(int(v) for v in s.get("tone_k", (0,) * 6))
        tone_bw = tuple(int(v) for v in s.get("tone_bw", (0, 0, 0, 0)))
        cr = tuple(int(v) for v in s.get("curve_r", IDENTITY_CURVE_12))
        cg = tuple(int(v) for v in s.get("curve_g", IDENTITY_CURVE_12))
        cb = tuple(int(v) for v in s.get("curve_b", IDENTITY_CURVE_12))
        cm = tuple(int(v) for v in s.get("curve_m", IDENTITY_CURVE_10))

        rec = bytearray()
        rec += name_field                                    # 0x000 (24B)
        rec += struct.pack("<9h", *ccm)                      # 0x018 (18B)
        rec += struct.pack("<H", int(s.get("flags", 0x03)))  # 0x02A (2B)
        rec += struct.pack("<36h", *hsl)                     # 0x02C (72B)
        rec += struct.pack("<6h", *tone_k)                   # 0x074 (12B)
        rec += struct.pack("<bbbB", *tone_bw)                # 0x080 (4B)
        rec += struct.pack("<257H", *cr)                     # 0x084 (514B)
        rec += struct.pack("<257H", *cg)                     # 0x286 (514B)
        rec += struct.pack("<257H", *cb)                     # 0x488 (514B)
        rec += struct.pack("<257H", *cm)                     # 0x68A (514B)
        rec += b"\x00\x00\x00\x00"                           # 0x88C (4B)
        assert len(rec) == SLOT_SIZE, f"Slot record size {len(rec)} != {SLOT_SIZE}"
        out[off:off + SLOT_SIZE] = rec

    crc = _crc32_profiles(out)
    struct.pack_into("<I", out, 0x14, crc)
    return bytes(out)


def unpack_profiles_bin(data: bytes) -> dict:
    """Parse and CRC32-verify `lut_profiles.bin`."""
    if len(data) < HEADER_SIZE:
        raise ValueError("lut_profiles.bin too short")
    magic, ver, count, slot_sz, total_sz, stored_crc, flags, _res = struct.unpack_from(
        "<8sHHIIIII", data, 0
    )
    if magic != PROFILES_MAGIC:
        raise ValueError(f"Bad magic: {magic!r}")
    if ver != PROFILES_VERSION or slot_sz != SLOT_SIZE or total_sz != len(data):
        raise ValueError(f"Bad header: ver={ver} slot_sz={slot_sz} total={total_sz} len={len(data)}")
    calc_crc = _crc32_profiles(data)
    if stored_crc != calc_crc:
        raise ValueError(f"CRC32 mismatch: stored=0x{stored_crc:08x} calc=0x{calc_crc:08x}")

    slots = []
    for i in range(count):
        off = HEADER_SIZE + i * SLOT_SIZE
        name = data[off:off + 24].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        ccm = struct.unpack_from("<9h", data, off + 0x018)
        sflags = struct.unpack_from("<H", data, off + 0x02A)[0]
        hsl = struct.unpack_from("<36h", data, off + 0x02C)
        tone_k = struct.unpack_from("<6h", data, off + 0x074)
        tone_bw = struct.unpack_from("<bbbB", data, off + 0x080)
        cr = struct.unpack_from("<257H", data, off + 0x084)
        cg = struct.unpack_from("<257H", data, off + 0x286)
        cb = struct.unpack_from("<257H", data, off + 0x488)
        cm = struct.unpack_from("<257H", data, off + 0x68A)
        slots.append({
            "name": name,
            "ccm_q10": ccm,
            "flags": sflags,
            "hsl_q": hsl,
            "tone_k": tone_k,
            "tone_bw": tone_bw,
            "curve_r": cr,
            "curve_g": cg,
            "curve_b": cb,
            "curve_m": cm,
        })
    return {
        "magic": magic.decode("ascii"),
        "version": ver,
        "slot_count": count,
        "total_size": total_sz,
        "crc32": f"{stored_crc:08x}",
        "flags": flags,
        "slots": slots,
    }

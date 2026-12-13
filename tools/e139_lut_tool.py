#!/usr/bin/env python3
"""E-M1 Mark III 便携式自定义 LUT 转换与外挂名称工具 (单文件 EXE 源码).

支持:
  - 导入 .cube / .xmp / .lrtemplate 调色文件 (最多 8 个槽位)
  - 打开并编辑现有 SD 卡 QLU40.BIN / QLU41.BIN
  - 一键载入精选 8 套胶片预设
  - 自定义每个槽位的 SD 外挂名称，并实时预览相机取景器/屏幕 HUD 显示效果
  - 一键导出 QLU40.BIN & QLU41.BIN (QSB4, 41808 字节, 自动 CRC32 校验)
"""
import copy
import os
import struct
import sys
import threading
import traceback
from pathlib import Path

# Ensure bundled or repo modules are importable both in dev and PyInstaller --onefile
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _BASE_DIR = Path(sys._MEIPASS)
else:
    _BASE_DIR = Path(__file__).resolve().parent.parent
for _sub in (
    _BASE_DIR,
    _BASE_DIR / "tools",
    _BASE_DIR / "scratch" / "om_c_extract",
    _BASE_DIR / "E-M1-Miii" / "tools",
):
    if _sub.exists() and str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

import color_pipeline as cp  # noqa: E402
import quasi_lut  # noqa: E402
import quasi_fit  # noqa: E402
import quasi_bank  # noqa: E402
import quasi_bank_v4  # noqa: E402

try:
    import looks_library  # noqa: E402
except Exception:
    looks_library = None


HUD_VALID = set("0123456789-:ABCDEFGHIJKLMNOPQRSTUVWXYZ")

CUSTOM_RECIPES = {
    "cl_chrome": {
        "hue":   [-2, -1, 0, 0, 3, 1, -2, -4, -2, 2, 0, -2],
        "light": [-1, -1, 0, -1, -1, -1, -1, -1, -1, -1, -2, -1],
        "sat":   [-2, -1, -1, -1, -1, -3, -3, -3, -1, -3, -4, -4],
    },
    "cl_neg": {
        "hue":   [0, -1, 0, 0, 7, 6, -4, -3, 6, 7, 5, 0],
        "light": [-2, -3, -3, -2, -1, 1, 1, 1, -1, -3, -5, -4],
        "sat":   [-3, -2, -2, 0, -1, -5, -2, -2, -1, -4, -4, -4],
    },
    "ricoh_neg": {
        "hue":        [0, 1, 0, -1, 0, 0, -2, -2, 1, 2, 1, -1],
        "light":      [1, 1, 0, 0, 0, 0, 1, 1, 0, -1, -1, 0],
        "sat":        [-2, -1, -1, -1, -2, -3, -2, -2, -2, -3, -3, -2],
        "shadows":    {"color": "green-cyan", "strength": 1},
        "highlights": {"color": "yellow", "strength": 1},
        "blacks":     2,
        "whites":     -1,
    },
    "ricoh_pos": {
        "hue":        [0, 0, 0, -1, 0, -1, -1, -2, -1, 1, -1, -2],
        "light":      [0, 0, 0, -1, 0, -1, -2, -1, -1, -1, -1, 0],
        "sat":        [2, 2, 2, 2, 1, 1, 3, 2, 2, 0, -1, 1],
        "shadows":    {"color": "blue", "strength": 1},
        "highlights": {"color": "yellow", "strength": 1},
        "blacks":     -1,
        "whites":     1,
    },
    "portra": {
        "hue":   [1, 1, 0, 0, 0, 0, 1, 0, 0, 0, -2, -2],
        "light": [1, 1, 1, 0, 0, 0, -1, 0, 0, 0, 0, 0],
        "sat":   [-1, 0, 0, -1, -1, -2, -2, -2, -2, -3, -3, -2],
    },
    "gold": {
        "hue":   [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, -2, -2],
        "light": [2, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        "sat":   [4, 2, 0, 0, -1, -1, -2, -2, -3, -2, 0, 2],
    },
    "kchrome": {
        "hue":   [0, 0, 0, 0, 1, 0, -1, -2, -1, 1, -1, -1],
        "light": [-1, -2, -2, -2, -1, -1, -2, -1, -1, -1, -2, -2],
        "sat":   [1, 1, 2, 2, 0, -1, 1, 1, 0, -1, -1, 0],
    },
    "cinestill": {
        "hue":   [0, 0, -1, 0, 0, 0, 0, -2, -2, 0, 2, 0],
        "light": [0, 0, 2, 2, 0, 0, -1, 0, 0, 0, 0, 0],
        "sat":   [-1, 0, 2, 3, 0, 0, 2, 2, 2, -1, -2, -2],
    },
}

DEFAULT_FILM_PRESETS = [
    ("cl_chrome", "Classic Chrome", "1:CC",  {"shadows": {"color": "blue-cyan", "strength": 1}, "blacks": -1}),
    ("cl_neg",    "Classic Neg",    "2:CN",  {"shadows": {"color": "green-cyan", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": -1}),
    ("ricoh_neg", "Ricoh Neg",      "3:RGN", {"shadows": {"color": "green-cyan", "strength": 1}, "highlights": None}),
    ("ricoh_pos", "Ricoh Pos",      "4:RGP", {"shadows": None, "highlights": None, "blacks": -2, "whites": 1}),
    ("portra",    "Portra 400",     "5:P40", {"shadows": None, "highlights": {"color": "orange", "strength": 1}, "blacks": 1, "whites": -1}),
    ("gold",      "Gold 200",       "6:GLD", {"shadows": {"color": "orange-red", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": 1}),
    ("kchrome",   "Kodachrome 64",  "7:K64", {"shadows": None, "highlights": {"color": "orange", "strength": 1}, "blacks": -2, "whites": 1}),
    ("cinestill", "CineStill 800T", "8:800", {"shadows": {"color": "blue-cyan", "strength": 1}, "highlights": {"color": "orange", "strength": 1}, "blacks": -1}),
]


def sanitize_sd_name(raw: str) -> str:
    """Keep printable ASCII up to 19 chars (QSB4 NAMES slot is 20 bytes incl. NUL)."""
    cleaned = "".join(ch for ch in raw if 0x20 <= ord(ch) <= 0x7E).strip()
    return cleaned[:19]


def preview_hud_tag(slot_idx_0: int, sd_name: str) -> str:
    """Exact Python replica of firmware hud_set_dynamic @ 0x607f1c00 (fid=17, max 5 chars, e.g. 1:CLA)."""
    s = sanitize_sd_name(sd_name)
    if not s:
        return f"{slot_idx_0 + 1}:LUT"
    out = []
    if s.startswith("-") or (len(s) >= 2 and s[1] == ":"):
        limit = 5
        src = s
    else:
        out.extend([str(slot_idx_0 + 1), ":"])
        limit = 3
        src = s
    for ch in src:
        if len(out) >= 5:
            break
        u = ch.upper()
        if u in HUD_VALID:
            out.append(u)
            limit -= 1
            if limit <= 0:
                break
    return "".join(out)


def format_custom_hud(slot_idx_0: int, raw_hud: str) -> str:
    """Normalize user-typed HUD tag (max 5 chars in fid=17 charset; auto-prepends 'N:' if omitted)."""
    filtered = "".join(ch for ch in raw_hud.upper() if ch in HUD_VALID)[:5]
    if not filtered:
        return ""
    if filtered.startswith("-") or (len(filtered) >= 2 and filtered[1] == ":"):
        return filtered
    return f"{slot_idx_0 + 1}:{filtered[:3]}"


def effective_hud(slot_idx_0: int, item: dict) -> str:
    """Return exact HUD text shown on camera for a slot dict."""
    custom = format_custom_hud(slot_idx_0, item.get("hud", ""))
    if custom:
        return custom
    return preview_hud_tag(slot_idx_0, item.get("name", ""))


def build_default_presets():
    """Return list of 8 slot dicts using curated film recipes."""
    slots = []
    for key, title, hud_tag, extra in DEFAULT_FILM_PRESETS:
        if key in CUSTOM_RECIPES:
            lk = CUSTOM_RECIPES[key]
        elif looks_library is not None and key in looks_library.LOOKS:
            lk = looks_library.LOOKS[key]
        else:
            continue
        rec = {
            "name": title,
            "modes": list(quasi_lut.DEFAULT_MODES),
            "art": True,
            "hue": list(lk["hue"]),
            "light": list(lk["light"]),
            "sat_native": [min(int(s * 200), 50) for s in lk["sat"]],
        }
        for opt in ("shadows", "highlights", "blacks", "whites", "matrix"):
            if opt in lk:
                rec[opt] = copy.deepcopy(lk[opt])
        for k_ex, v_ex in extra.items():
            if v_ex is None:
                rec.pop(k_ex, None)
            else:
                rec[k_ex] = copy.deepcopy(v_ex)
        slots.append({"name": title, "hud": hud_tag, "source": "内置胶片预设", "path": None, "recipe": rec})
    return slots


def _recipe_to_em13_slot(disp_name: str, rec: dict) -> dict:
    """Convert a normalized Quasi-LUT recipe into an EM13LUTP slot with exact row-sum=1024 CCM."""
    eff = quasi_lut.effective_recipe(rec)
    if "matrix_q10" in eff:
        ccm_q10 = cp.quantize_ccm_q10(
            [v / 1024.0 for v in eff["matrix_q10"]]
        )
    elif "matrix" in eff:
        ccm_q10 = cp.quantize_ccm_q10(eff["matrix"])
    else:
        ccm_q10 = cp.UNITY_Q10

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
    curves = eff.get("curves") or {}
    cr = tuple(int(v) for v in curves.get("r", cp.IDENTITY_CURVE_12))
    cg = tuple(int(v) for v in curves.get("g", cp.IDENTITY_CURVE_12))
    cb = tuple(int(v) for v in curves.get("b", cp.IDENTITY_CURVE_12))
    cm = tuple(int(v) for v in curves.get("master", cp.IDENTITY_CURVE_10))
    return {
        "name": disp_name[:23],
        "ccm_q10": ccm_q10,
        "flags": 0x07,
        "hsl_q": tuple(hsl_q),
        "tone_k": tone_k,
        "tone_bw": tone_bw,
        "curve_r": cr,
        "curve_g": cg,
        "curve_b": cb,
        "curve_m": cm,
    }


def convert_and_export(slots, out_dir: Path, quality: str = "fast", log=print):
    """Convert any pending LUT files and export BOTH:
      - LUT/lut_profiles.bin (+ LUT/LUTPROF.BIN): EM13LUTP v2 pack with Slot 0 Identity Test
      - QLU40.BIN & QLU41.BIN: QSB4 bank (41808 bytes, synced exact row-sum=1024 CCMs)
    """
    if not slots:
        raise ValueError("请至少添加 1 个 LUT（最多 8 个）")
    if len(slots) > 8:
        raise ValueError("最多只支持 8 个 LUT 槽位")

    profiles = []
    em13_slots = [cp.make_identity_slot()]
    for idx, item in enumerate(slots, 1):
        disp_name = sanitize_sd_name(item["name"]) or f"LUT {idx}"
        hud_tag = effective_hud(idx - 1, item)
        if item.get("recipe") is not None:
            rec = copy.deepcopy(item["recipe"])
            rec["modes"] = list(quasi_lut.DEFAULT_MODES)
            if "sat_native" in rec:
                rec["sat_native"] = [min(int(v), 50) for v in rec["sat_native"]]
            if any(rec.get(k_opt) for k_opt in ("shadows", "highlights", "k")):
                rec.pop("curves", None)
            em_slot = _recipe_to_em13_slot(disp_name, rec)
            rec["matrix_q10"] = list(em_slot["ccm_q10"])
            log(f"[{idx}/{len(slots)}] 使用已就绪配方: {disp_name} (HUD: {hud_tag}, 行和=1024)")
        else:
            lp = Path(item["path"])
            if not lp.is_file():
                raise FileNotFoundError(f"找不到文件: {lp}")
            if lp.suffix.lower() == ".cube":
                log(f"[{idx}/{len(slots)}] 线性光无偏绿拟合 {lp.name} ...")
                cube = cp.CubeLUT.load(lp)
                em_slot = cp.fit_cube_to_slot(cube, disp_name)
                rec = {
                    "name": disp_name,
                    "modes": list(quasi_lut.DEFAULT_MODES),
                    "art": True,
                    "hue": [0] * 12,
                    "light": [0] * 12,
                    "sat_native": [0] * 12,
                    "matrix_q10": list(em_slot["ccm_q10"]),
                    "curves": {
                        "r": list(em_slot["curve_r"]),
                        "g": list(em_slot["curve_g"]),
                        "b": list(em_slot["curve_b"]),
                        # Master MUST stay linear identity because r/g/b already carry the full tone curve!
                        "master": list(cp.IDENTITY_CURVE_10),
                    },
                }
            else:
                log(f"[{idx}/{len(slots)}] 正在拟合 {lp.name} (质量={quality})...")
                grade = quasi_fit.load_grade(str(lp))
                res = quasi_fit.fit(grade, level="full", quality=quality)
                rec = dict(res["recipe"])
                rec["modes"] = list(quasi_lut.DEFAULT_MODES)
                if "sat_native" in rec:
                    rec["sat_native"] = [min(int(v), 50) for v in rec["sat_native"]]
                em_slot = _recipe_to_em13_slot(disp_name, rec)
                rec["matrix_q10"] = list(em_slot["ccm_q10"])
            log(f"    -> 完成拟合，名称={disp_name}，HUD={hud_tag}，CCM行和=1024")
        em13_slots.append(em_slot)

        custom_hud = format_custom_hud(idx - 1, item.get("hud", ""))
        if custom_hud and len(custom_hud) == 5 and disp_name and disp_name != custom_hud:
            rec["name"] = f"{custom_hud}|{disp_name}"[:18]
        elif custom_hud:
            rec["name"] = custom_hud
        else:
            rec["name"] = disp_name
        profiles.append(rec)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Export SD:/LUT/lut_profiles.bin (+ FAT32 8.3 alias LUTPROF.BIN)
    prof_bytes = cp.pack_profiles_bin(em13_slots, clear_native_hsl=True)
    prof_dec = cp.unpack_profiles_bin(prof_bytes)
    lut_dir = out_dir / "LUT"
    lut_dir.mkdir(parents=True, exist_ok=True)
    (lut_dir / "lut_profiles.bin").write_bytes(prof_bytes)
    (lut_dir / "LUTPROF.BIN").write_bytes(prof_bytes)

    # 2. Export QSB4 QLU40.BIN & QLU41.BIN
    cfg = quasi_lut.normalise({"profiles": profiles, "default": {"on": False, "profile": 1}}, allow_empty=True)
    bank_bytes = quasi_bank_v4.encode(cfg, 1)
    decoded = quasi_bank_v4.decode(bank_bytes)
    assert len(bank_bytes) == 41808, f"Unexpected size: {len(bank_bytes)}"
    for fn in ("QLU40.BIN", "QLU41.BIN"):
        (out_dir / fn).write_bytes(bank_bytes)

    decoded["profiles_crc32"] = prof_dec["crc32"]
    decoded["profiles_slots"] = prof_dec["slot_count"]
    log(f"导出成功! LUT/lut_profiles.bin={len(prof_bytes)}B (含 Identity Test 共 {prof_dec['slot_count']} 槽, CRC32={prof_dec['crc32']})")
    log(f"  -> {lut_dir / 'lut_profiles.bin'}")
    log(f"  -> {out_dir / 'QLU40.BIN'} & QLU41.BIN ({len(bank_bytes)}B, CRC32={decoded['crc32']})")
    return decoded


def run_self_test(out_dir: Path):
    """CLI self-test: verify all 8 default presets + synthetic .cube/.xmp export & CRC32."""
    defaults = build_default_presets()
    assert len(defaults) == 8, f"Expected 8 default presets, got {len(defaults)}"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Synthetic warm 3D .cube (5x5x5)
    cube_p = out_dir / "test_warm.cube"
    lines = ["TITLE \"Warm Test\"", "LUT_3D_SIZE 5"]
    for b in range(5):
        for g in range(5):
            for r in range(5):
                rf = min(1.0, (r / 4.0) * 1.05)
                gf = (g / 4.0)
                bf = max(0.0, (b / 4.0) * 0.92)
                lines.append(f"{rf:.6f} {gf:.6f} {bf:.6f}")
    cube_p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 2. Synthetic Lightroom .xmp
    xmp_p = out_dir / "test_teal.xmp"
    xmp_p.write_text(
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"\n'
        '   crs:HueAdjustmentBlue="-20"\n'
        '   crs:SaturationAdjustmentGreen="-15"\n'
        '   crs:LuminanceAdjustmentOrange="10"\n'
        '   crs:Contrast2012="15"/>\n'
        ' </rdf:RDF>\n'
        '</x:xmpmeta>\n',
        encoding="utf-8",
    )

    slots = [
        {"name": "1:WRM", "source": "test_warm.cube", "path": str(cube_p), "recipe": None},
        {"name": "Teal Film", "source": "test_teal.xmp", "path": str(xmp_p), "recipe": None},
    ] + build_default_presets()[:2]

    decoded = convert_and_export(slots, out_dir, quality="fast", log=print)
    names = [p["name"] for p in decoded["document"]["profiles"]]
    assert names[:2] == ["1:WRM", "Teal Film"], f"Name mismatch: {names}"
    assert preview_hud_tag(0, names[0]) == "1:WRM"
    assert preview_hud_tag(1, names[1]) == "2:TEA"
    print("SELF-TEST PASSED! Names:", names, "CRC32:", decoded["crc32"])


def launch_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("E-M1 Mark III 实时 LUT 转换工具 v5 (线性光无偏绿 + LUT V2/QSB4)")
    root.geometry("820x600")
    root.minsize(760, 540)

    style = ttk.Style()
    try:
        style.theme_use("vista")
    except Exception:
        pass

    slots = build_default_presets()

    # Top toolbar
    top = ttk.Frame(root, padding=(10, 8))
    top.pack(fill=tk.X)

    ttk.Label(top, text="奥林巴斯 E-M1 Mark III 定制固件 LUT 打包工具 (支持 .cube / .xmp / .lrtemplate / QLU40.BIN)",
              font=("Microsoft YaHei UI", 10, "bold")).pack(side=tk.LEFT)

    # Action buttons
    btns = ttk.Frame(root, padding=(10, 4))
    btns.pack(fill=tk.X)

    # Treeview for 8 slots
    mid = ttk.Frame(root, padding=(10, 4))
    mid.pack(fill=tk.BOTH, expand=True)

    cols = ("slot", "name", "hud", "source")
    tree = ttk.Treeview(mid, columns=cols, show="headings", height=9, selectmode="browse")
    tree.heading("slot", text="槽位")
    tree.heading("name", text="SD 外挂名称 (英文/数字, <=19字符)")
    tree.heading("hud", text="相机 HUD 实显预览")
    tree.heading("source", text="来源文件 / 预设")
    tree.column("slot", width=60, anchor="center")
    tree.column("name", width=240, anchor="w")
    tree.column("hud", width=150, anchor="center")
    tree.column("source", width=310, anchor="w")
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    sb = ttk.Scrollbar(mid, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    sb.pack(side=tk.RIGHT, fill=tk.Y)

    # Inline editor for selected slot's SD name & custom HUD text
    edit_fr = ttk.LabelFrame(root, text="外挂名称 & 相机 HUD 显示编辑（保存到 QLU40.BIN，相机屏幕/取景器直接读取）", padding=(10, 6))
    edit_fr.pack(fill=tk.X, padx=10, pady=4)

    name_var = tk.StringVar()
    hud_var = tk.StringVar()
    syncing = [False]

    ttk.Label(edit_fr, text="槽位名称:").pack(side=tk.LEFT)
    name_entry = ttk.Entry(edit_fr, textvariable=name_var, width=22)
    name_entry.pack(side=tk.LEFT, padx=(4, 12))

    ttk.Label(edit_fr, text="相机 HUD 显示(<=5字):").pack(side=tk.LEFT)
    hud_entry = ttk.Entry(edit_fr, textvariable=hud_var, width=10, font=("Consolas", 10, "bold"))
    hud_entry.pack(side=tk.LEFT, padx=(4, 10))

    ttk.Label(edit_fr, text="支持 0-9 / A-Z / : (如 1:CC、6:GLD，直接填 CC 会自动加槽位号)",
              foreground="#555555").pack(side=tk.LEFT)

    # Export bar
    exp_fr = ttk.Frame(root, padding=(10, 6))
    exp_fr.pack(fill=tk.X)

    quality_var = tk.StringVar(value="fast")
    ttk.Label(exp_fr, text="拟合质量:").pack(side=tk.LEFT)
    ttk.Radiobutton(exp_fr, text="快速 (推荐)", variable=quality_var, value="fast").pack(side=tk.LEFT, padx=(4, 8))
    ttk.Radiobutton(exp_fr, text="精细 (较慢)", variable=quality_var, value="normal").pack(side=tk.LEFT, padx=(0, 16))

    export_btn = ttk.Button(exp_fr, text="一键生成 QLU40.BIN & QLU41.BIN (导出到 SD 卡)")
    export_btn.pack(side=tk.RIGHT)

    # Log box
    log_fr = ttk.LabelFrame(root, text="转换日志", padding=(8, 4))
    log_fr.pack(fill=tk.BOTH, expand=False, padx=10, pady=(2, 10))
    log_txt = tk.Text(log_fr, height=7, state="disabled", font=("Consolas", 9))
    log_txt.pack(fill=tk.BOTH, expand=True)

    def append_log(msg: str):
        def _do():
            log_txt.configure(state="normal")
            log_txt.insert(tk.END, msg + "\n")
            log_txt.see(tk.END)
            log_txt.configure(state="disabled")
        root.after(0, _do)

    def get_sel_index():
        sel = tree.selection()
        if not sel:
            return None
        return int(sel[0])

    def refresh_tree(select_idx=None):
        tree.delete(*tree.get_children())
        for i, item in enumerate(slots):
            nm = sanitize_sd_name(item["name"])
            hud = effective_hud(i, item)
            tree.insert("", tk.END, iid=str(i), values=(f"槽位 {i + 1}", nm, hud, item["source"]))
        if select_idx is not None and 0 <= select_idx < len(slots):
            tree.selection_set(str(select_idx))
            tree.focus(str(select_idx))
            on_select(None)

    def on_select(_evt):
        idx = get_sel_index()
        syncing[0] = True
        try:
            if idx is None or idx >= len(slots):
                name_var.set("")
                hud_var.set("")
                return
            name_var.set(slots[idx]["name"])
            hud_var.set(effective_hud(idx, slots[idx]))
        finally:
            syncing[0] = False

    def on_name_change(*_args):
        if syncing[0]:
            return
        idx = get_sel_index()
        if idx is None or idx >= len(slots):
            return
        clean = sanitize_sd_name(name_var.get())
        slots[idx]["name"] = clean
        hud = effective_hud(idx, slots[idx])
        if not slots[idx].get("hud"):
            syncing[0] = True
            try:
                hud_var.set(hud)
            finally:
                syncing[0] = False
        tree.item(str(idx), values=(f"槽位 {idx + 1}", clean, hud, slots[idx]["source"]))

    def on_hud_change(*_args):
        if syncing[0]:
            return
        idx = get_sel_index()
        if idx is None or idx >= len(slots):
            return
        raw = hud_var.get()
        slots[idx]["hud"] = raw
        hud = effective_hud(idx, slots[idx])
        # Keep 槽位名称 completely independent (do NOT overwrite name_var!)
        tree.item(str(idx), values=(f"槽位 {idx + 1}", sanitize_sd_name(slots[idx]["name"]), hud, slots[idx]["source"]))

    tree.bind("<<TreeviewSelect>>", on_select)
    name_var.trace_add("write", on_name_change)
    hud_var.trace_add("write", on_hud_change)

    def add_lut_files():
        if len(slots) >= 8:
            messagebox.showwarning("槽位已满", "最多只能放 8 个 LUT，请先删除或清空不需要的槽位。")
            return
        paths = filedialog.askopenfilenames(
            title="选择 LUT / Lightroom 预设文件",
            filetypes=[
                ("支持的所有调色文件", "*.cube *.xmp *.lrtemplate"),
                ("3D LUT (*.cube)", "*.cube"),
                ("Lightroom 预设 (*.xmp;*.lrtemplate)", "*.xmp *.lrtemplate"),
                ("所有文件", "*.*"),
            ],
        )
        if not paths:
            return
        added = 0
        for p in paths:
            if len(slots) >= 8:
                break
            lp = Path(p)
            nm = sanitize_sd_name(lp.stem) or f"LUT {len(slots) + 1}"
            slots.append({"name": nm, "hud": "", "source": lp.name, "path": str(lp), "recipe": None})
            added += 1
        refresh_tree(len(slots) - 1)
        append_log(f"已添加 {added} 个 LUT 文件（当前共 {len(slots)}/8 个槽位）。")

    def open_existing_bin():
        p = filedialog.askopenfilename(
            title="打开现有的 QLU40.BIN 或 QLU41.BIN",
            filetypes=[("Olympus QSB4 LUT 文件", "QLU40.BIN QLU41.BIN *.BIN"), ("所有文件", "*.*")],
        )
        if not p:
            return
        try:
            raw_bin = Path(p).read_bytes()
            decoded = quasi_bank_v4.decode(raw_bin)
            profs = decoded["document"]["profiles"]
            slots.clear()
            for prof in profs:
                raw_nm = sanitize_sd_name(prof.get("name", ""))
                if "|" in raw_nm:
                    h_part, d_part = raw_nm.split("|", 1)
                    custom_hud = h_part.strip()
                    disp_nm = d_part.strip() or custom_hud
                elif raw_nm.startswith("-") or (len(raw_nm) >= 2 and raw_nm[1] == ":"):
                    disp_nm, custom_hud = raw_nm, raw_nm
                else:
                    disp_nm, custom_hud = raw_nm, ""
                slots.append({
                    "name": disp_nm,
                    "hud": custom_hud,
                    "source": f"已加载: {Path(p).name}",
                    "path": None,
                    "recipe": copy.deepcopy(prof),
                })
            refresh_tree(0 if slots else None)
            append_log(f"已从 {Path(p).name} 加载 {len(slots)} 个 LUT (CRC32={decoded['crc32']})。")
        except Exception as e:
            messagebox.showerror("打开失败", f"无法解析该 QLU 文件:\n{e}")

    def load_defaults():
        slots.clear()
        slots.extend(build_default_presets())
        refresh_tree(0)
        append_log("已载入默认 8 套胶片预设。")

    def move_slot(delta: int):
        idx = get_sel_index()
        if idx is None:
            return
        new_idx = idx + delta
        if 0 <= new_idx < len(slots):
            slots[idx], slots[new_idx] = slots[new_idx], slots[idx]
            refresh_tree(new_idx)

    def remove_slot():
        idx = get_sel_index()
        if idx is None:
            return
        slots.pop(idx)
        refresh_tree(min(idx, len(slots) - 1) if slots else None)

    def clear_slots():
        slots.clear()
        refresh_tree(None)
        append_log("已清空全部槽位。")

    def do_export():
        if not slots:
            messagebox.showwarning("无内容", "请先添加至少 1 个 LUT。")
            return
        out_dir = filedialog.askdirectory(title="选择输出目录（可直接选 SD 卡根目录）")
        if not out_dir:
            return
        export_btn.configure(state="disabled")
        q = quality_var.get()
        snapshot = copy.deepcopy(slots)

        def worker():
            try:
                dec = convert_and_export(snapshot, Path(out_dir), quality=q, log=append_log)
                root.after(0, lambda: messagebox.showinfo(
                    "导出成功",
                    f"已生成 LUT/lut_profiles.bin 及 QLU40.BIN / QLU41.BIN！\n\n"
                    f"输出目录: {out_dir}\n"
                    f"LUT 数量: Identity Test + {len(snapshot)} 个预设\n"
                    f"lut_profiles.bin CRC32: {dec['profiles_crc32']} (通过)\n"
                    f"QLU40.BIN CRC32: {dec['crc32']} (通过)\n\n"
                    f"直接复制到 SD 卡根目录即可零刷机生效。"
                ))
            except Exception as e:
                append_log("错误: " + traceback.format_exc())
                root.after(0, lambda: messagebox.showerror("转换失败", str(e)))
            finally:
                root.after(0, lambda: export_btn.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    export_btn.configure(command=do_export)

    ttk.Button(btns, text="+ 添加 .cube / .xmp", command=add_lut_files).pack(side=tk.LEFT, padx=(0, 6))
    ttk.Button(btns, text="打开 QLU40.BIN", command=open_existing_bin).pack(side=tk.LEFT, padx=(0, 6))
    ttk.Button(btns, text="载入默认 8 套胶片", command=load_defaults).pack(side=tk.LEFT, padx=(0, 14))
    ttk.Button(btns, text="上移", command=lambda: move_slot(-1)).pack(side=tk.LEFT, padx=(0, 4))
    ttk.Button(btns, text="下移", command=lambda: move_slot(1)).pack(side=tk.LEFT, padx=(0, 4))
    ttk.Button(btns, text="删除选中", command=remove_slot).pack(side=tk.LEFT, padx=(0, 4))
    ttk.Button(btns, text="清空", command=clear_slots).pack(side=tk.LEFT)

    refresh_tree(0)
    append_log("就绪：已预载 8 套经典胶片配方。可直接修改外挂名称或添加 .cube/.xmp 后导出 QLU40.BIN。")
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test":
        target = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path("build/exe_selftest")
        run_self_test(target)
    else:
        launch_gui()

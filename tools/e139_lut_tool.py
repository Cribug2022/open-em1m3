#!/usr/bin/env python3
"""Bilingual Olympus E-M1 LUT converter, based on E139 LUT Tool v5."""
import copy

LANG = "de"


class LocalText(str):
    def __new__(cls, de, en):
        value = super().__new__(cls, de if LANG == "de" else en)
        value.de, value.en = de, en
        return value

    def __reduce__(self):
        return (LocalText, (self.de, self.en))

    def current(self):
        return self.de if LANG == "de" else self.en


def tr(de, en):
    return LocalText(de, en)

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
    """Keep printable ASCII up to 18 chars (QSB4 NAMES slot is 20 bytes incl. NUL)."""
    cleaned = "".join(ch for ch in raw if 0x20 <= ord(ch) <= 0x7E).strip()
    return cleaned[:18]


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
        slots.append({"name": title, "hud": hud_tag, "source": tr('Integrierte Filmprofile', 'Built-in film presets'), "path": None, "recipe": rec})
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
        raise ValueError(tr('Bitte mindestens eine LUT hinzufügen (maximal acht).', 'Add at least one LUT (maximum eight).'))
    if len(slots) > 8:
        raise ValueError(tr('Es werden maximal acht LUT-Slots unterstützt.', 'Up to eight LUT slots are supported.'))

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
            log(tr(f'[{idx}/{len(slots)}] Vorhandenes Profil: {disp_name} (HUD: {hud_tag}, Zeilensumme=1024)', f'[{idx}/{len(slots)}] Existing profile: {disp_name} (HUD: {hud_tag}, row sum=1024)'))
        else:
            lp = Path(item["path"])
            if not lp.is_file():
                raise FileNotFoundError(tr(f'Datei nicht gefunden: {lp}', f'File not found: {lp}'))
            if lp.suffix.lower() == ".cube":
                log(tr(f'[{idx}/{len(slots)}] Anpassung in linearem RGB: {lp.name} ...', f'[{idx}/{len(slots)}] Fitting in linear RGB: {lp.name} ...'))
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
                log(tr(f'[{idx}/{len(slots)}] Passe {lp.name} an (Qualität={quality}) ...', f'[{idx}/{len(slots)}] Fitting {lp.name} (quality={quality}) ...'))
                # Explicit import: PyInstaller must collect the optimizer used by quasi_fit_v7.
                import scipy.optimize
                grade = quasi_fit.load_grade(str(lp))
                res = quasi_fit.fit(grade, level="full", quality=quality)
                rec = dict(res["recipe"])
                rec["modes"] = list(quasi_lut.DEFAULT_MODES)
                if "sat_native" in rec:
                    rec["sat_native"] = [min(int(v), 50) for v in rec["sat_native"]]
                em_slot = _recipe_to_em13_slot(disp_name, rec)
                rec["matrix_q10"] = list(em_slot["ccm_q10"])
            log(tr(f'    -> Fertig: {disp_name}, HUD={hud_tag}, CCM-Zeilensumme=1024', f'    -> Done: {disp_name}, HUD={hud_tag}, CCM row sum=1024'))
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
    log(tr(f"Export erfolgreich! LUT/lut_profiles.bin={len(prof_bytes)} B (inkl. Identity Test: {prof_dec['slot_count']} Slots, CRC32={prof_dec['crc32']})", f"Export successful! LUT/lut_profiles.bin={len(prof_bytes)} B (including Identity Test: {prof_dec['slot_count']} slots, CRC32={prof_dec['crc32']})"))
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
    window_title = tr('Olympus E-M1 LUT-Konverter v5 – Deutsch / English', 'Olympus E-M1 LUT Converter v5 – Deutsch / English')
    root.title(window_title.current())
    root.geometry("1040x660")
    root.minsize(960, 600)

    style = ttk.Style()
    try:
        style.theme_use("vista")
    except Exception:
        pass

    slots = build_default_presets()
    translated_widgets = []
    translated_headings = []

    def widget(factory, parent, **kwargs):
        caption = kwargs.get("text")
        if isinstance(caption, LocalText):
            kwargs["text"] = caption.current()
        control = factory(parent, **kwargs)
        if isinstance(caption, LocalText):
            translated_widgets.append((control, caption))
        return control

    def heading(column, caption):
        tree.heading(column, text=caption.current())
        translated_headings.append((column, caption))

    def source_text(item):
        source = item["source"]
        return source.current() if isinstance(source, LocalText) else source

    def switch_language(_event=None):
        global LANG
        LANG = "de" if language_var.get() == "Deutsch" else "en"
        root.title(window_title.current())
        for control, caption in translated_widgets:
            control.configure(text=caption.current())
        for column, caption in translated_headings:
            tree.heading(column, text=caption.current())
        refresh_tree(get_sel_index())

    # Top toolbar
    top = ttk.Frame(root, padding=(10, 8))
    top.pack(fill=tk.X)

    widget(ttk.Label, top, text=tr('Olympus E-M1 LUT-Konverter (.cube / .xmp / .lrtemplate / QLU40.BIN)', 'Olympus E-M1 LUT converter (.cube / .xmp / .lrtemplate / QLU40.BIN)'),
              font=("Segoe UI", 10, "bold")).pack(side=tk.LEFT)

    language_var = tk.StringVar(value="Deutsch" if LANG == "de" else "English")
    language_box = ttk.Combobox(top, state="readonly", width=12, textvariable=language_var,
                                values=("Deutsch", "English"))
    language_box.pack(side=tk.RIGHT)
    language_box.bind("<<ComboboxSelected>>", switch_language)

    # Action buttons
    btns = ttk.Frame(root, padding=(10, 4))
    btns.pack(fill=tk.X)

    # Treeview for 8 slots
    mid = ttk.Frame(root, padding=(10, 4))
    mid.pack(fill=tk.BOTH, expand=True)

    cols = ("slot", "name", "hud", "source")
    tree = ttk.Treeview(mid, columns=cols, show="headings", height=9, selectmode="browse")
    heading("slot", tr('Slot', 'Slot'))
    heading("name", tr('Profilname (ASCII, max. 18 Zeichen)', 'Profile name (ASCII, max. 18 chars)'))
    heading("hud", tr('HUD-Vorschau*', 'HUD preview*'))
    heading("source", tr('Quelldatei / Profil', 'Source file / preset'))
    tree.column("slot", width=60, anchor="center")
    tree.column("name", width=240, anchor="w")
    tree.column("hud", width=150, anchor="center")
    tree.column("source", width=410, anchor="w")
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    sb = ttk.Scrollbar(mid, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    sb.pack(side=tk.RIGHT, fill=tk.Y)

    # Inline editor for selected slot's SD name & custom HUD text
    edit_fr = widget(ttk.LabelFrame, root, text=tr('Profilname und HUD-Kürzel (QLU40.BIN / QLU41.BIN)', 'Profile name and HUD tag (QLU40.BIN / QLU41.BIN)'), padding=(10, 6))
    edit_fr.pack(fill=tk.X, padx=10, pady=4)

    name_var = tk.StringVar()
    hud_var = tk.StringVar()
    syncing = [False]

    widget(ttk.Label, edit_fr, text=tr('Profilname:', 'Profile name:')).pack(side=tk.LEFT)
    name_entry = ttk.Entry(edit_fr, textvariable=name_var, width=22)
    name_entry.pack(side=tk.LEFT, padx=(4, 12))

    widget(ttk.Label, edit_fr, text=tr('HUD (max. 5 Zeichen):', 'HUD (max. 5 chars):')).pack(side=tk.LEFT)
    hud_entry = ttk.Entry(edit_fr, textvariable=hud_var, width=10, font=("Consolas", 10, "bold"))
    hud_entry.pack(side=tk.LEFT, padx=(4, 10))

    widget(ttk.Label, edit_fr, text=tr('* HUD abhängig von Firmware; E-M1 II verwendet feste Kürzel.', '* HUD depends on firmware; E-M1 II uses fixed tags.'),
              foreground="#555555").pack(side=tk.LEFT)

    # Export bar
    exp_fr = ttk.Frame(root, padding=(10, 6))
    exp_fr.pack(fill=tk.X)

    quality_var = tk.StringVar(value="fast")
    widget(ttk.Label, exp_fr, text=tr('Anpassungsqualität:', 'Fitting quality:')).pack(side=tk.LEFT)
    widget(ttk.Radiobutton, exp_fr, text=tr('Schnell (empfohlen)', 'Fast (recommended)'), variable=quality_var, value="fast").pack(side=tk.LEFT, padx=(4, 8))
    widget(ttk.Radiobutton, exp_fr, text=tr('Fein (langsamer)', 'Fine (slower)'), variable=quality_var, value="normal").pack(side=tk.LEFT, padx=(0, 16))

    export_btn = widget(ttk.Button, exp_fr, text=tr('QLU40.BIN und QLU41.BIN exportieren', 'Export QLU40.BIN and QLU41.BIN'))
    export_btn.pack(side=tk.RIGHT)

    # Log box
    log_fr = widget(ttk.LabelFrame, root, text=tr('Konvertierungsprotokoll', 'Conversion log'), padding=(8, 4))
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
            tree.insert("", tk.END, iid=str(i), values=(tr(f'Slot {i + 1}', f'Slot {i + 1}'), nm, hud, source_text(item)))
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
        tree.item(str(idx), values=(tr(f'Slot {idx + 1}', f'Slot {idx + 1}'), clean, hud, source_text(slots[idx])))

    def on_hud_change(*_args):
        if syncing[0]:
            return
        idx = get_sel_index()
        if idx is None or idx >= len(slots):
            return
        raw = hud_var.get()
        slots[idx]["hud"] = raw
        hud = effective_hud(idx, slots[idx])
        # Keep the profile name completely independent (do NOT overwrite name_var!)
        tree.item(str(idx), values=(tr(f'Slot {idx + 1}', f'Slot {idx + 1}'), sanitize_sd_name(slots[idx]["name"]), hud, source_text(slots[idx])))

    tree.bind("<<TreeviewSelect>>", on_select)
    name_var.trace_add("write", on_name_change)
    hud_var.trace_add("write", on_hud_change)

    def add_lut_files():
        if len(slots) >= 8:
            messagebox.showwarning(tr('Alle Slots belegt', 'All slots occupied'), tr('Maximal acht LUTs. Bitte zuerst einen Slot freigeben.', 'Maximum eight LUTs. Free a slot first.'))
            return
        paths = filedialog.askopenfilenames(
            title=tr('LUT / Lightroom-Profil auswählen', 'Select LUT / Lightroom preset'),
            filetypes=[
                (tr('Alle unterstützten Farbprofile', 'All supported color profiles'), "*.cube *.xmp *.lrtemplate"),
                ("3D LUT (*.cube)", "*.cube"),
                (tr('Lightroom-Profile (*.xmp; *.lrtemplate)', 'Lightroom presets (*.xmp; *.lrtemplate)'), "*.xmp *.lrtemplate"),
                (tr('Alle Dateien', 'All files'), "*.*"),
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
        append_log(tr(f'{added} LUT-Dateien hinzugefügt ({len(slots)}/8 Slots belegt).', f'Added {added} LUT files ({len(slots)}/8 slots occupied).'))

    def open_existing_bin():
        p = filedialog.askopenfilename(
            title=tr('Vorhandene QLU40.BIN oder QLU41.BIN öffnen', 'Open existing QLU40.BIN or QLU41.BIN'),
            filetypes=[(tr('Olympus QSB4-LUT-Datei', 'Olympus QSB4 LUT file'), "QLU40.BIN QLU41.BIN *.BIN"), (tr('Alle Dateien', 'All files'), "*.*")],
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
                    "source": tr(f'Geladen: {Path(p).name}', f'Loaded: {Path(p).name}'),
                    "path": None,
                    "recipe": copy.deepcopy(prof),
                })
            refresh_tree(0 if slots else None)
            append_log(tr(f"{len(slots)} LUTs aus {Path(p).name} geladen (CRC32={decoded['crc32']}).", f"Loaded {len(slots)} LUTs from {Path(p).name} (CRC32={decoded['crc32']})."))
        except Exception as e:
            messagebox.showerror(tr('Öffnen fehlgeschlagen', 'Could not open'), tr(f'QLU-Datei kann nicht gelesen werden:\n{e}', f'Unable to read QLU file:\n{e}'))

    def load_defaults():
        slots.clear()
        slots.extend(build_default_presets())
        refresh_tree(0)
        append_log(tr('Acht Standard-Filmprofile geladen.', 'Eight default film presets loaded.'))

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
        append_log(tr('Alle Slots geleert.', 'All slots cleared.'))

    def do_export():
        if not slots:
            messagebox.showwarning(tr('Keine Profile', 'No profiles'), tr('Bitte zuerst mindestens eine LUT hinzufügen.', 'Add at least one LUT first.'))
            return
        out_dir = filedialog.askdirectory(title=tr('Ausgabeordner auswählen (auch SD-Karten-Stammordner möglich)', 'Choose output folder (SD card root is supported)'))
        if not out_dir:
            return
        export_btn.configure(state="disabled")
        q = quality_var.get()
        snapshot = copy.deepcopy(slots)

        def worker():
            try:
                dec = convert_and_export(snapshot, Path(out_dir), quality=q, log=append_log)
                root.after(0, lambda: messagebox.showinfo(
                    tr('Export erfolgreich', 'Export successful'),
                    tr(f'LUT/lut_profiles.bin und QLU40.BIN / QLU41.BIN erstellt.\n\n', f'Created LUT/lut_profiles.bin and QLU40.BIN / QLU41.BIN.\n\n') +
                    tr(f'Ausgabeordner: {out_dir}\n', f'Output folder: {out_dir}\n') +
                    tr(f'LUTs: Identity Test + {len(snapshot)} Profile\n', f'LUTs: Identity Test + {len(snapshot)} presets\n') +
                    tr(f"lut_profiles.bin CRC32: {dec['profiles_crc32']} (geprüft)\n", f"lut_profiles.bin CRC32: {dec['profiles_crc32']} (verified)\n") +
                    tr(f"QLU40.BIN CRC32: {dec['crc32']} (geprüft)\n\n", f"QLU40.BIN CRC32: {dec['crc32']} (verified)\n\n") +
                    tr(f'Für kompatible Custom-Firmware: QLU40.BIN und QLU41.BIN in den Stammordner der SD-Karte kopieren.', f'For compatible custom firmware: copy QLU40.BIN and QLU41.BIN to the SD card root.')
                ))
            except Exception as e:
                append_log(tr('Fehler: ', 'Error: ') + traceback.format_exc())
                root.after(0, lambda error=str(e): messagebox.showerror(tr('Konvertierung fehlgeschlagen', 'Conversion failed'), error))
            finally:
                root.after(0, lambda: export_btn.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    export_btn.configure(command=do_export)

    widget(ttk.Button, btns, text=tr('+ LUT / Preset hinzufügen', '+ Add LUT / preset'), command=add_lut_files).pack(side=tk.LEFT, padx=(0, 6))
    widget(ttk.Button, btns, text=tr('QLU-BIN öffnen', 'Open QLU BIN'), command=open_existing_bin).pack(side=tk.LEFT, padx=(0, 6))
    widget(ttk.Button, btns, text=tr('8 Filmprofile laden', 'Load 8 film presets'), command=load_defaults).pack(side=tk.LEFT, padx=(0, 14))
    widget(ttk.Button, btns, text=tr('Nach oben', 'Move up'), command=lambda: move_slot(-1)).pack(side=tk.LEFT, padx=(0, 4))
    widget(ttk.Button, btns, text=tr('Nach unten', 'Move down'), command=lambda: move_slot(1)).pack(side=tk.LEFT, padx=(0, 4))
    widget(ttk.Button, btns, text=tr('Entfernen', 'Remove'), command=remove_slot).pack(side=tk.LEFT, padx=(0, 4))
    widget(ttk.Button, btns, text=tr('Alle leeren', 'Clear all'), command=clear_slots).pack(side=tk.LEFT)

    refresh_tree(0)
    append_log(tr('Bereit. Acht Filmprofile sind vorgeladen. Namen bearbeiten oder eigene LUTs hinzufügen und exportieren.', 'Ready. Eight film presets are loaded. Edit names or add your own LUTs, then export.'))
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test":
        target = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path("build/exe_selftest")
        run_self_test(target)
    else:
        if "--english" in sys.argv:
            LANG = "en"
        launch_gui()


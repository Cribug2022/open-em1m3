#!/usr/bin/env python3
"""E-M1 Mark III (E139) Real-Time LUT Display Simulator & Color-Bug Auditor.

Simulates Olympus TruePic IX QSB4 (`QLU40.BIN` / `QLU41.BIN`) rendering on any JPG/PNG
photo using `quasi_camera.render`, with:
  - Instant cached switching across STOCK (0) + Slots 1..8 (mouse wheel, arrows, 0..8 keys)
  - 3 view modes: Single Live-View (with E-M1 III bottom-right HUD badge), Split Before/After
    slider, and 3x3 All-Slots Grid Compare
  - Live Color-Bug Auditor: 3x3 CCM row-sum check (1024/1024/1024), i-Enhance (mode 0) check,
    positive sat_native neon-halo check, neutral gray ramp max-cast meter, and live RGB histogram
  - One-click export of current preview or 3x3 contact sheet
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageTk

# Resolve paths cleanly for both source execution and PyInstaller onefile bundle
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    BUNDLE_ROOT = Path(sys._MEIPASS)
    APP_DIR = Path(sys.executable).resolve().parent
else:
    BUNDLE_ROOT = Path(__file__).resolve().parent.parent
    APP_DIR = BUNDLE_ROOT

for _p in (BUNDLE_ROOT / "scratch" / "om_c_extract", BUNDLE_ROOT / "tools", BUNDLE_ROOT):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import quasi_bank_v4 as qb4  # noqa: E402
import quasi_camera as qc    # noqa: E402
import quasi_lut as ql       # noqa: E402


def make_synthetic_chart(w: int = 720, h: int = 540) -> Image.Image:
    """Built-in fallback test chart (24-patch ColorChecker + 16-step Neutral Gray Ramp)."""
    arr = np.full((h, w, 3), 28, dtype=np.uint8)
    # 16-step neutral gray ramp across bottom
    ramp_h = 110
    for i in range(16):
        v = int(round(i * 255 / 15))
        x0 = int(i * w / 16)
        x1 = int((i + 1) * w / 16)
        arr[h - ramp_h:h - 10, x0:x1] = (v, v, v)
    # 24 classic ColorChecker sRGB patches
    patches = [
        (115, 82, 68), (194, 150, 130), (98, 122, 157), (87, 108, 67), (133, 128, 177), (103, 189, 170),
        (214, 126, 44), (80, 91, 166), (193, 90, 99), (94, 60, 108), (157, 188, 64), (224, 163, 46),
        (56, 61, 150), (70, 148, 73), (175, 54, 60), (231, 199, 31), (187, 86, 149), (8, 133, 161),
        (243, 243, 242), (200, 200, 200), (160, 160, 160), (122, 122, 121), (85, 85, 85), (52, 52, 52),
    ]
    pw, ph = (w - 80) // 6, (h - ramp_h - 70) // 4
    for idx, rgb in enumerate(patches):
        r, c = divmod(idx, 6)
        x0 = 40 + c * pw + 6
        y0 = 30 + r * ph + 6
        arr[y0:y0 + ph - 12, x0:x0 + pw - 12] = rgb
    return Image.fromarray(arr)


def audit_profile(prof: dict) -> dict:
    """Run quantitative TruePic IX color-bug audit on a single QSB4 profile."""
    mat = prof.get("matrix_q10") or [1024, 0, 0, 0, 1024, 0, 0, 0, 1024]
    row_sums = (sum(mat[0:3]), sum(mat[3:6]), sum(mat[6:9]))
    ccm_ok = row_sums == (1024, 1024, 1024)
    modes = prof.get("modes") or []
    ienhance_ok = (7 in modes) and (0 in modes) and (6 in modes)
    sat_n = prof.get("sat_native") or [0] * 12
    sat_max = max(sat_n)
    sat_ok = sat_max <= 100
    curves = prof.get("curves") or {}
    cr, cg, cb = curves.get("r"), curves.get("g"), curves.get("b")
    has_split_curve = bool(
        cr and cg and cb and max(max(abs(a - b) for a, b in zip(cr, cg)), max(abs(a - b) for a, b in zip(cb, cg))) > 20
    )
    k = prof.get("k") or [0] * 6
    double_tone = bool(has_split_curve and any(v != 0 for v in k))

    # 17-step neutral gray ramp cast check
    g = np.linspace(0.0, 1.0, 17)
    gray = np.stack([g, g, g], axis=1)
    eff = ql.effective_recipe(prof)
    out = np.clip(qc.render(gray, eff, validate=False), 0.0, 1.0) * 255.0
    max_gray_cast = float(np.max(out.max(axis=1) - out.min(axis=1)))
    mid_rgb = tuple(round(float(x), 1) for x in out[8])
    hi_rgb = tuple(round(float(x), 1) for x in out[14])

    warnings = []
    if not ccm_ok:
        warnings.append(f"CCM行和偏差 {row_sums} (易偏绿)")
    if not ienhance_ok:
        warnings.append("缺少模式 7 (i-Enhance) 或 6 (Custom)")
    if not sat_ok:
        warnings.append(f"sat_native 过高 (+{sat_max}, 白边易发荧光)")
    if double_tone:
        warnings.append("k 与 curves 同时存在 (可能双重叠乘偏色)")
    if max_gray_cast > 25.0:
        warnings.append(f"灰阶偏色较大 ({max_gray_cast:.1f}/255)")

    return {
        "row_sums": row_sums,
        "ccm_ok": ccm_ok,
        "ienhance_ok": ienhance_ok,
        "sat_max": sat_max,
        "sat_ok": sat_ok,
        "double_tone": double_tone,
        "max_gray_cast": max_gray_cast,
        "mid_rgb": mid_rgb,
        "hi_rgb": hi_rgb,
        "warnings": warnings,
    }


def render_profile_on_image(src_arr_f64: np.ndarray, prof: dict) -> np.ndarray:
    eff = ql.effective_recipe(prof)
    out = np.clip(qc.render(src_arr_f64, eff, validate=False), 0.0, 1.0)
    return np.round(out * 255.0).astype(np.uint8)


def overlay_camera_hud(im: Image.Image, badge_text: str, active: bool) -> Image.Image:
    """Draw simulated E-M1 Mark III bottom-right Live-View LUT badge."""
    out = im.copy()
    draw = ImageDraw.Draw(out)
    w, h = out.size
    bw, bh = 108, 30
    x0, y0 = w - bw - 14, h - bh - 12
    bg = (22, 22, 24) if active else (35, 35, 38)
    border = (229, 169, 60) if active else (100, 100, 105)
    fg = (255, 220, 95) if active else (180, 180, 185)
    draw.rectangle([x0, y0, x0 + bw, y0 + bh], fill=bg, outline=border, width=2)
    draw.text((x0 + 12, y0 + 8), badge_text, fill=fg)
    return out


def build_contact_sheet(stock_im: Image.Image, rendered_list: list[tuple[str, Image.Image]]) -> Image.Image:
    tw, th = 400, 300
    sheet = Image.new("RGB", (tw * 3, th * 3), (18, 18, 20))
    draw = ImageDraw.Draw(sheet)
    items = [(nm, im) for nm, im in rendered_list[:8]] + [("STOCK", stock_im)]
    for idx, (nm, im) in enumerate(items):
        r, c = divmod(idx, 3)
        thumb = im.copy()
        thumb.thumbnail((tw, th))
        ox = c * tw + (tw - thumb.width) // 2
        oy = r * th + (th - thumb.height) // 2
        sheet.paste(thumb, (ox, oy))
        draw.rectangle([c * tw + 6, r * th + 6, c * tw + 130, r * th + 28], fill=(16, 16, 18), outline=(70, 70, 75))
        col = (229, 169, 60) if idx < 8 else (160, 220, 255)
        draw.text((c * tw + 12, r * th + 10), nm, fill=col)
    return sheet


def run_self_test(out_dir: Path, qlu_path: Path, photo_path: Path | None) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    dec = qb4.decode(qlu_path.read_bytes())
    profs = dec["document"]["profiles"]
    src_im = Image.open(photo_path).convert("RGB") if (photo_path and photo_path.exists()) else make_synthetic_chart()
    src_im.thumbnail((640, 480))
    src_arr = np.asarray(src_im, dtype=np.float64) / 255.0

    rendered = []
    all_ok = True
    for i, p in enumerate(profs):
        aud = audit_profile(p)
        ok = len(aud["warnings"]) == 0
        all_ok &= ok
        print(f"Slot {i} [{p['name']:<5s}]: rows={aud['row_sums']} iEnh={aud['ienhance_ok']} "
              f"satMax={aud['sat_max']} grayCast={aud['max_gray_cast']:.1f} warnings={aud['warnings']}")
        out_u8 = render_profile_on_image(src_arr, p)
        rendered.append((p["name"], Image.fromarray(out_u8)))

    sheet = build_contact_sheet(src_im, rendered)
    sheet_p = out_dir / "simulator_selftest_grid.jpg"
    sheet.save(sheet_p, quality=92)
    print(f"SELF-TEST OK: wrote {sheet_p}, all_clean={all_ok}")
    return 0 if all_ok else 1


def launch_gui(init_qlu: Path | None, init_photo: Path | None) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox

    root = tk.Tk()
    root.title("E-M1 Mark III 实时 LUT 显示模拟器 & 色彩体检工具")
    root.geometry("1220x780")
    root.configure(bg="#141416")

    state = {
        "qlu_path": None,
        "photo_path": None,
        "profiles": [],
        "audits": [],
        "stock_im": None,
        "stock_arr": None,
        "cache": {},      # slot_idx (-1=stock, 0..7=LUT) -> PIL.Image
        "cur_idx": 0,     # -1 = STOCK, 0..7 = LUT slot
        "mode": "single", # single | split | grid
        "split_pct": 50,
        "tk_img": None,
        "last_canvas_sz": (0, 0),
        "resize_job": None,
        "closing": False,
    }

    def on_close(*_):
        state["closing"] = True
        if state["resize_job"] is not None:
            try:
                root.after_cancel(state["resize_job"])
            except Exception:
                pass
            state["resize_job"] = None
        try:
            root.quit()
            root.destroy()
        except Exception:
            pass
        os._exit(0)

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.bind("<Escape>", on_close)

    # --- Top Toolbar ---
    top = tk.Frame(root, bg="#1C1C20", height=48)
    top.pack(fill="x", side="top")

    def mk_btn(parent, text, cmd, accent=False):
        return tk.Button(
            parent, text=text, command=cmd,
            bg="#E5A93C" if accent else "#2A2A30",
            fg="#111111" if accent else "#EAEAEF",
            activebackground="#F2BE5C" if accent else "#3A3A42",
            relief="flat", padx=12, pady=5, font=("Microsoft YaHei UI", 9, "bold" if accent else "normal"),
            cursor="hand2",
        )

    status_var = tk.StringVar(value="就绪 — 滚轮 / ← → / 数字键 0~8 实时切换 LUT")

    # --- Main Body ---
    body = tk.Frame(root, bg="#141416")
    body.pack(fill="both", expand=True)

    # Left: Canvas viewport
    left = tk.Frame(body, bg="#0F0F11")
    left.pack(side="left", fill="both", expand=True, padx=10, pady=10)

    canvas = tk.Canvas(left, bg="#0B0B0D", highlightthickness=1, highlightbackground="#2E2E35")
    canvas.pack(fill="both", expand=True)

    split_frame = tk.Frame(left, bg="#141416")
    split_frame.pack(fill="x", pady=(6, 0))
    tk.Label(split_frame, text="分屏对比位置 (左: 原图 STOCK | 右: 当前 LUT):", bg="#141416", fg="#A8A8B2",
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    split_slider = tk.Scale(
        split_frame, from_=5, to=95, orient="horizontal", bg="#141416", fg="#E5A93C",
        troughcolor="#2A2A30", highlightthickness=0, length=320,
    )
    split_slider.set(50)
    split_slider.pack(side="left", padx=8)

    # Right: Inspector & Slot Selector
    right = tk.Frame(body, bg="#1B1B1F", width=330)
    right.pack(side="right", fill="y", padx=(0, 10), pady=10)
    right.pack_propagate(False)

    tk.Label(right, text="胶片槽位 (按键 0~8 / 滚轮切换)", bg="#1B1B1F", fg="#E5A93C",
             font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=12, pady=(12, 6))

    slot_btn_frame = tk.Frame(right, bg="#1B1B1F")
    slot_btn_frame.pack(fill="x", padx=10)
    slot_buttons: list[tk.Button] = []

    tk.Label(right, text="TruePic IX 色彩体检报告", bg="#1B1B1F", fg="#E5A93C",
             font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=12, pady=(14, 4))

    audit_text = tk.Text(
        right, height=11, bg="#121215", fg="#DCDCE4", relief="flat",
        font=("Consolas", 9), wrap="word", padx=8, pady=8,
    )
    audit_text.pack(fill="x", padx=12)

    tk.Label(right, text="实时 RGB 直方图", bg="#1B1B1F", fg="#E5A93C",
             font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=12, pady=(12, 4))
    hist_canvas = tk.Canvas(right, height=130, bg="#101013", highlightthickness=1, highlightbackground="#2E2E35")
    hist_canvas.pack(fill="x", padx=12)

    # Bottom status bar
    tk.Label(root, textvariable=status_var, bg="#1C1C20", fg="#B8B8C2", anchor="w",
             padx=12, pady=4, font=("Microsoft YaHei UI", 9)).pack(fill="x", side="bottom")

    def get_rendered(idx: int) -> Image.Image:
        if idx == -1 or idx >= len(state["profiles"]):
            return state["stock_im"]
        if idx not in state["cache"]:
            u8 = render_profile_on_image(state["stock_arr"], state["profiles"][idx])
            state["cache"][idx] = Image.fromarray(u8)
        return state["cache"][idx]

    def draw_histogram(im: Image.Image):
        hist_canvas.delete("all")
        w = max(hist_canvas.winfo_width(), 290)
        h = max(hist_canvas.winfo_height(), 120)
        arr = np.asarray(im, dtype=np.uint8)
        bins = 64
        colors = ("#FF5A5F", "#4CD964", "#4EA8FF")
        max_h = 1
        hists = []
        for ch in range(3):
            hc, _ = np.histogram(arr[:, :, ch], bins=bins, range=(0, 256))
            hists.append(hc)
            max_h = max(max_h, int(hc.max()))
        for ch, hc in enumerate(hists):
            pts = []
            for i, val in enumerate(hc):
                x = int(i * (w - 8) / (bins - 1)) + 4
                y = h - 6 - int((val / max_h) * (h - 14))
                pts.extend((x, y))
            if len(pts) >= 4:
                hist_canvas.create_line(*pts, fill=colors[ch], width=1.5)

    def refresh_view(*_):
        if state["closing"] or state["stock_im"] is None:
            return
        idx = state["cur_idx"]
        # Highlight active slot button
        for b_idx, btn in enumerate(slot_buttons):
            target_i = b_idx - 1  # button 0 = STOCK (-1), 1..8 = slots 0..7
            is_cur = (target_i == idx)
            btn.configure(
                bg="#E5A93C" if is_cur else "#26262C",
                fg="#111111" if is_cur else "#E0E0E6",
            )

        cw = max(canvas.winfo_width(), 720)
        ch = max(canvas.winfo_height(), 520)

        if state["mode"] == "grid" and state["profiles"]:
            rendered = [(p["name"], get_rendered(i)) for i, p in enumerate(state["profiles"])]
            disp = build_contact_sheet(state["stock_im"], rendered)
            hist_im = get_rendered(idx)
        elif state["mode"] == "split" and idx >= 0 and state["profiles"]:
            lut_im = get_rendered(idx)
            stk = state["stock_im"]
            pct = split_slider.get() / 100.0
            sx = int(stk.width * pct)
            comp = lut_im.copy()
            comp.paste(stk.crop((0, 0, sx, stk.height)), (0, 0))
            d = ImageDraw.Draw(comp)
            d.line([(sx, 0), (sx, stk.height)], fill=(229, 169, 60), width=2)
            d.rectangle([10, 10, 96, 34], fill=(18, 18, 20), outline=(90, 90, 96))
            d.text((18, 15), "STOCK", fill=(200, 220, 255))
            disp = overlay_camera_hud(comp, state["profiles"][idx]["name"], active=True)
            hist_im = lut_im
        else:
            cur_im = get_rendered(idx)
            badge = state["profiles"][idx]["name"] if (0 <= idx < len(state["profiles"])) else "STOCK"
            disp = overlay_camera_hud(cur_im, badge, active=(idx >= 0))
            hist_im = cur_im

        # Fit to canvas keeping aspect ratio
        scale = min((cw - 16) / disp.width, (ch - 16) / disp.height)
        nw, nh = max(1, int(disp.width * scale)), max(1, int(disp.height * scale))
        disp_rs = disp.resize((nw, nh), Image.Resampling.BILINEAR)
        tk_im = ImageTk.PhotoImage(disp_rs)
        state["tk_img"] = tk_im
        canvas.delete("all")
        canvas.create_image(cw // 2, ch // 2, image=tk_im, anchor="center")

        draw_histogram(hist_im)

        # Update audit box
        audit_text.configure(state="normal")
        audit_text.delete("1.0", "end")
        if idx == -1 or idx >= len(state["audits"]):
            audit_text.insert("end", "当前显示：原图 (STOCK)\n\n按数字键 1~8 或滚动鼠标滚轮对比各胶片槽位。")
        else:
            p = state["profiles"][idx]
            a = state["audits"][idx]
            lines = [
                f"槽位 {idx + 1}: {p['name']}",
                f"3x3 CCM 行和: {a['row_sums']} {'[OK]' if a['ccm_ok'] else '[偏绿风险!]'}",
                f"i-Enhance(7): {'支持 [OK]' if a['ienhance_ok'] else '缺失 [BUG!]'}",
                f"sat_native上限: {a['sat_max']:+d} {'[OK]' if a['sat_ok'] else '[高光易发荧光!]'}",
                f"双重叠乘检测: {'正常 [OK]' if not a['double_tone'] else '发现叠乘 [BUG!]'}",
                f"灰阶最大偏色: {a['max_gray_cast']:.1f}/255",
                f"中灰 RGB(128): {a['mid_rgb']}",
                f"高光 RGB(223): {a['hi_rgb']}",
                "",
                "体检结论: " + ("全部正常 ✓" if not a["warnings"] else " | ".join(a["warnings"])),
            ]
            audit_text.insert("end", "\n".join(lines))
        audit_text.configure(state="disabled")

    def rebuild_slot_buttons():
        for w in slot_btn_frame.winfo_children():
            w.destroy()
        slot_buttons.clear()

        def make_sel(target_i):
            def _cb():
                state["cur_idx"] = target_i
                if state["mode"] == "grid":
                    state["mode"] = "single"
                refresh_view()
            return _cb

        b0 = tk.Button(slot_btn_frame, text="0: 原图 STOCK", command=make_sel(-1),
                       relief="flat", pady=4, font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2")
        b0.grid(row=0, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
        slot_buttons.append(b0)
        for i, p in enumerate(state["profiles"]):
            r, c = divmod(i, 2)
            warn = " ⚠" if state["audits"][i]["warnings"] else ""
            b = tk.Button(slot_btn_frame, text=f"{p['name']}{warn}", command=make_sel(i),
                          relief="flat", pady=5, font=("Microsoft YaHei UI", 9), cursor="hand2")
            b.grid(row=r + 1, column=c, sticky="ew", padx=2, pady=2)
            slot_buttons.append(b)
        slot_btn_frame.columnconfigure(0, weight=1)
        slot_btn_frame.columnconfigure(1, weight=1)

    def load_qlu(path: Path):
        try:
            dec = qb4.decode(path.read_bytes())
            profs = dec["document"]["profiles"]
            state["qlu_path"] = path
            state["profiles"] = profs
            state["audits"] = [audit_profile(p) for p in profs]
            state["cache"].clear()
            state["cur_idx"] = 0 if profs else -1
            rebuild_slot_buttons()
            status_var.set(f"已加载 LUT 包: {path.name} ({len(profs)} 槽位, CRC32={dec['crc32']})")
            refresh_view()
        except Exception as e:
            messagebox.showerror("加载 QLU40.BIN 失败", str(e))

    def load_photo(path: Path | None):
        if path and path.exists():
            im = Image.open(path).convert("RGB")
            im.thumbnail((1100, 825))
            state["photo_path"] = path
        else:
            im = make_synthetic_chart()
            state["photo_path"] = None
        state["stock_im"] = im
        state["stock_arr"] = np.asarray(im, dtype=np.float64) / 255.0
        state["cache"].clear()
        refresh_view()

    def on_open_qlu():
        p = filedialog.askopenfilename(title="选择 QLU40.BIN / QLU41.BIN",
                                       filetypes=[("QLU Bank", "*.BIN;*.bin"), ("All", "*.*")])
        if p:
            load_qlu(Path(p))

    def on_open_photo():
        p = filedialog.askopenfilename(title="选择测试照片 (JPG / PNG)",
                                       filetypes=[("Images", "*.jpg;*.jpeg;*.png;*.bmp"), ("All", "*.*")])
        if p:
            load_photo(Path(p))

    def on_export_grid():
        if not state["profiles"] or state["stock_im"] is None:
            return
        p = filedialog.asksaveasfilename(title="保存 9 宫格对比图", defaultextension=".jpg",
                                         initialfile="E139_LUT_9Grid.jpg",
                                         filetypes=[("JPEG", "*.jpg"), ("PNG", "*.png")])
        if p:
            rendered = [(pr["name"], get_rendered(i)) for i, pr in enumerate(state["profiles"])]
            build_contact_sheet(state["stock_im"], rendered).save(p, quality=94)
            status_var.set(f"已保存 9 宫格对比图: {p}")

    def set_mode(m: str):
        state["mode"] = m
        refresh_view()

    mk_btn(top, "打开 QLU40.BIN", on_open_qlu, accent=True).pack(side="left", padx=(10, 4), pady=8)
    mk_btn(top, "打开照片", on_open_photo).pack(side="left", padx=4, pady=8)
    mk_btn(top, "内置色卡", lambda: load_photo(None)).pack(side="left", padx=4, pady=8)
    tk.Frame(top, bg="#383840", width=1).pack(side="left", fill="y", padx=8, pady=8)
    mk_btn(top, "单图取景", lambda: set_mode("single")).pack(side="left", padx=4, pady=8)
    mk_btn(top, "分屏对比", lambda: set_mode("split")).pack(side="left", padx=4, pady=8)
    mk_btn(top, "9 宫格全景", lambda: set_mode("grid")).pack(side="left", padx=4, pady=8)
    mk_btn(top, "导出 9 宫格", on_export_grid).pack(side="right", padx=6, pady=8)
    mk_btn(top, "退出 (Esc)", on_close).pack(side="right", padx=(6, 10), pady=8)

    split_slider.configure(command=refresh_view)

    def on_canvas_configure(ev):
        if state["closing"]:
            return
        sz = (ev.width, ev.height)
        if abs(sz[0] - state["last_canvas_sz"][0]) < 4 and abs(sz[1] - state["last_canvas_sz"][1]) < 4:
            return
        state["last_canvas_sz"] = sz
        if state["resize_job"] is not None:
            try:
                root.after_cancel(state["resize_job"])
            except Exception:
                pass
        state["resize_job"] = root.after(50, refresh_view)

    canvas.bind("<Configure>", on_canvas_configure)

    def step_slot(delta: int):
        n = len(state["profiles"])
        if n == 0:
            return
        # Cycle -1 (STOCK), 0..n-1
        order = [-1] + list(range(n))
        pos = order.index(state["cur_idx"]) if state["cur_idx"] in order else 0
        state["cur_idx"] = order[(pos + delta) % len(order)]
        refresh_view()

    root.bind("<Left>", lambda e: step_slot(-1))
    root.bind("<Right>", lambda e: step_slot(1))
    root.bind("<MouseWheel>", lambda e: step_slot(-1 if e.delta > 0 else 1))
    for k_i in range(9):
        root.bind(str(k_i), lambda e, idx=k_i - 1: (state.__setitem__("cur_idx", idx), refresh_view()))

    # Auto-load photo & QLU40.BIN
    load_photo(init_photo)
    if init_qlu and init_qlu.exists():
        load_qlu(init_qlu)
    else:
        rebuild_slot_buttons()
        refresh_view()

    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="E-M1 Mark III Real-Time LUT Display Simulator")
    ap.add_argument("--qlu", default=None, help="Path to QLU40.BIN / QLU41.BIN")
    ap.add_argument("--photo", default=None, help="Path to test JPG/PNG photo")
    ap.add_argument("--self-test", default=None, help="Headless self-test output directory")
    args = ap.parse_args(argv)

    default_qlus = [
        APP_DIR / "QLU40.BIN",
        Path(r"D:\奥林巴斯_em13_try\QLU40.BIN"),
        BUNDLE_ROOT / "build" / "sd_clean" / "QLU40.BIN",
    ]
    qlu_p = Path(args.qlu) if args.qlu else next((p for p in default_qlus if p.exists()), None)

    default_photos = [
        BUNDLE_ROOT / "tools" / "sample_test_photo.jpg",
        APP_DIR / "sample_test_photo.jpg",
    ]
    photo_p = Path(args.photo) if args.photo else next((p for p in default_photos if p.exists()), None)

    if args.self_test:
        assert qlu_p and qlu_p.exists(), "No QLU40.BIN found for self-test!"
        return run_self_test(Path(args.self_test), qlu_p, photo_p)
    return launch_gui(qlu_p, photo_p)


if __name__ == "__main__":
    raise SystemExit(main())

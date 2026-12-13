#!/usr/bin/env python3
"""Preview Stock-UI Film Profile Renaming (路子 1: 借壳原厂 UI) in om-emu.

Zero Block-0 code changes! Only replaces UTF-16LE label bytes in Block 1 in-place
(strictly <= original character length, null-padded), preserving stock icons (@A0B2@..@A0B4@).
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
import olyfw  # noqa: E402

STOCK = ROOT / "stock" / "OLY_E_139_1600_0000_0000.BIN"
SESSION = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"
OUT_DIR = ROOT / "build" / "preview_stock_ui_skin"

RENAMES = [
    ("Muted", "C.Chr"),
    ("Portrait", "Portra40"),
    ("自定义", "电影感"),
]


def build_block1_skin_patch(out_json: Path) -> int:
    blk1 = olyfw.unpack_blocks(olyfw.read(str(STOCK)))[1]["plain"]
    patches = []
    seen_offs: set[int] = set()
    for old_s, new_s in RENAMES:
        assert len(new_s) <= len(old_s), f"New string {new_s!r} longer than {old_s!r}!"
        old_b = old_s.encode("utf-16le")
        new_b = new_s.encode("utf-16le") + b"\x00\x00" * (len(old_s) - len(new_s))
        assert len(old_b) == len(new_b)
        pos = 0
        while True:
            idx = blk1.find(old_b, pos)
            if idx == -1:
                break
            # Verify null terminator after old_b so we don't hit substrings
            if idx + len(old_b) + 2 <= len(blk1) and blk1[idx + len(old_b):idx + len(old_b) + 2] == b"\x00\x00":
                # Avoid overlap with icon-prefixed entries already added
                if not any(o <= idx < o + 64 for o in seen_offs):
                    seen_offs.add(idx)
                    patches.append({
                        "block": 1,
                        "offset": idx,
                        "old": base64.b64encode(old_b).decode("ascii"),
                        "new": base64.b64encode(new_b).decode("ascii"),
                        "label": f"{old_s} -> {new_s}",
                    })
            pos = idx + 2

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps({"patches": patches}, indent=2, ensure_ascii=False), encoding="utf-8")
    return len(patches)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    patch_json = OUT_DIR / "stock_ui_skin.patch.json"
    n = build_block1_skin_patch(patch_json)
    print(f"Generated Block-1-ONLY skin patch: {n} string replacements (0 bytes changed in Block 0!)")

    # Boot E139 in Simplified Chinese, open MENU -> Shooting Menu 1 -> Picture Mode -> select 富士CC -> return to SCP!
    script_lines = [
        "wait:3000",
        "menu:down", "wait:150", "menu:up", "wait:600",
        "right:down", "wait:120", "right:up", "wait:300",
        "down:down", "wait:120", "down:up", "wait:300",
        "ok:down", "wait:150", "ok:up", "wait:500",
        # Highlight 富士CC (Muted) in Picture Mode list
        "down:down", "wait:120", "down:up", "wait:400",
        "shot:preview_01_picmode_menu.png",
        # Confirm C.Chr (Muted) and half-press S1 to exit menu cleanly -> open SCP!
        "ok:down", "wait:150", "ok:up", "wait:400",
        "s1:down", "wait:150", "s1:up", "wait:600",
        "ok:down", "wait:150", "ok:up", "wait:600",
        "shot:preview_02_scp_active.png",
    ]

    sc = OUT_DIR / "session.txt"
    sc.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
    cmd = [
        "node", str(SESSION),
        "--model", "E139",
        "--lang", "zh-CN",
        "--no-card",
        "--patch", str(patch_json),
        "--out", str(OUT_DIR),
        "--script", str(sc),
    ]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    (OUT_DIR / "run.log").write_text(r.stdout + "\n" + r.stderr, encoding="utf-8")
    print(f"om-emu exit={r.returncode}")
    if r.returncode != 0:
        print(r.stderr[-1000:])
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main())

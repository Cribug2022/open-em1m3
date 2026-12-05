#!/usr/bin/env python3
"""Render (and optionally probe for) the om-emu LUT-UI regression script.

Why this exists
---------------
The NOVA stubs are packed contiguously by CaveAllocator inside fixed regions, so
inserting one instruction shifts every stub after it.  The old hand-written script
hard-coded the stub addresses; after a layout change it `call:`-ed into the middle
of an instruction and the emulator reported

    CallFault: fault 3 at pc 0x00008940

which looks exactly like a firmware crash but is really a stale script.  This tool
renders the script from `<output>.symbols.json`, so the harness follows the layout.

It also fixes the second hard-coded address.  QSC4 lives at

    0xa1cbc740 + (MOVHU(0xa21c7136) - 1) * 16

so its address moves between runs depending on what the SD-card loader allocated.
The emulator's `read:` token only accepts a numeric address, so instead of guessing
we ask the stock getter 0x60801c78 for it (`a0 = QSC4`) in a short probe session and
substitute the real value.  `--probe` does that automatically.

Usage
-----
    # render with a call-based QSC4 access (no memory pokes; state via screenshots)
    python tools/nova_sweep.py build/X.symbols.json

    # probe QSC4 for real, then render with literal reads of the state byte
    python tools/nova_sweep.py build/X.symbols.json --probe --patch build/X.om_emu_patch.json
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SESSION = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"

# Stock addresses the script needs that are not build outputs.
QSC4_GETTER = 0x60801C78
QSC4_ALLOCATOR = 0x61640599     # what stock calls on the first LUT-key press: QSC4 + SD bank
KEY_STOP = 0x613A0467           # task-switch tail the LUT-key handlers JMP back to


def probe_qsc4(patch: str, card: str | None, model: str = "E139") -> int:
    """Boot, allocate QSC4 the way stock does, and return a0 from the stock getter."""
    out = ROOT / "build" / "_probe_qsc4"
    cmd = ["node", str(SESSION), "--model", model, "--patch", patch, "--out", str(out),
           "wait:3000", f"call:0x{QSC4_ALLOCATOR:08x}:limit=30000000",
           f"call:0x{QSC4_GETTER:08x}"]
    if card:
        cmd += ["--card", card]
    print(f"[probe] {' '.join(cmd[:2])} ... (booting)")
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    a0 = None
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if str(d.get("token", "")).startswith(f"call:0x{QSC4_GETTER:08x}"):
            got = (d.get("regs") or {}).get("a0")
            if isinstance(got, str):
                got = int(got, 0)
            a0 = got
    if a0 in (None, 0):
        raise SystemExit(
            "probe failed: the stock getter 0x%08x did not return a QSC4 pointer "
            "(no SD LUT bank loaded?). Run without --probe to use the call-based script.\n%s"
            % (QSC4_GETTER, r.stderr[-2000:])
        )
    print(f"[probe] QSC4 = 0x{a0:08x}")
    return a0


def render(sym: dict, qsc4: int | None = None, with_dumps: bool = False) -> str:
    """Return the om-emu session script for one build.

    qsc4 is the concrete QSC4 address for literal `read:` steps, or None to fall back
    to `call:0x60801c78` (the registers of that step are printed in the run log).
    with_dumps adds a dump of the whole OSD1 card band after every state change, which
    is what tools/nova_verify.py pixel-checks.
    """

    def va(name: str) -> str:
        if name not in sym:
            raise SystemExit(
                f"symbol {name!r} missing from the symbol table "
                f"(have: {', '.join(sorted(k for k, v in sym.items() if isinstance(v, int)))})"
            )
        return f"0x{int(sym[name]):08x}"

    tk, tku, s9 = va("toggle_key"), va("toggle_key_up"), va("step9")
    key_stop = f"0x{KEY_STOP:08x}"
    step_frame = "frame=0xc0/12"

    if qsc4 is None:
        state = [f"call:0x{QSC4_GETTER:08x}                       # a0 = QSC4 (registers in this step's record)"]
    else:
        state = [f"read:0x{qsc4:08x}:32                        # QSC4 header incl. state byte (28,a0)"]

    # Optional pixel evidence: the card occupies rows CARD_Y..CARD_Y+CARD_H of each OSD1
    # buffer, which is one contiguous span (uniform stride), so a single dump captures it.
    card = sym.get("card") or {}
    band = None
    if with_dumps and card.get("buf_a"):
        stride, y = int(card["stride"]), int(card["y"])
        band = (int(card["buf_a"]) + y * stride, int(card["buf_b"]) + y * stride, int(card["h"]) * stride)
    n_snap = [0]

    def snap(tag: str) -> list[str]:
        # Sample the *steady state*: let the display flip at least once first.  A card
        # drawn into one OSD1 buffer is invisible until the plane that is actually
        # being scanned out has been re-composited, so sampling before a flip measures
        # a transient (and would report a perfectly healthy card as "missing").
        # 800 rather than 400 ms: the look stepper now only raises a dirty flag and lets
        # va_osd1_flip re-composite on the next frame (a fast dial spin must cost ONE
        # repaint, not one per step).  At the emulator's ~4 flips/s a 400 ms window can
        # still land before that frame and dump the previous look.
        out = ["wait:800"] if with_dumps else []
        out.extend(state)
        if band:
            n_snap[0] += 1
            for suffix, base in (("a", band[0]), ("b", band[1])):
                out.append(f"dump:0x{base:08x}:{band[2]}:card{n_snap[0]:02d}_{tag}_{suffix}.bin")
        return out

    L: list[str] = []
    A = L.append
    A("# NOVA LUT UI regression sweep (om-emu scripted session) -- GENERATED FILE")
    A("#")
    A("# Produced by tools/nova_sweep.py from the build's symbol table.  Do not edit by")
    A("# hand: stub addresses move whenever the CaveAllocator layout changes, and a stale")
    A("# address makes the emulator jump into the middle of an instruction (CallFault")
    A("# fault 3), which is indistinguishable from a firmware crash.")
    A("#")
    A(f"# symbols: toggle_key={tk} toggle_key_up={tku} step9={s9}")
    A(f"# QSC4: {'literal 0x%08x (probed)' % qsc4 if qsc4 else 'via the stock getter 0x%08x' % QSC4_GETTER}")
    A("#")
    A("# The LUT key has no emulator key name (it is camera function code 0xCCF, which the")
    A("# user assigns to a button in the menu), so the LUT key Down / Up / dial-step paths")
    A("# are entered through the real stubs with call:, and every *other* key is driven as")
    A("# a real UI_IN event so the exit paths in va_s1_pass are exercised for real.")
    A("")
    A("wait:3000")
    A(f"call:0x{QSC4_ALLOCATOR:08x}:limit=30000000        # allocate QSC4 + load SD QLU40.BIN (what stock does on 1st LUT press)")
    A("shot:s00_boot.png")
    A("")
    A("# --- open the LUT Switcher Card -------------------------------------------")
    A(f"call:{tk}:frame=0/0,stop={key_stop}")
    L.extend(snap("open"))
    A("shot:s01_open.png")
    A(f"call:{tku}:frame=0/0,stop={key_stop}   # key Up")
    L.extend(snap("keyup"))
    A("")
    A("# --- step the 9-state cycle (OFF -> 1 .. 8 -> OFF) -------------------------")
    A(f"call:{s9}:{step_frame},d0=1")
    L.extend(snap("slot1"))
    A("shot:s02_slot1.png")
    for _ in range(3):
        A(f"call:{s9}:{step_frame},d0=1")
    L.extend(snap("slot4"))
    A("shot:s03_slot4.png")
    A(f"call:{s9}:{step_frame},d0=0xffffffff")
    L.extend(snap("back3"))
    A("shot:s04_back3.png")
    A("")
    A("# --- every step must repaint the card; capture each one --------------------")
    for i in range(1, 10):
        A(f"call:{s9}:{step_frame},d0=1")
        A(f"shot:s04_step{i:02d}.png")
        L.extend(snap(f"cyc{i}"))
    A("")
    A("# --- real key events while the card is open --------------------------------")
    for key, shot in [("left", "s05_left.png"), ("right", "s06_right.png"), ("info", "s07_info.png")]:
        A("wait:400")
        A(key)
        A(f"shot:{shot}")
        L.extend(snap(key))
    A("wait:400")
    A("up")
    A("down")
    A("shot:s08_updown.png")
    A("")
    A("# --- S1 half press: confirm + clear card + pass through to AF --------------")
    A("s1")
    A("shot:s09_s1.png")
    L.extend(snap("s1"))
    A("wait:400")
    A("")
    for title, key, shot in [
        ("reopen, then OK: confirm + clear + swallow", "ok", "s11_ok.png"),
        ("reopen, then MENU: clear card + pass through", "menu", "s12_menu.png"),
        ("reopen, then PLAY", "play", "s13_play.png"),
        ("reopen, then mode dial", "switch:mode_dial+1", "s14_modedial.png"),
        ("reopen, then full shutter", "s2", "s15_s2.png"),
    ]:
        A(f"# --- {title} " + "-" * max(0, 62 - len(title)))
        A(f"call:{tk}:frame=0/0,stop={key_stop}")
        A(f"call:{tku}:frame=0/0,stop={key_stop}")
        if shot == "s11_ok.png":
            A("shot:s10_reopen.png")
        A(key)
        A(f"shot:{shot}")
        L.extend(snap(shot.split("_", 1)[1].rsplit(".", 1)[0]))
        A("wait:600")
        if key in ("menu", "play"):
            A(key)
            A("wait:600")
    A("")
    A("# --- rapid double press: two full press/release cycles = open, then close ---")
    A(f"call:{tk}:frame=0/0,stop={key_stop}")
    A(f"call:{tku}:frame=0/0,stop={key_stop}")
    A(f"call:{tk}:frame=0/0,stop={key_stop}")
    A(f"call:{tku}:frame=0/0,stop={key_stop}")
    L.extend(snap("double"))
    A("shot:s16_double.png")
    A("wait:1000")
    A("")
    A("# --- reopen, then dials while the card is on screen ------------------------")
    A(f"call:{tk}:frame=0/0,stop={key_stop}")
    A(f"call:{tku}:frame=0/0,stop={key_stop}")
    A("wait:400")
    A("main_dial:+1")
    A("main_dial:+1")
    A("sub_dial:-1")
    A("shot:s17_dials.png")
    L.extend(snap("dials"))
    A("wait:600")
    A("")
    A("# --- final state -----------------------------------------------------------")
    A("shot:s18_final.png")
    return "\n".join(L) + "\n"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("symbols", help="<output>.symbols.json emitted by build_custom_e139.py")
    ap.add_argument("-o", "--out", help="output script path (default: <symbols>.sweep.txt)")
    ap.add_argument("--probe", action="store_true",
                    help="boot once to resolve the real QSC4 address (needs --patch)")
    ap.add_argument("--patch", help="om-emu overlay used for --probe")
    ap.add_argument("--card", help="SD card image used for --probe (QLU40.BIN bank)")
    ap.add_argument("--dumps", action="store_true",
                    help="also dump the OSD1 card band after every state change (pixel evidence)")
    ap.add_argument("--model", default="E139")
    args = ap.parse_args(argv)

    src = Path(args.symbols)
    sym = json.loads(src.read_text(encoding="utf-8"))

    qsc4 = None
    if args.probe:
        if not args.patch:
            raise SystemExit("--probe needs --patch (the overlay of the build being tested)")
        qsc4 = probe_qsc4(args.patch, args.card, args.model)

    text = render(sym, qsc4, with_dumps=args.dumps)
    dst = Path(args.out) if args.out else src.with_suffix(".sweep.txt")
    dst.write_text(text, encoding="utf-8")
    steps = sum(1 for line in text.splitlines() if line and not line.lstrip().startswith("#"))
    print(f"wrote {dst} ({steps} steps, {len(text.splitlines())} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

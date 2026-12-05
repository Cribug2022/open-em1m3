#!/usr/bin/env python3
"""One-command verification of the NOVA LUT UI in om-emu.

Does four things and prints one verdict:

  1. STATE   -- renders the regression script from the build's symbol table
                (tools/nova_sweep.py) and probes the real QSC4 address, so nothing
                is hard-coded and no `read:` address is guessed.
  2. CRASH   -- runs the script.  Any step failure, fault, or non-empty error list
                fails the run.  This is the "闪退" criterion.
  3. RENDER  -- dumps the OSD1 card band after every state change and checks that
                the card is actually painted, and byte-identical to a recorded
                baseline for the states the baseline covers.
  4. OPT     -- reports the per-call instruction cost of the card draw so a
                performance regression is visible.

Usage
-----
    python tools/nova_verify.py --symbols build/X.symbols.json \
                                --patch build/X.om_emu_patch.json \
                                --baseline build/card_baseline
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import nova_sweep  # noqa: E402

SESSION = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"

# Snapshot tags taken while the card must be on screen (open, stepper cycle, D-pad).
# Tags whose key press confirms / exits the card are checked the other way round.
EXIT_TAGS = {"s1", "ok", "menu", "play", "modedial", "s2", "double"}
# Baseline states: snapshot tag -> dump prefix in build/card_baseline.  Only the two
# states a baseline was captured for are compared byte for byte; every other state is
# checked structurally (painted / cleared), which is what the 闪退 criterion needs.
# `s2` has its own baseline on disk but is NOT compared: that tag is taken after the
# full shutter press, i.e. a state where the card must be gone (see EXIT_TAGS).
BASELINE = {"open": "base_off", "slot1": "base_s1"}


def run_session(script: Path, patch: str, out_dir: Path, card: str | None,
                no_card: bool = False) -> tuple[int, str]:
    cmd = ["node", str(SESSION), "--model", "E139", "--patch", patch,
           "--strict", "on", "--out", str(out_dir), "--script", str(script)]
    if card:
        cmd += ["--card", card]
    if no_card:
        cmd += ["--no-card"]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    return r.returncode, r.stdout + "\n" + r.stderr


def parse_records(text: str) -> list[dict]:
    recs = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            recs.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return recs


def card_pixels(buf: bytes, x: int, y: int, w: int, h: int, stride: int) -> bytes:
    """Extract the card rectangle from a strided OSD1 buffer (or buffer band)."""
    out = bytearray()
    for r in range(h):
        o = (y + r) * stride + x
        out += buf[o: o + w]
    return bytes(out)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbols", required=True)
    ap.add_argument("--patch", required=True)
    ap.add_argument("--baseline", default=str(ROOT / "build" / "card_baseline"))
    ap.add_argument("--card", default=None, help="SD card image holding QLU40.BIN (optional)")
    ap.add_argument("--no-card", action="store_true", help="start with an empty card slot")
    ap.add_argument("--out", default=str(ROOT / "build" / "nova_verify"))
    ap.add_argument("--skip-run", action="store_true", help="re-check the last run's dumps")
    args = ap.parse_args(argv)

    sym_path = Path(args.symbols)
    sym = json.loads(sym_path.read_text(encoding="utf-8"))
    card = sym["card"]
    x, y, w, h, stride = (int(card["x"]), int(card["y"]), int(card["w"]),
                          int(card["h"]), int(card["stride"]))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    patch = args.patch if "#" in args.patch else args.patch + "#custom_e139"

    verdicts: list[tuple[str, bool, str]] = []

    # ---- 1. STATE: probe QSC4, render the script -----------------------------
    qsc4 = nova_sweep.probe_qsc4(patch, args.card)
    script = out_dir / "sweep.txt"
    script.write_text(nova_sweep.render(sym, qsc4, with_dumps=True), encoding="utf-8")
    steps = sum(1 for ln in script.read_text(encoding="utf-8").splitlines()
                if ln and not ln.lstrip().startswith("#"))
    print(f"[1/4] state   : QSC4=0x{qsc4:08x}, {steps} steps -> {script}")

    # ---- 2. CRASH: run it ----------------------------------------------------
    if args.skip_run:
        text = (out_dir / "run.log").read_text(encoding="utf-8", errors="replace")
        rc = 0
    else:
        rc, text = run_session(script, patch, out_dir, args.card, args.no_card)
        (out_dir / "run.log").write_text(text, encoding="utf-8")
    recs = parse_records(text)
    summary = next((r for r in recs if r.get("summary")), {})
    failed_steps = [r for r in recs if r.get("ok") is False and "step" in r]
    errors = summary.get("errors") or []
    crash_ok = rc == 0 and bool(summary.get("ok")) and not failed_steps and not errors
    detail = (f"{summary.get('steps', '?')} steps, {len(failed_steps)} failed, "
              f"{len(errors)} error(s), failed={summary.get('failed')}")
    verdicts.append(("CRASH (no 闪退 / fault)", crash_ok, detail))
    print(f"[2/4] crash   : {'PASS' if crash_ok else 'FAIL'}  {detail}")

    # ---- 3. RENDER: card present, and identical to the baseline ---------------
    bands: dict[str, tuple[bytes, bytes]] = {}
    for p in sorted(out_dir.glob("card*_a.bin")):
        tag = p.stem.split("_", 1)[1].rsplit("_", 1)[0]
        b = out_dir / p.name.replace("_a.bin", "_b.bin")
        if b.exists():
            bands[tag] = (p.read_bytes(), b.read_bytes())

    base_dir = Path(args.baseline)
    base_nonff = None
    base_cards: dict[str, bytes] = {}
    if base_dir.is_dir():
        for tag, prefix in BASELINE.items():
            f = base_dir / f"{prefix}_a.bin"
            if f.exists():
                d = f.read_bytes()
                base_cards[tag] = card_pixels(d, x, y, w, h, stride)
                if base_nonff is None:
                    base_nonff = sum(1 for v in base_cards[tag] if v != 0x1F)
    if base_nonff is None:
        base_nonff = 40304      # measured on the pre-optimisation build

    render_rows = []
    render_ok = True
    for tag, (a, b) in bands.items():
        ca, cb = card_pixels(a, x, 0, w, h, stride), card_pixels(b, x, 0, w, h, stride)
        nonff = sum(1 for v in ca if v != 0x1F)
        if tag in base_cards:
            same = ca == base_cards[tag]
            render_ok &= same
            render_rows.append((tag, nonff, "baseline-identical" if same else "DIFFERS from baseline"))
        elif tag in EXIT_TAGS:
            # Confirm / exit keys must clear our card.  Stock OSD content may then
            # occupy part of the same area, so this is "clearly not our card", not "all 0x1F".
            gone = nonff < base_nonff * 3 // 5
            render_ok &= gone
            render_rows.append((tag, nonff, "cleared" if gone else "*** still painted ***"))
        else:
            painted = nonff >= base_nonff * 9 // 10
            render_ok &= painted
            render_rows.append((tag, nonff, "painted" if painted else "*** CARD MISSING ***"))

    for tag, nonff, note in render_rows:
        print(f"      render {tag:<10} nonFF={nonff:<6} {note}")
    verdicts.append(("RENDER (card painted / identical)", render_ok,
                     f"{len(render_rows)} states, baseline nonFF={base_nonff}"))

    # ---- 4. OPT: per-call cost of a full card draw ---------------------------
    costs = []
    for r in recs:
        tok = str(r.get("token", ""))
        if tok.startswith("call:0x") and r.get("steps"):
            costs.append((tok.split(":")[1], int(r["steps"])))
    tail = ", ".join(f"{va}={n}" for va, n in costs[-4:]) if costs else "n/a"
    verdicts.append(("OPT (card draw cost)", True, tail))

    print()
    print("=" * 68)
    all_ok = True
    for name, ok, detail in verdicts:
        all_ok &= ok
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<34} {detail}")
    print("=" * 68)
    print("VERDICT:", "ALL CHECKS PASSED" if all_ok else "FAILURES PRESENT")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

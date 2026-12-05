#!/usr/bin/env python3
"""Rebuild the VA-addressable patched runtime image from stock + an om-emu patch overlay.

The builder writes three different artefacts and they are NOT interchangeable:

  build/E1399999_NOVA.BIN              the repacked 6-block firmware (flash image)
  build/E1399999_NOVA.main.bin         modcore.rebuild_main() output = the *plain* main block
                                       (a different layout from the runtime image!)
  build/E1399999_NOVA.om_emu_patch.json  format-1 overlay: [blk, "0xVA", hex] edits

Only the overlay is indexed by run-time virtual address, so it is the only artefact
that can be used to audit "what does the CPU see at VA 0x........". This module
materialises that view so audits are reproducible and layout mistakes are impossible.

Usage:
  python tools/nova_image.py dump 0x607f1db0 64
  python tools/nova_image.py regions
  python tools/nova_image.py write build/nova_patched.img
"""
import json
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
sys.path.insert(0, str(ROOT / "scratch" / "om_c_extract"))

import olyfw  # noqa: E402
import modcore  # noqa: E402

BASE = modcore.BASE
STOCK = ROOT / "stock" / "OLY_E_139_1600_0000_0000.BIN"
OVERLAY = ROOT / "build" / "E1399999_NOVA.om_emu_patch.json"

# Fallback region table, used only when no symbol table is available.  Prefer
# `--symbols build/X.symbols.json` (or the auto-detected sibling of --overlay): a static
# table rots silently the moment a stub changes size, and an out-of-date audit is worse
# than none.  The symbol table carries the allocator's real (name, VA, length, cave).
NOVA_REGIONS = [
    # (name, va, length, must_be_free_in_stock)
    ("bank3.cave",        0x607F1B00, 0x500, True),   # whole Bank 3 cave 0x607f1b00..0x607f2000
    ("bank3.hrst_hide",   0x607F1B00, 0x014, True),
    ("bank3.dpad",        0x607F1B14, 0x06A, True),
    ("bank3.hset",        0x607F1B80, 0x051, True),
    ("bank3.hrst",        0x607F1BD4, 0x028, True),
    ("bank3.toggle_key",  0x607F1BFC, 0x0E7, True),
    ("bank3.toggle_up",   0x607F1CE4, 0x024, True),
    ("bank3.step9",       0x607F1D08, 0x0BC, True),
    ("bank3.nova_pal",    0x607F1DC4, 0x086, True),   # only present with --nova-ui
    ("bank1.s1_pass",     0x60247380, 0x140, True),
    ("bank1.card",        0x60247500, 0x1A2C, True),  # 6700-byte payload, ends 0x60248f2c
    ("bank1.osd1_flip",   0x60248F2C, 0x0C0, True),
    ("bank1.cave",        0x60247500, 0x2B00, True),  # whole Bank 1 cave 0x60247500..0x6024a000
    ("quasi.ui_cave",     0x613A0388, 0x358, True),
    ("quasi.code_cave",   0x613A06E0, 0x100, True),
]

# Fixed hook sites patched outside the caves (address, byte length, label).
HOOK_SITES = [
    (0x613A03D6, 6, "hook.dpad"),
    (0x613A03F5, 7, "hook.toggle_key"),
    (0x613A042D, 7, "hook.toggle_up"),
    (0x613A0470, 7, "hook.step9"),
    (0x600467F3, 5, "hook.s1_pass"),
    (0x601A9A24, 5, "hook.osd1_flip"),
    (0x60046584, 5, "hook.loader_bank1"),
    (0x61640752, 2, "hook.hud_w_tft"),
    (0x6164075D, 2, "hook.hud_w_evf"),
    (0x61640767, 10, "hook.hud_set"),
    (0x61640796, 3, "hook.hud_str"),
    (0x616407E5, 10, "hook.hud_rst"),
]


def regions_from_symbols(sym):
    """Build the audit table from a build's symbol table (authoritative placement).

    Returns (allocations, hooks).  Hooks are patch *sites* inside stock code (and, for the
    quasi-LUT UI, inside its own cave), so they are reported but never overlap-checked
    against the allocations: a 5-byte hook landing inside a cave is the design, not a bug.
    """
    allocs = []
    for cave, (start, end, _free) in (sym.get("caves") or {}).items():
        allocs.append((f"{cave}.cave", int(start), int(end) - int(start), True))
    for p in sym.get("placed") or []:
        allocs.append((f"{p['cave']}.{p['name']}", int(p["va"]), int(p["len"]), True))
    # The quasi-LUT UI cave lives in Block 0's own free space, not in a NOVA cave.
    allocs += [("quasi.ui_cave", 0x613A0388, 0x358, True),
               ("quasi.code_cave", 0x613A06E0, 0x100, True)]
    hooks = [(name, va, ln, False) for va, ln, name in HOOK_SITES]
    return allocs, hooks


# Regions that merely declare a whole cave; they intentionally contain the leaf regions
# above and are therefore excluded from the pairwise overlap check.  Every derived row
# whose name ends in ".cave" is such a container.
def is_container(name):
    return name in ("bank3.cave", "bank1.cave") or name.endswith(".cave")


def load_stock_image():
    blocks = olyfw.unpack_blocks(olyfw.read(str(STOCK)))
    return bytearray(modcore.runtime_image(blocks[0]["plain"]))


def load_overlay(path=OVERLAY):
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    if d.get("format") != 1:
        raise SystemExit(f"unexpected overlay format {d.get('format')!r}")
    edits = []
    for mod in d["mods"]:
        for blk, va, hexs in mod["edits"]:
            edits.append((int(blk), int(va, 16), bytes.fromhex(hexs), mod["id"]))
    return d, edits


def patched_image(path=OVERLAY):
    """Return (stock_img, patched_img, edits)."""
    stock = load_stock_image()
    img = bytearray(stock)
    _, edits = load_overlay(path)
    for blk, va, data, _mid in edits:
        if blk != 0:
            continue                      # block 0 only: the run-time image
        off = va - BASE
        if not (0 <= off and off + len(data) <= len(img)):
            raise SystemExit(f"edit out of range: 0x{va:08x} +{len(data)}")
        img[off:off + len(data)] = data
    return stock, img, edits


def main(argv):
    overlay = OVERLAY
    symbols = None
    while argv and argv[0] in ("--overlay", "--symbols"):
        if argv[0] == "--overlay":
            overlay = Path(argv[1])
        else:
            symbols = Path(argv[1])
        argv = argv[2:]
    # Auto-detect the symbol table written next to the overlay: it is the authoritative
    # placement record, so the audit never depends on a hand-maintained table.
    if symbols is None:
        cand = Path(overlay).with_name(Path(overlay).name.replace(".om_emu_patch.json", ".symbols.json"))
        if cand.exists():
            symbols = cand
    if symbols is not None:
        allocs, hooks = regions_from_symbols(json.loads(Path(symbols).read_text(encoding="utf-8")))
        rows = allocs + hooks
    else:
        rows, hooks = NOVA_REGIONS, []
    cmd = argv[0] if argv else "regions"
    stock, img, edits = patched_image(overlay)
    if cmd == "dump":
        va = int(argv[1], 16)
        n = int(argv[2], 0) if len(argv) > 2 else 64
        off = va - BASE
        blob = img[off:off + n]
        for i in range(0, len(blob), 16):
            print(f"0x{va + i:08x}  " + " ".join(f"{b:02x}" for b in blob[i:i + 16]))
    elif cmd == "write":
        Path(argv[1]).write_bytes(bytes(img))
        print(f"wrote {argv[1]} ({len(img)} bytes, base 0x{BASE:08x})")
    else:
        print(f"base 0x{BASE:08x}  image {len(img)} bytes  edits(block0) "
              f"{sum(1 for e in edits if e[0] == 0)}")
        print(f"audit table from {symbols if symbols is not None else 'the static fallback table'}")
        print(f"{'region':24} {'va':>10} {'len':>6} {'stock_nonFF':>12} {'changed':>8}")
        bad = 0
        for name, va, ln, must_free in rows:
            off = va - BASE
            s = stock[off:off + ln]
            p = img[off:off + ln]
            non_ff = sum(1 for b in s if b != 0xFF)
            changed = sum(1 for a, b in zip(s, p) if a != b)
            flag = ""
            if must_free and non_ff:
                flag = "  <-- STOCK NOT FREE"
                bad += 1
            print(f"{name:24} 0x{va:08x} {ln:6x} {non_ff:12d} {changed:8d}{flag}")
        # overlap check between the declared leaf regions (container entries excluded)
        # Overlap is checked among allocations only: a hook is a patch point, not a block.
        rs = sorted((va, va + ln, n) for n, va, ln, _ in allocs if not is_container(n))
        for (a0, a1, an), (b0, b1, bn) in zip(rs, rs[1:]):
            if b0 < a1:
                print(f"OVERLAP: {an} and {bn}")
                bad += 1
        print("OK" if not bad else f"{bad} PROBLEM(S)")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

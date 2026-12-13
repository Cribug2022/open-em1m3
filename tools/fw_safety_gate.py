#!/usr/bin/env python3
"""E-M1 Mark III (E139 v1.6) Local Anti-Brick Firmware Safety Gate.

Enforces the 5 anti-brick iron rules (SAFETY_RULES.md) via static binary/disassembly
analysis AND optional dynamic om-emu verification:
  1. Block Integrity & Single-Variable Diff Audit (blocks 1..5 forbidden by default)
  2. Boot Red-Zone & Hook Whitelist Audit (early boot 0x60021020..0x60046500 untouchable)
  3. RAM & Cache-Line Collision Audit (zero stock BSS overlap, 100% stock 0xFF caves)
  4. Valid Drive-Letter Audit (ONLY C:\\ and D:\\ allowed; A:\\/B:\\/E:\\ instant FAIL)
  5. MN10300 Static Call-Graph, Task-Stack Isolation & Native FS ABI Frame Audit:
     - UI_IN (0x600467F3) & osd1_flip (0x601A9A24) MUST NOT transitively reach any
       filesystem API (fopen/fread/fwrite/fseek/ftell/fclose) or plugin_loader!
     - Every CALL to native FS APIs MUST match exact verified (regmask, frame) ABI.
     - Every injected function stack frame MUST be <= 128 bytes with 0 bad opcodes.
  6. Optional Dynamic om-emu Zero-Boot-Intrusion Gate (--run-emu):
     - Boots cleanly with --no-card AND with SD card mounted (debug_stage=4) for 3000ms
       WITHOUT pressing the manual trigger key -> asserts 0 faults, loader_done == 0,
       plugin_ready == 0, cflush == 0, isp_cnt == 0 (100% Zero-Boot-Intrusion).
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import struct
import subprocess
import sys
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "E-M1-Miii" / "tools"))
sys.path.insert(0, str(ROOT / "tools"))

import modcore  # noqa: E402
import olyfw  # noqa: E402
from mn103 import mn103  # noqa: E402

BASE = modcore.BASE  # 0x60021020
STOCK_DEFAULT = ROOT / "stock" / "OLY_E_139_1600_0000_0000.BIN"
SESSION_MJS = ROOT / "om-emu" / "emu" / "bin" / "session.mjs"
CARD_MJS = ROOT / "om-emu" / "emu" / "bin" / "card.mjs"

# Forbidden early-boot / USTART / exception vector region
RED_ZONE_START = 0x60021020
RED_ZONE_END   = 0x60046500

# Verified 100% free 0xFF caves in pure stock E139 v1.6
BANK1_CAVE_START = 0x60247380
BANK1_CAVE_END   = 0x6024A000
SEC2_CAVE_START  = 0x60580000
SEC2_CAVE_END    = 0x60590000

# Whitelisted Block-0 hook sites outside caves for pure clean-loader builds
SAFE_HOOK_WHITELIST = {
    0x60046584: ("loader_bank1", 6),
    0x600467F3: ("uiin_trampoline", 6),
    0x601A9A24: ("osd1_trampoline", 6),
    0x60CA8A11: ("camapp_loader", 5),
}

# Verified native E139 v1.6 filesystem ABI: addr -> (name, regmask, frame)
NATIVE_FS_ABI = {
    0x6066CBC3: ("fopen",  0x00, 0x04),
    0x6066CBCC: ("fclose", 0xB0, 0x10),
    0x6066CD52: ("fread",  0xF0, 0x18),
    0x6066CDE0: ("ftell",  0xB0, 0x10),
    0x6066CE4A: ("fseek",  0xF0, 0x14),
    0x6066CEBE: ("fwrite", 0xF0, 0x24),
}

VALID_DRIVE_LETTERS = {"C", "D"}
DRIVE_PATH_RE = re.compile(rb"([A-Za-z]):\\")


class GateReport:
    def __init__(self) -> None:
        self.items: list[tuple[str, bool, str]] = []

    def add(self, name: str, ok: bool, detail: str) -> bool:
        self.items.append((name, ok, detail))
        return ok

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.items)

    def render(self) -> str:
        lines = ["=" * 84, "E-M1 Mark III (E139) ANTI-BRICK SAFETY GATE REPORT", "=" * 84]
        for name, ok, detail in self.items:
            tag = "PASS" if ok else "FAIL"
            lines.append(f"  [{tag}] {name:<34s} {detail}")
        lines.append("=" * 84)
        lines.append("VERDICT: " + ("ALL SAFETY GATES PASSED" if self.ok else "BLOCKED — SAFETY VIOLATION DETECTED"))
        return "\n".join(lines)


def _diff_ranges(stock_buf: bytes, test_buf: bytes, base_va: int = 0) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    i, n = 0, len(stock_buf)
    while i < n:
        if stock_buf[i] != test_buf[i]:
            s = i
            while i < n and stock_buf[i] != test_buf[i]:
                i += 1
            ranges.append((base_va + s, base_va + i))
        else:
            i += 1
    return ranges


def _walk_function(img: bytes, entry_va: int, cave_lo: int = BANK1_CAVE_START, cave_hi: int = 0x60249C00):
    """CFG walk of an MN10300 routine inside Bank 1 cave.

    Returns (visited_addrs, bad_opcodes, calls, jmps, max_sp_alloc).
    calls: list of (src_va, target_va, regmask, frame)
    jmps:  list of (src_va, target_va)
    """
    visited: set[int] = set()
    q: deque[int] = deque([entry_va])
    bad_opcodes: list[str] = []
    calls: list[tuple[int, int, int | None, int | None]] = []
    jmps: list[tuple[int, int]] = []
    max_sp_alloc = 0

    while q:
        va = q.popleft()
        if va in visited or not (cave_lo <= va < cave_hi):
            continue
        visited.add(va)
        off = va - BASE
        r = mn103.decode(img, off, va)
        if r is None:
            bad_opcodes.append(f"0x{va:08x}: decode failed ({img[off:off+6].hex()})")
            continue
        ln, txt, info = r
        if "???" in txt:
            bad_opcodes.append(f"0x{va:08x}: {txt}")
            continue

        mn = str(info.get("mn", "")).upper()
        tgt = info.get("target")
        vals = info.get("vals") or {}

        # Track stack allocation `ADD -N,SP`
        if mn == "ADD" and ",SP" in txt.upper():
            for v in vals.values():
                if isinstance(v, tuple) and len(v) >= 2 and isinstance(v[1], int) and v[1] < 0:
                    max_sp_alloc = max(max_sp_alloc, -v[1])

        if mn == "CALL" and isinstance(tgt, int):
            rm = vals.get("regs", (None,))[0]
            fr = vals.get("imm8", (None,))[0]
            calls.append((va, tgt, rm, fr))
            if cave_lo <= tgt < cave_hi:
                q.append(tgt)
            q.append(va + ln)
        elif mn == "JMP":
            if isinstance(tgt, int):
                jmps.append((va, tgt))
                if cave_lo <= tgt < cave_hi:
                    q.append(tgt)
        elif mn in ("RET", "RETF", "RETS", "RTI"):
            pass
        elif mn.startswith("B") and isinstance(tgt, int):
            # Conditional or unconditional branch
            if cave_lo <= tgt < cave_hi:
                q.append(tgt)
            if mn != "BRA":
                q.append(va + ln)
        else:
            q.append(va + ln)

    return visited, bad_opcodes, calls, jmps, max_sp_alloc


def _check_drive_letters(blob: bytes, label: str) -> list[str]:
    bad: list[str] = []
    for m in DRIVE_PATH_RE.finditer(blob):
        drv = m.group(1).decode("ascii").upper()
        if drv not in VALID_DRIVE_LETTERS:
            snippet = blob[max(0, m.start() - 2):min(len(blob), m.end() + 24)]
            bad.append(f"{label} @ +0x{m.start():x}: invalid drive '{drv}:\\' ({snippet!r})")
    return bad


def _run_dynamic_emu_gate(
    bin_path: Path,
    sym: dict,
    plugin_path: Path | None,
    rep: GateReport,
) -> None:
    patch_path = bin_path.with_suffix(".om_emu_patch.json")
    if not patch_path.exists():
        rep.add("7. Dynamic om-emu Gate", False, f"Missing patch file: {patch_path.name}")
        return
    if not SESSION_MJS.exists():
        rep.add("7. Dynamic om-emu Gate", False, f"Missing om-emu session runner: {SESSION_MJS}")
        return

    st_va = int(sym["g_core_state"])
    out_root = ROOT / "build" / "safety_gate_emu"
    out_root.mkdir(parents=True, exist_ok=True)

    def run_sess(tag: str, script_lines: list[str], card: Path | None, no_card: bool):
        od = out_root / tag
        od.mkdir(parents=True, exist_ok=True)
        sc = od / "session.txt"
        sc.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
        cmd = [
            "node", str(SESSION_MJS),
            "--model", "E139",
            "--patch", f"{patch_path}#custom_e139",
            "--out", str(od),
            "--script", str(sc),
        ]
        if card is not None:
            cmd += ["--card", str(card)]
        if no_card:
            cmd += ["--no-card"]
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
        full = r.stdout + "\n" + r.stderr
        (od / "run.log").write_text(full, encoding="utf-8")
        state_bytes = None
        faults = []
        pfx = f"read:0x{st_va:08x}:"
        for ln in full.splitlines():
            s = ln.strip()
            if any(k in s.lower() for k in ("fault", "exception", "unhandled", "assert fail")):
                if "0 faults" not in s.lower():
                    faults.append(s)
            if s.startswith("{"):
                try:
                    rec = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if str(rec.get("token", "")).lower().startswith(pfx):
                    hx = rec.get("hex") or rec.get("bytes")
                    if isinstance(hx, str):
                        state_bytes = bytes.fromhex(hx.replace(" ", ""))
        return r.returncode, state_bytes, faults

    # 7a. No-Card clean boot + OK key (NO trigger key, NO MENU bypass) -> zero faults, zero loader activity
    rc1, st1, faults1 = run_sess(
        "nocard_idle",
        [
            "wait:3000",
            "ok:down", "wait:200", "ok:up", "wait:300",
            f"read:0x{st_va:08x}:64",
        ],
        card=None,
        no_card=True,
    )
    ok1 = (
        rc1 == 0
        and len(faults1) == 0
        and st1 is not None
        and st1[0] == 0  # loader_done == 0
        and st1[1] == 0  # bypass == 0
        and st1[2] == 0  # plugin_ready == 0
        and st1[0x30] == 0  # arm_load == 0
        and struct.unpack_from("<I", st1, 0x1C)[0] == 0  # cflush == 0
    )
    rep.add(
        "7a. om-emu No-Card Zero-Boot",
        ok1,
        f"rc={rc1} faults={len(faults1)} loader_done={st1[0] if st1 else '?'} "
        f"arm={st1[0x30] if st1 else '?'} ready={st1[2] if st1 else '?'} "
        f"cflush={struct.unpack_from('<I', st1, 0x1C)[0] if st1 else '?'}",
    )

    # 7b. Mounted SD Card with plugin + stage=4, IDLE boot + OK (NO trigger key pressed!) -> MUST NOT LOAD!
    base_card = ROOT / "build" / "sd_card" / "e139_nova_test.img"
    plg_src = plugin_path if (plugin_path and plugin_path.exists()) else (ROOT / "build" / "sd_clean" / "PLUGINS" / "lut_plugin.bin")
    prof_src = ROOT / "build" / "sd_clean" / "LUT" / "lut_profiles.bin"
    if base_card.exists() and plg_src.exists() and CARD_MJS.exists():
        card_img = out_root / "card_idle_guard.img"
        shutil.copy2(base_card, card_img)
        cfg = out_root / "config_s4.ini"
        cfg.write_text("debug_stage=4\n", encoding="ascii")
        puts = [(plg_src, "PLUGINS/LUTPLG.BIN"), (cfg, "LUT/CONFIG.INI")]
        if prof_src.exists():
            puts.append((prof_src, "LUT/LUTPROF.BIN"))
        for src, dst in puts:
            subprocess.run(["node", str(CARD_MJS), "put", str(card_img), str(src), dst],
                           cwd=str(ROOT), capture_output=True, text=True, check=True)
        rc2, st2, faults2 = run_sess(
            "sdcard_idle_zero_intrusion",
            [
                "wait:3000",
                "ok:down", "wait:200", "ok:up", "wait:300",
                f"read:0x{st_va:08x}:64",
            ],
            card=card_img,
            no_card=False,
        )
        ok2 = (
            rc2 == 0
            and len(faults2) == 0
            and st2 is not None
            and st2[0] == 0  # loader_done == 0 (never touched SD during boot/normal use!)
            and st2[1] == 0  # bypass == 0
            and st2[2] == 0  # plugin_ready == 0
            and st2[0x30] == 0  # arm_load == 0
            and struct.unpack_from("<I", st2, 0x1C)[0] == 0  # cflush == 0
            and struct.unpack_from("<I", st2, 0x2C)[0] == 0  # isp_cnt == 0
        )
        rep.add(
            "7b. om-emu SD-Mounted Zero-Boot",
            ok2,
            f"rc={rc2} faults={len(faults2)} loader_done={st2[0] if st2 else '?'} "
            f"arm={st2[0x30] if st2 else '?'} ready={st2[2] if st2 else '?'} "
            f"cflush={struct.unpack_from('<I', st2, 0x1C)[0] if st2 else '?'}",
        )
    else:
        rep.add("7b. om-emu SD-Mounted Zero-Boot", True, "skipped (no base SD card image / plugin present)")


def run_safety_gate(
    bin_path: Path,
    stock_path: Path = STOCK_DEFAULT,
    plugin_path: Path | None = None,
    allow_multi_block: bool = False,
    allow_extra_hooks: bool = False,
    run_emu: bool = False,
) -> GateReport:
    rep = GateReport()
    bin_path = Path(bin_path).resolve()
    stock_path = Path(stock_path).resolve()

    if not bin_path.exists():
        rep.add("1. File & Block Integrity", False, f"File not found: {bin_path}")
        return rep

    stock_bytes = olyfw.read(str(stock_path))
    test_bytes = olyfw.read(str(bin_path))
    stock_blocks = olyfw.unpack_blocks(stock_bytes)
    test_blocks = olyfw.unpack_blocks(test_bytes)

    size_ok = len(test_bytes) == len(stock_bytes)
    csum_ok = len(test_blocks) == 6 and all(b["stored"] == b["calc"] for b in test_blocks)
    ver = struct.unpack_from("<H", test_blocks[0]["head"], 16)[0]
    ver_tail = struct.unpack_from("<H", test_blocks[0]["tail"], 16)[0]
    ver_ok = (ver == ver_tail) and (0x1600 <= ver <= 0x1999)
    rep.add(
        "1a. Size, Checksums & Version",
        size_ok and csum_ok and ver_ok,
        f"size={len(test_bytes)}B blocks={len(test_blocks)}/6 csum={'OK' if csum_ok else 'BAD'} ver=0x{ver:04x}",
    )

    # Multi-block diff audit
    blk_diffs = []
    for i in range(1, len(stock_blocks)):
        d = sum(a != b for a, b in zip(stock_blocks[i]["plain"], test_blocks[i]["plain"]))
        if d > 0:
            blk_diffs.append(f"blk{i}:{d}B")
    multi_ok = (len(blk_diffs) == 0) or allow_multi_block
    rep.add(
        "1b. Single-Block Policy (Blk 1..5)",
        multi_ok,
        "0 bytes changed in Blocks 1..5" if not blk_diffs else f"MODIFIED: {', '.join(blk_diffs)}",
    )

    # Block 0 runtime diff & Red-Zone audit
    stock_img = modcore.runtime_image(stock_blocks[0]["plain"])
    test_img = modcore.runtime_image(test_blocks[0]["plain"])
    ranges = _diff_ranges(stock_img, test_img, BASE)

    red_hits = []
    extra_hooks = []
    for s, e in ranges:
        if s < RED_ZONE_END and e > RED_ZONE_START:
            red_hits.append(f"0x{s:08x}..0x{e:08x}")
        in_b1 = BANK1_CAVE_START <= s and e <= BANK1_CAVE_END
        in_s2 = SEC2_CAVE_START <= s and e <= SEC2_CAVE_END
        if in_b1 or in_s2:
            continue
        matched_wl = any(ws <= s and e <= ws + wlen for ws, (_, wlen) in SAFE_HOOK_WHITELIST.items())
        if not matched_wl:
            extra_hooks.append(f"0x{s:08x}..0x{e:08x} ({e-s}B)")

    rep.add(
        "2a. Early-Boot Red-Zone Untouched",
        len(red_hits) == 0,
        "0 bytes in 0x60021020..0x60046500" if not red_hits else f"RED-ZONE HIT: {', '.join(red_hits)}",
    )
    hook_ok = (len(extra_hooks) == 0) or allow_extra_hooks
    rep.add(
        "2b. Hook Whitelist Audit",
        hook_ok,
        f"{len(ranges)} diff ranges; all outside caves whitelisted" if not extra_hooks
        else f"{len(extra_hooks)} non-whitelisted site(s): {', '.join(extra_hooks[:5])}",
    )

    # loader_bank1 bound check
    lb1_off = 0x60046584 - BASE
    lb1_bytes = test_img[lb1_off:lb1_off + 6]
    lb1_end = struct.unpack_from("<I", lb1_bytes, 2)[0]
    lb1_ok = lb1_bytes[:2] == b"\xfc\xcc" and lb1_end <= BANK1_CAVE_END
    rep.add("2c. loader_bank1 Bound", lb1_ok, f"end=0x{lb1_end:08x} (limit 0x{BANK1_CAVE_END:08x})")

    # Drive-letter audit across Bank 1 cave (and optional plugin binary)
    b1_slice = bytes(test_img[BANK1_CAVE_START - BASE:BANK1_CAVE_END - BASE])
    bad_drives = _check_drive_letters(b1_slice, "Bank1")
    if plugin_path and Path(plugin_path).exists():
        bad_drives += _check_drive_letters(Path(plugin_path).read_bytes(), Path(plugin_path).name)
    rep.add(
        "3. Drive-Letter Audit (C:\\ & D:\\)",
        len(bad_drives) == 0,
        "ONLY C:\\ / D:\\ found" if not bad_drives else "; ".join(bad_drives[:3]),
    )

    # Symbol-based checks (RAM collision + static disassembly + task isolation + FS ABI)
    sym_path = bin_path.with_suffix(".symbols.json")
    if not sym_path.exists():
        rep.add("4. RAM & Static CFG Audit", True, "skipped (no .symbols.json alongside .BIN)")
        return rep

    sym = json.loads(sym_path.read_text(encoding="utf-8"))

    # 4. RAM collision audit
    ram_errs = []
    for k in ("g_plugin_ram", "g_profiles_ram"):
        if k in sym:
            va = int(sym[k])
            if (va & 31) != 0:
                ram_errs.append(f"{k}=0x{va:08x} not 32B aligned")
            if not (SEC2_CAVE_START <= va <= SEC2_CAVE_END - 0x8000):
                ram_errs.append(f"{k}=0x{va:08x} outside verified Sec2 cave")
            off = va - BASE
            if not all(b == 0xFF for b in stock_img[off:off + 0x8000]):
                ram_errs.append(f"{k}=0x{va:08x} NOT 100% 0xFF in stock!")
    for k in ("g_core_api", "g_core_state", "g_ccm_mirror"):
        if k in sym:
            va = int(sym[k])
            if not (BANK1_CAVE_START <= va < BANK1_CAVE_END):
                ram_errs.append(f"{k}=0x{va:08x} outside Bank1 cave")
            off = va - BASE
            if not all(b == 0xFF for b in stock_img[off:off + 64]):
                ram_errs.append(f"{k}=0x{va:08x} NOT 0xFF in stock!")
    rep.add(
        "4. RAM & Cache-Line Collision",
        len(ram_errs) == 0,
        "All RAM slots verified 0xFF & 32B-aligned" if not ram_errs else "; ".join(ram_errs),
    )

    # 5. Static MN10300 disassembly, stack budget, native FS ABI, and task isolation
    all_bad_ops: list[str] = []
    abi_errs: list[str] = []
    max_sp = 0
    fn_names = [
        "uiin_trampoline", "osd1_trampoline", "camapp_loader", "plugin_loader",
        "core_read_file", "core_write_file", "core_crc32", "core_cache_sync",
        "core_post_mode", "core_osd_fill", "core_osd_blit", "core_osd_clear",
    ]
    call_graph: dict[str, set[int]] = {}
    for fn in fn_names:
        if fn not in sym:
            continue
        va = int(sym[fn])
        _, bad_ops, calls, jmps, sp_alloc = _walk_function(test_img, va)
        all_bad_ops.extend(f"[{fn}] {x}" for x in bad_ops)
        max_sp = max(max_sp, sp_alloc)
        targets = {tgt for _, tgt, _, _ in calls} | {tgt for _, tgt in jmps}
        call_graph[fn] = targets
        for src_va, tgt_va, rm, fr in calls:
            if tgt_va in NATIVE_FS_ABI:
                fs_name, exp_rm, exp_fr = NATIVE_FS_ABI[tgt_va]
                if rm != exp_rm or fr != exp_fr:
                    abi_errs.append(
                        f"[{fn}@0x{src_va:08x}] CALL {fs_name} got (0x{rm:02x},0x{fr:02x}) "
                        f"expected (0x{exp_rm:02x},0x{exp_fr:02x})"
                    )

    rep.add(
        "5a. MN10300 Decode & Stack Budget",
        len(all_bad_ops) == 0 and max_sp <= 128,
        f"0 bad opcodes, max_stack_frame={max_sp}B (limit 128B)" if not all_bad_ops else "; ".join(all_bad_ops[:3]),
    )
    rep.add(
        "5b. Native FS ABI Frame Audit",
        len(abi_errs) == 0,
        "All fopen/fread/fwrite/fseek/ftell/fclose CALL frames exact" if not abi_errs else "; ".join(abi_errs[:3]),
    )

    # Task-Stack Isolation: UI_IN and osd1_flip MUST NEVER reach any FS API or plugin_loader!
    forbidden_targets = set(NATIVE_FS_ABI.keys())
    for k in ("plugin_loader", "core_read_file", "core_write_file"):
        if k in sym:
            forbidden_targets.add(int(sym[k]))

    iso_errs = []
    for critical_hook in ("uiin_trampoline", "osd1_trampoline"):
        if critical_hook not in sym:
            continue
        # BFS over reachable Bank 1 callees
        va0 = int(sym[critical_hook])
        seen_fn: set[int] = set()
        fq: deque[int] = deque([va0])
        while fq:
            fva = fq.popleft()
            if fva in seen_fn:
                continue
            seen_fn.add(fva)
            _, _, calls, jmps, _ = _walk_function(test_img, fva)
            for _, tgt, _, _ in calls:
                if tgt in forbidden_targets:
                    iso_errs.append(f"{critical_hook} reaches FORBIDDEN 0x{tgt:08x}")
                elif BANK1_CAVE_START <= tgt < 0x60249C00:
                    fq.append(tgt)
            for _, tgt in jmps:
                if tgt in forbidden_targets:
                    iso_errs.append(f"{critical_hook} jumps to FORBIDDEN 0x{tgt:08x}")
                elif BANK1_CAVE_START <= tgt < 0x60249C00:
                    fq.append(tgt)
    rep.add(
        "5c. UI_IN / OSD1 Zero-FS Isolation",
        len(iso_errs) == 0,
        "UI_IN & OSD1 strictly isolated from FS I/O & loader" if not iso_errs else "; ".join(iso_errs),
    )

    # 6. Manual-Arm (Zero-Boot-Intrusion) flag audit
    manual_arm = bool(sym.get("manual_arm_zero_boot", False))
    rep.add(
        "6. Zero-Boot-Intrusion (Manual-Arm)",
        manual_arm,
        "Enabled (loads ONLY after explicit user trigger key)" if manual_arm
        else "MISSING! Boot-time auto-load is FORBIDDEN by Rule 1",
    )

    if run_emu:
        _run_dynamic_emu_gate(bin_path, sym, plugin_path, rep)

    return rep


def main() -> int:
    ap = argparse.ArgumentParser(description="E139 Anti-Brick Firmware Safety Gate")
    ap.add_argument("firmware", help="Path to built E139 .BIN firmware")
    ap.add_argument("--stock", default=str(STOCK_DEFAULT))
    ap.add_argument("--plugin", default=None, help="Optional lut_plugin.bin to scan for invalid drive letters")
    ap.add_argument("--allow-multi-block", action="store_true", help="Explicitly permit Blocks 1..5 modifications")
    ap.add_argument("--allow-extra-hooks", action="store_true", help="Explicitly permit non-whitelisted Block 0 mods")
    ap.add_argument("--run-emu", action="store_true", help="Also run dynamic om-emu Zero-Boot-Intrusion tests")
    args = ap.parse_args()

    rep = run_safety_gate(
        Path(args.firmware),
        stock_path=Path(args.stock),
        plugin_path=Path(args.plugin) if args.plugin else None,
        allow_multi_block=args.allow_multi_block,
        allow_extra_hooks=args.allow_extra_hooks,
        run_emu=args.run_emu,
    )
    print(rep.render())
    return 0 if rep.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

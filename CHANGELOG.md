# Changelog

All notable changes to the E139 (E-M1 Mark III) custom firmware.  Version numbers are the
firmware version word written into Block 0 (`0x1601` = "v1.6.1" on top of stock v1.6).

Because `build/` is gitignored (it holds the vendor-derived images), this file is the
version-controlled record; the human-facing summary in `build/固件版本说明.md` covers only
the two original A/B builds.

---

## v1.6.1 -- LUT UI stability (real-hardware fix round 3)

Reported on the camera after round 2: the earlier symptoms were still there, the D-pad could
only ever reach the first look (the dial worked), and selecting the third look crashed.

**This round's root causes**

1. **Each look step repainted the whole card.** `va_step9` called `va_card_draw` on every step.
   A repaint is ~296K instructions (420x96 baked per look). A fast dial spin steps two or three
   looks inside one frame, so two or three full repaints stacked into a single frame -- that is
   what took the UI down around the third look. The stepper now only raises the dirty bit
   (`(29,a0) |= 1`) and lets `va_osd1_flip` re-composite on the next frame, so any number of
   steps costs exactly ONE repaint. Per-step cost dropped from ~300K instructions to ~50.

2. **The D-pad debounce flag was a latch with no expiry.** `va_dpad` set (124, a0) on Left/Right
   Down and cleared it only on Left/Right Up. Olympus drops that Up when the key is released
   inside the LUT UI (our stub swallows it), after an OK/S1 confirm, or for a shortcut-assigned
   function key. Once set, every later Down looked like a duplicate of the same press and was
   swallowed -- the D-pad reached look 1 and never moved again. It is now a 3-frame countdown
   decremented in `va_osd1_flip`, so a lost Up heals in a few frames.

3. **`va_dpad` trusted the caller's `a0`.** All of its debounce state lives at `(offsets, a0)`;
   if `a0` is anything but QSC4 the flag is written into an unrelated structure that nothing
   decrements. It now re-fetches QSC4 with the stock getter on entry.

4. **The stepper produced a state the reference never emits.** `(28,a0)` is: bits0..3 = 0-based
   slot, bit4 = look enabled, bit5 = dirty, bit6 = UI active. Round 1/2's stepper cleared bit4
   when the index wrapped, leaving `(bit5=1, bit4=0)`. It now always sets bit4 (`| 0x30`) and
   wraps to look 1, matching the upstream reference byte for byte.

**Two self-inflicted bugs found while validating this round** (both caught by the emulator, both
committed only after the fix):

* dropping `AND 0xC0,d1` while editing the store path made the slot bits OR-accumulate:
  `0xF1 | 0x30 | 2 == 0xF3`, so stepping went 0, 1, 3, 7 instead of 0, 1, 2, 3;
* the lower bound was `CMP 0` (accepting `new_idx == 0`), so stepping *down* from look 1 stored
  slot `-1` and produced `(28,a0) == 0xFF`. The bound is now `CMP 1`.

**Verification** (om-emu, E139): 194 steps / 0 faults in all three SD configurations (bank
present, card without QLU40.BIN, empty slot), 25 sampled states rendered and byte-identical to
the baseline where a baseline exists, 8-look forward and backward walk correct and lossless
(returning to look 1 reproduces the baseline card byte for byte), 12/12 latch cases pass.
D-pad key injection is not expressible in the emulator's script language (`d3=` is unsupported),
so fix 2/3 are covered by code review only -- see the risk note.

**Still unverified**: whether a shortcut-assigned LUT key reaches the `0xCCF` dispatch at all.
The entry gate at `0x613a0388` requires `(0xa26d69d4) & 0x3be == 0x3be`; the emulator pins that
word to 0 and therefore never exercises the real key path (every emulator test calls the stubs
directly). If a key still does nothing on hardware, that gate is the next thing to instrument.

---

## v1.6.1 -- LUT key latch (real-hardware fix round 2)

Reported on the camera after the first round shipped:

1. the card only appeared after pressing the LUT key several times;
2. assigning LUT to a custom shortcut made the card stop appearing at all;
3. confirming a LUT with **OK** or a **half-press** inside the card killed the key for good.

### Root cause

`va_toggle_key` debounces the LUT key with a one-byte latch (`126, a0`), because Olympus
delivers a single physical press to ~6 subscribers.  That latch was cleared **only** by the
Key Up hook (`va_toggle_key_up`).  Whenever that event never arrived -- a release inside the
LUT UI, an OK/S1 press that the stub swallows, a shortcut function key that does not pair
Down with Up -- the latch stayed at `1` and every later press was dropped at the stub entry:
first "press it several times", then "never again".

A second, independent defect made it worse: the close branch required `cooldown == 0`
before it would close, and the opening press set the cooldown to `0xFF`, so a press that had
already been released still had to wait out 12 frames of cooldown before it could close.

A third one was in the fix itself: the new TTL byte lives at offset **145**, written with
the `f8` disp8 form.  That displacement is **signed**, so `0x91` meant `a0-111` and the
TTL was never stored where it was read -- the countdown silently did nothing.

### Fixed

* The latch now carries its own expiry (`LATCH_TTL_OFF`, 12 OSD1 flips, ~0.2 s at 60 fps),
  decremented in `va_osd1_flip` **before** the bit6 test so a frozen countdown can never
  wedge the key when the camera clears bit6 by itself.
* Entry logic: `latch == 0` **or** `ttl == 0` starts a new press; a duplicate hit is only
  swallowed while the latch is still live.
* Close branch swallows only `cooldown == 0xFF` (the opening key is still physically down),
  so a single press closes immediately -- no more "press twice to close".
* `va_s1_pass` (OK / S1 / S2 / MENU / PLAY / mode dial) and the close path now clear the
  latch, TTL and hold-lock, which is what makes the key usable again right after confirming.
* All QSC4 offsets >= 0x80 use the `fa` 16-bit-offset form; the `f8` group is signed 8-bit.

### Tests

* New `tools/nova_latch_test.py`: 12 assertions driving the real stubs (lost Up, duplicate
  dispatch, TTL recovery, OK / S1 confirm + reopen, back-to-back press cycles).
* `nova_sweep.py` now treats a rapid double press as *open then close* (the toggle contract)
  and re-opens the card before the dial test; `nova_verify.py` counts `double` as an exit tag.

---

## v1.6.1 -- NOVA LUT Switcher Card (fix round)

### Fixed

* **LUT UI "闪退" (opens, then vanishes the moment you select a LUT).**  The card is
  painted on the OSD1 overlay plane, which the stock firmware rebuilds from scratch on
  every Live View frame.  `va_osd1_flip` -- the hook that re-composites the card onto the
  plane about to be scanned out -- used to `BEQ` straight to its exit when
  `bank_ptr == 0` or `chunk2 == 0`, i.e. whenever no `QLU40.BIN` bank was loaded.  The
  card then survived exactly one frame.  It now **always** re-composites, falling back to
  the built-in name table when the SD bank is absent.
* **`va_osd1_flip` never ran at all (regression in the first attempt at the fix).**  The
  shared exit epilogue had been emitted at the top of the stub, so the hook's `JMP` target
  -- the stub's first byte -- landed on the epilogue and the whole stub was a no-op.  The
  stub now starts with a 5-byte trampoline `JMP` into the body, with the epilogue behind
  it so the early-out guards keep 8-bit branch reach.  Caught by the new emulator
  `RENDER` check, which asserts the card is actually painted rather than merely present in
  memory.
* **`va_step9` dereferenced `bank_ptr` / `chunk2` with no null check.**  With no SD bank
  loaded, `MOVBU (36,a1)` read absolute `0x24` and `MOV (16380,a1)` read absolute
  `0x3FFC`, then used the result as a LUT count and a name pointer.  It now guards both
  and falls back to the built-in 8-slot count plus the built-in names.
* **`va_toggle_key` failed open into the "OFF (Stock)" card** when the bank was missing
  even though the user had just stepped to LUT *N*; it now draws the ON card with the
  fallback name.
* **`va_fill_rect` lost `(a0 & 3)` bytes on every row after the first.**  The per-row
  width was kept in a single stack slot that the head-alignment loop decremented, so it
  leaked the head bytes per row: a 420-pixel-wide card row drew 420 bytes on row 0 and
  418 on every row after it, and a 1-pixel-wide rectangle only ever painted row 0.  That
  ate the 1-px border on the right and inset the card by 2 px.  Each row now re-seeds its
  own counter from the immutable width.

### Changed

* `--nova-ui` and `--nova-card` can now be combined.  `apply_nova_amber_palette` used to
  claim a fixed 256-byte window at `0x607f1dc0` that overlapped `va_toggle_key`,
  `va_toggle_key_up` and `va_step9`, so the pair could never be built.  It now allocates
  from the same `CaveAllocator` as everything else.
* Build output gained `X.symbols.json`: every cave placement with its exact VA and length,
  plus the cave bounds.  The emulator regression script and the region audit are rendered
  from it, so neither carries a hard-coded stub address any more.
* The card renderer is ~2.7x cheaper per draw (296 K instructions vs 794 K) thanks to the
  32-bit-stride `va_fill_rect` and a single shared palette-programming helper.
* The LUT-key cooldown was 30 OSD1 flips, measured at ~3.8 flips/s in the emulator, i.e.
  ~7.9 s of lockout; it is now 12 flips (~3 s worst case, still far longer than a 5-20 ms
  contact bounce).

### Added

* `tools/nova_sweep.py` -- renders the emulator regression script from a symbol table and
  probes the real QSC4 address through the stock getter `0x60801c78`.
* `tools/nova_verify.py` -- one command, four checks (crash / render / exit / cost), exits
  non-zero on failure.
* `tools/nova_image.py` -- stock + overlay -> VA-addressable image, plus a region audit
  that derives its table from the symbol file.
* `README.md`, `requirements.txt`.

### Verified

`tools/nova_verify.py` passes all four checks in three SD-card configurations (QLU40.BIN
bank present, formatted card without one, empty/unformatted card): 191 steps, 0 failures,
0 faults, 0 pokes; 25 sampled states all paint the card; the OFF / slot 1 renders are
byte-identical to the pre-optimisation baseline in `build/card_baseline/`.

---

## v1.6.1 -- Source A / Source B builds

The two original builds (`E1399999.BIN` stable, `E1399999_EXP.BIN` experimental) are
described in `build/固件版本说明.md`.  They add Auto-ISO down to L64, focus stacking on any
lens, 5 GHz Wi-Fi on channel 36, native aperture-ring support, the 4K 160M / 1080p SF 100M
/ F 60M bitrate mod with real bitrates in the movie menu, Hasselblad XPAN 65:24, and the
Chinese quasi-LUT UI.  Source A edits are reused verbatim from `E-M1-Miii/builder/mods.json`.

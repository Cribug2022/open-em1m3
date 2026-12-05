# Changelog

All notable changes to the E139 (E-M1 Mark III) custom firmware.  Version numbers are the
firmware version word written into Block 0 (`0x1601` = "v1.6.1" on top of stock v1.6).

Because `build/` is gitignored (it holds the vendor-derived images), this file is the
version-controlled record; the human-facing summary in `build/固件版本说明.md` covers only
the two original A/B builds.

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

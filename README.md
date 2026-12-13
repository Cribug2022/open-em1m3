# Olympus E-M1 Mark III (E139) 第三方固件 & 实时胶片 LUT 工具箱

> [!WARNING]
> **免责声明**：刷写第三方固件存在一定风险（如中途断电、SD 卡异常等可能导致变砖）。本项目所有固件补丁与工具仅供学习与研究交流使用，刷机风险自负。修改或刷机前请务必阅读 [SAFETY_RULES.md](SAFETY_RULES.md)。

> [!TIP]
> **开源自由使用声明**：本项目完全开源，**欢迎大家随便拿去改、随便二次开发、随便分发**，希望能帮到更多喜欢奥林巴斯 E-M1 Mark III 的摄友！

![E-M1 Mark III 8 档胶片 LUT 预览](docs/E139_LUT_9Grid_Public_Preview.jpg)

---

## 核心功能亮点（Release `v1.6.1-lut`）

- **真机验证固件（`E1399999_EXP_FASTNAME.BIN`）**：
  - 基于真机稳定版 `E1399999_EXP`（原厂 v1.6）进行 30 字节外科手术式修复（[patch_exp_instant_hud.py](tools/patch_exp_instant_hud.py)），彻底解决**拨盘切换 LUT 时画面已变色但右下角名称延迟不刷新**的问题。
- **精选 8 档胶片 SD 卡 LUT 包（`QLU40.BIN` / `QLU41.BIN`）**：
  - 右下角不撞名短码：`1:CC`（Classic Chrome）、`2:CN`（Classic Neg）、`3:RGN`（Ricoh Neg）、`4:RGP`（Ricoh Pos）、`5:P40`（Portra 400）、`6:GLD`（Gold 200）、`7:K64`（Kodachrome 64）、`8:800`（CineStill 800T）。
  - 全部 3×3 CCM 矩阵三行之和精确锁死 `1024`（彻底消除偏绿）、限制正值 `sat_native <= +50`（彻底消除白边荧光色晕）、覆盖 `0..11` 全部常规影像风格（含 **`i-Enhance (7)`** 与 **`Custom (6)`**）。
- **Windows 桌面配套工具（见 GitHub Releases）**：
  - **`E139_LUT_Tool_v5.exe`**：支持将任意 3D / 1D+3D Shaper `.cube` 与 Lightroom `.xmp` 转为 `QLU40.BIN` / `QLU41.BIN`，内置去双 S 曲线叠乘、防偏绿与高光防荧光边保护。
  - **`E139_LUT_Simulator.exe`**：TruePic IX 实时 LUT 显示模拟器 & 色彩体检仪（支持单图取景+模拟机身右下角徽章、左右分屏对比、9 宫格全景对比、实时 RGB 直方图与自动色彩排错）。
- **本地防变砖安全门禁（[fw_safety_gate.py](tools/fw_safety_gate.py)）**：MN10300 静态反汇编审计、小栈任务隔离检测（`UI_IN` / `osd1_flip`）、原生文件系统 ABI 帧校验与 `om-emu` 自动化回归测试。

---

## 致谢（感谢上游开源项目与社区先驱）

本项目完全站在奥林巴斯 / OM System 开源逆向与固件社区巨人的肩膀上完成，在此向以下上游开源项目与作者致以最诚挚的感谢（排名不分先后）：

- **[dfeldt91-blip/E-M1-Miii](https://github.com/dfeldt91-blip/E-M1-Miii)**：提供了 E-M1 Mark III (`E139 v1.6`) 核心固件构建框架、XPAN 65:24、自动 ISO 64、全镜头景深合成等优秀补丁及 MN10300 工具链；
- **[azqeurio/om-c-firmware](https://github.com/azqeurio/om-c-firmware)**：提供了 Quasi-LUT（QSB4）核心色彩注入架构、`quasi_camera` / `quasi_fit` TruePic IX 色彩管线建模、松下徕卡物理光圈环与 5GHz Wi-Fi 等深度研究；
- **[flatpanda/om-emu](https://github.com/flatpanda/om-emu)**：提供了开源 MN10300 / uITRON 奥林巴斯相机固件模拟器，让绝大多数改动得以在离线沙盒中安全验证；
- **[androidfanman/caduceus-om3](https://github.com/androidfanman/caduceus-om3)** 与 **[cakelesscoder/caduceus-ep7](https://github.com/cakelesscoder/caduceus-ep7)**：Quasi-LUT 机内色彩与色调曲线注入方案的开创性设计来源；
- 以及所有在奥林巴斯 / OM System 固件逆向分析社区（`oly_fw_analysis` 等）无私分享文档与成果的开发者们！

---

## 许可协议

本项目采用 MIT 开源协议（见 [LICENSE](LICENSE)）——**随便改、随便用、欢迎二次创作与分享**。

---

## 开发者构建与测试参考（Original Build & Test Guide）

Third-party firmware for the Olympus/OM System **E-M1 Mark III** (model code **E139**,
stock v1.6), produced by patching a stock image.  The build is deterministic: same
inputs give the same bytes, and the SHA-256 of the final image is printed at the end.

Everything here is offline: the stock image is unpacked, patched at the VA level,
recompressed and repacked with fresh block checksums.

---

## 1. Prerequisites

| Tool | Version | Notes |
| :-- | :-- | :-- |
| Python | **3.14** | `C:\Python314\python.exe` on this machine |
| Pillow | **>= 10** | required by `tools/nova_lut_card.py` (font rasterising) |
| Node.js | **>= 22** | only for the emulator regression |
| stock firmware | v1.6 | `stock/OLY_E_139_1600_0000_0000.BIN` (109,838,336 B) |
| upstream refs | -- | `E-M1-Miii/`, `om-emu/`, `oly_fw_analysis/`, `om-c-firmware/` |

```bash
pip install -r requirements.txt
```

> **The default `python` on this machine is 3.13 and has no Pillow.**  The build then
> fails with `ModuleNotFoundError: No module named 'PIL'`.  Always call the interpreter
> that has Pillow installed -- on this machine `C:/Python314/python.exe`.

The stock image, the upstream reference repositories and all build output are
`.gitignore`d (vendor blobs / large trees).  A clean clone can build only after those
are restored; the patches themselves are fully reproducible from the tracked sources.

---

## 2. Build

```bash
# baseline NOVA build: LUT Switcher Card, HUD names, high-bitrate video, zh-CN strings
python build_custom_e139.py --nova-card \
    --output build/E1399999_NOVA.BIN \
    --sd-bank-out build/sd_card

# same, plus the warm amber-gold OSD palette
python build_custom_e139.py --nova-ui --nova-card \
    --output build/E1399999_NOVA_UI.BIN \
    --sd-bank-out build/sd_card_ui
```

Each build writes four artefacts next to `--output`:

| File | Purpose |
| :-- | :-- |
| `X.BIN` | the flashable image (6 blocks, checksums recomputed) |
| `X.om_emu_patch.json` | expanded runtime diff for the emulator (format 1) |
| `X.symbols.json` | **stub symbol table** -- every cave placement with its exact VA and length |
| `X.main.bin` | decompressed Block 0 (diagnostics only; *not* the VA-addressable image) |

`--sd-bank-out` additionally writes `QLU40.BIN` / `QLU41.BIN`, the QSB4 LUT banks that
go on the SD card.

The build is self-auditing and hard-fails instead of emitting a corrupt image:

* `CaveAllocator` checks every placement is free `0xFF`, inside its region, and does not
  overlap an earlier one;
* every emitted `CALL` / `JMP` is re-read out of the image and resolved to its intended
  target after the build (catches unaligned-cursor PC-base mistakes);
* every 8-bit branch is range-checked while assembling.

---

## 3. Audit

```bash
python tools/nova_image.py --overlay build/X.om_emu_patch.json regions
```

Rebuilds the VA-addressable patched image from stock + overlay and prints, per region,
how many stock bytes were non-`0xFF` (must be 0 for caves) and how many bytes changed.
The table is derived from `X.symbols.json`, so it can never go stale; it also lists the
hook sites and checks that no two allocations overlap.

```bash
python tools/nova_image.py --overlay build/X.om_emu_patch.json dump 0x607f1bfc 32
python tools/nova_image.py --overlay build/X.om_emu_patch.json write build/X.img   # for disasm
python E-M1-Miii/tools/disasm.py build/X.img 0x607f1bfc 40 --base 0x60021020
```

---

## 4. Emulator regression

One command builds nothing, but probes, runs and checks everything:

```bash
python tools/nova_verify.py \
    --symbols build/X.symbols.json \
    --patch   build/X.om_emu_patch.json \
    --card    build/sd_card/e139_nova_test.img      # optional: LUT bank present
```

It exits non-zero unless all four groups pass:

1. **CRASH** -- 190+ scripted steps, zero step failures / faults / error entries.
2. **RENDER** -- the OSD1 card band is dumped after every state change; the card must be
   painted in every state where it should be visible, and byte-identical to
   `build/card_baseline/` where a baseline exists.
3. **EXIT** -- S1 / OK / MENU / PLAY / mode-dial / shutter must clear it.
4. **OPT** -- prints the instruction cost of a full card draw.

Run it three times to cover the SD-card variants (a QLU40.BIN bank present, a formatted
card without one, and an empty/unformatted card): all three must pass.

### LUT key latch

`nova_verify.py` proves the card *renders*; it does not prove the **key** keeps working
after a lost Key Up.  The Olympus dispatcher delivers one physical press ~6 times, so the
stub debounces with a latch -- and on real hardware the matching Key Up can go missing
(release inside the LUT UI, a swallowed OK/S1, a shortcut function key that never sends Up).
`nova_latch_test.py` covers exactly that, driving the real stubs:

```bash
python tools/nova_latch_test.py --symbols build/X.symbols.json \
                                --patch   build/X.om_emu_patch.json
```

Twelve assertions, all measured on the OSD1 card band: lost-Up open, duplicate dispatch,
close/reopen after the latch TTL expires, OK and S1 confirm followed by an immediate reopen
(the "never opens again" report), and back-to-back press/release cycles.

The latch expires after `LATCH_TTL_FRAMES` (12) OSD1 flips -- ~0.2 s at 60 fps -- so a lost
Up heals by itself instead of wedging the key until reboot.  The countdown runs before the
bit6 test on purpose: the camera clears bit6 by itself when another overlay takes the
screen, and a countdown gated on bit6 would freeze there.

> QSC4 offsets >= 0x80 (`144` hold-lock, `145` latch TTL) **must** use the `fa` 16-bit
> displacement form.  The `f8` group takes a signed 8-bit displacement, so `f8 50 91`
> writes to `a0-111`, not to offset 145 -- that exact typo silently disabled the first
> version of the TTL fix.

Lower-level pieces, if you need them:

```bash
# render the sweep script from the symbol table (never hard-code stub VAs: the cave
# allocator packs stubs contiguously, so one extra instruction shifts everything after it)
python tools/nova_sweep.py build/X.symbols.json --probe --patch build/X.om_emu_patch.json

# run it directly
node om-emu/emu/bin/session.mjs --model E139 \
    --patch build/X.om_emu_patch.json#custom_e139 \
    --strict on --out build/sweep --script build/X.symbols.sweep.txt
```

Token language: `om-emu/emu/bin/session.mjs` header.  Notes specific to this model:

* the LUT key is camera function code `0xCCF`, which has no emulator key name, so the
  key Down / Up / step paths are entered with `call:`; every other key is a real event;
* the NOVA stubs are entered by `JMP`, so `call:` needs an explicit `frame=`;
* `read:` / `dump:` take a numeric address only -- QSC4 is heap-allocated, so ask the
  stock getter `0x60801c78` for it (`tools/nova_sweep.py --probe` does this);
* the quasi-LUT feature gate `(0xa26d69d4) & 0x3be` reads 0 in the emulator, so the real
  LUT-key dispatch never fires there -- another reason the stubs are driven with `call:`.

---

## 5. Flashing

1. Copy `X.BIN` to an SD card as `E1399999.BIN` in the card root.
2. Insert the card, hold **OK** while powering on, and follow the update prompt.
3. The camera validates the block checksums; a rejected file means a corrupted copy.

Keep a copy of the stock image.  Restoring it is the same procedure with
`OLY_E_139_1600_0000_0000.BIN` renamed to `E1399999.BIN`.

---

## 6. Layout

```
build_custom_e139.py        single entry point: patch, assemble stubs, repack, checksum
tools/nova_lut_card.py      OSD1 LUT Switcher Card: bitmap assets + MN10300 renderer stubs
tools/nova_image.py         stock+overlay -> VA-addressable image; region audit
tools/nova_sweep.py         renders the emulator regression script from a symbol table
tools/nova_verify.py        one-command emulator verification (crash / render / exit / cost)
tools/nova_latch_test.py    LUT-key latch regression (lost Up, duplicate dispatch, OK reopen)
tools/e139_lut_tool.py      PC-side .cube -> QLU4x.BIN packer (PyInstaller -> exe)
CONFLICT_REPORT.md          known address conflicts between the individual mods
HHHR_12FRAMES_RESEARCH.md   hand-held high-res shot-count research notes
```

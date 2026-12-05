# open-em1m3 — Olympus E-M1 Mark III (E139 v1.6) 开源定制固件构建器

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Camera](https://img.shields.io/badge/Camera-Olympus%20E--M1%20Mark%20III%20(E139)-0066cc.svg)](#)
[![Base Firmware](https://img.shields.io/badge/Base%20FW-v1.6-green.svg)](#)
[![Hardware Verified](https://img.shields.io/badge/Real%20Hardware-Verified-brightgreen.svg)](#)

> **让 2020 年的奥林巴斯 E-M1 Mark III 重获新生：** 在单次构建中无冲突融合实时胶片模拟 LUT、XPAN 65:24 宽幅、Auto-ISO 64、全镜头景深合成、5 GHz Wi-Fi、松下徕卡光圈环支持、高码率 H.264 视频与原生简体中文 UI 本地化，并配套桌面端可视化胶片 LUT 编辑器。
>
> **English Summary:** Unified, conflict-free open-source custom firmware patch builder & desktop LUT editor for the **Olympus OM-D E-M1 Mark III (E139, base v1.6)**. Real-hardware verified (`E1399999_EXP.BIN` baseline) and emulator strict-audited (`om-emu --strict on`).

---

## 核心特性 / Key Features

| 模块 / Feature | 说明 / Description | 状态 / Status |
| :--- | :--- | :---: |
| **实时胶片模拟 LUT (`Quasi LUT`)** | 内置 8 款精选胶片预设（Classic Chrome / Classic Neg / Ricoh GR-Neg / Ricoh GR-Pos / Portra 400 / Gold 200 / Kodachrome 64 / CineStill 800T）；支持 SD 卡热加载 `QLU40.BIN` / `QLU41.BIN` 与 `.cube` 3D LUT 拟合导入；短按开/关，按住+前后拨盘或方向键左右实时切换；动态 EVF/LCD HUD 名称显示 | 实机验证 |
| **XPAN 65:24 电影宽幅 (`--xpan`)** | 解锁机内原生 65:24 哈苏 XPAN 宽幅取景与直出 | 实机验证 |
| **Auto-ISO 下限至 ISO 64** | 扩展自动 ISO 最低下限至 `LOW (ISO 64)` | 实机验证 |
| **全镜头景深合成 (`stack_any_lens`)** | 解除原厂镜头白名单限制，任意 M43 自动对焦镜头均可使用机内景深合成 | 实机验证 |
| **5 GHz Wi-Fi 热点 (`wifi-5ghz`)** | 相机内置 Wi-Fi 热点升级至 5 GHz（Channel 36），显著提升手机导图速度 | 实机验证 |
| **松下徕卡光圈环 (`ring-native`)** | 原生支持 Panasonic Leica 镜头物理光圈环控制 | 实机验证 |
| **H.264 视频高码率 (`--high-bitrate`)** | 4K 160Mbps / C4K 235Mbps / 1080p SF 100Mbps / F 60Mbps，同步更新简体中文菜单真实码率标注 | 实机验证 |
| **简体中文 UI 深度本地化** | 逐字校验原厂 E139 简体中文字库，零豆腐块；修复 H1 左侧预览空白、槽位 6/8 HUD 字体与菜单全称显示 | 实机验证 |
| **桌面端胶片 LUT 编辑器** | `tools/e139_lut_tool.py`：可视化编辑 8 个胶片槽位、导入 `.cube` 3D LUT、独立自定义机内 HUD 短标签，一键导出 SD 卡文件 | 实机验证 |

---

## 界面预览 / Screenshots

| H1 菜单完整胶片名称 | 实时取景 HUD 动态胶片标签 |
| :---: | :---: |
| ![H1 Menu](docs/images/exp_02_h1_menu_slot1.png) | ![Live View HUD](docs/images/exp_03_hud_cinema_slot1.png) |

| XPAN 65:24 画幅菜单 | XPAN 65:24 实时取景 + LUT |
| :---: | :---: |
| ![XPAN Menu](docs/images/exp_06_xpan_menu.png) | ![XPAN Live View](docs/images/exp_07_xpan_liveview_lut.png) |

---

## 免责声明与合规说明 / Legal & Safety Disclaimer

> **重要提示 / IMPORTANT**
> 1. **不包含任何原厂固件二进制文件**：本仓库**严格仅包含开源补丁构建脚本、工具代码与技术文档**，绝不分发奥林巴斯 / OM System 原厂固件（`OLY_E_139_1600_0000_0000.BIN`）或已编译的 `.BIN` 镜像。使用者需自行合法获取原厂 v1.6 固件并在本地构建。
> 2. **刷机风险自负**：修改相机固件存在变砖或失去官方保修的潜在风险。请务必确保电池满电、使用可靠 SD 卡，并在刷机前核对构建脚本输出的 6/6 区块校验结果。作者及贡献者不对任何设备损坏承担责任。

---

## 快速开始 / Quick Start

### 1. 环境准备 / Prerequisites
- Python 3.10+
- 安装依赖：
  ```bash
  pip install -r requirements.txt
  ```
- 准备原厂基础固件（Olympus E-M1 Mark III v1.6，SHA-256 由构建脚本自动校验），放置于：
  ```text
  stock/OLY_E_139_1600_0000_0000.BIN
  ```
- 准备上游开源补丁依赖（详见 [CONFLICT_REPORT.md](CONFLICT_REPORT.md)）：
  - `E-M1-Miii/`（上游 [dfeldt91-blip/E-M1-Miii](https://github.com/dfeldt91-blip/E-M1-Miii)，提供 `olyfw`、`iso_auto_low`、`stack_any_lens`、`panorama`）
  - `scratch/om_c_extract/`（上游 `om-c-firmware` 的 `modcore` 与 `quasi-lut-em1iii.json`、`em1iii_profile.json`）

### 2. 构建稳定版定制固件 (`E1399999_EXP.BIN`)
```bash
python build_custom_e139.py \
  --high-bitrate \
  --xpan \
  --output build/E1399999_EXP.BIN
```
构建完成后将输出：
- `build/E1399999_EXP.BIN`（版本号 `0x1601`，所有 6 个固件区块自动完成重压缩与校验）
- `build/sd_card/QLU40.BIN` 与 `QLU41.BIN`（8 款内置精选胶片 LUT 银行文件）

### 3. 刷机与使用 / Flashing & Usage
1. 将生成的固件重命名为 **`E1399999.BIN`**，复制到格式化后的 SD 卡根目录下 `DCOLYMP/` 文件夹内（`/DCOLYMP/E1399999.BIN`）。
2. 将 `build/sd_card/QLU40.BIN` 与 `QLU41.BIN` 复制到 SD 卡根目录（`/QLU40.BIN`、`/QLU41.BIN`）。
3. 相机放入满电电池，按住 **`OK`** 键开机，待红色指示灯熄灭、屏幕显示 `OK` 后关机重启。
4. 进入相机菜单 **`齿轮 -> B1 -> 按钮功能`**，将任意常用快捷键绑定为 **`自定义LUT`**；实时取景下：
   - **短按**：开启 / 关闭实时胶片 LUT
   - **按住 + 前/后拨盘** 或 **按住 + 方向键左/右**：实时切换 8 款胶片 LUT

### 4. 自定义你的专属胶片 LUT（桌面工具）
```bash
python tools/e139_lut_tool.py
```
- 支持直接拖入 / 导入任意 `.cube` 3D LUT，自动拟合为奥林巴斯 12 色相环 HSL + 影调曲线参数。
- 支持独立编辑菜单显示名称与机内 EVF/LCD HUD 简短标签（如 `1:CC`、`2:NC`、`3:GRN`）。
- 一键导出 `QLU40.BIN` / `QLU41.BIN` 到 SD 卡，插卡即生效，无需重复刷机。

---

## 文档与技术笔记 / Documentation
- [CONFLICT_REPORT.md](CONFLICT_REPORT.md) — 多源补丁合并冲突分析与解决方案（C1 `loader_bank1` 合并、C2 Blob A/B 重压缩、C3 Block 2 initramfs）
- [HHHR_12FRAMES_RESEARCH.md](HHHR_12FRAMES_RESEARCH.md) — 手持高像素（HHHR）12 帧合成调研记录
- [CONTRIBUTING.md](CONTRIBUTING.md) — 参与贡献指南
- [SECURITY.md](SECURITY.md) — 安全与风险说明

---

## 致谢 / Credits & Upstream Projects

本项目建立在开源相机固件研究社区的卓越工作之上，特此致谢：
- **[E-M1-Miii](https://github.com/dfeldt91-blip/E-M1-Miii)** — `olyfw` 打包/校验工具、`iso_auto_low`、`stack_any_lens`、`panorama` (XPAN 65:24)
- **om-c-firmware** — `quasi-lut`（实时 12 色相/色调 LUT 引擎与 SD 加载器）、`wifi-5ghz`、`ring-native`
- **om-emu** — MN10300 周期级仿真与 `--strict on` 内存安全审计环境

## License

本项目采用 [MIT License](LICENSE) 开源。

# E-M1 Mark III (`E139` v1.6) 第三方固件补丁差分与冲突分析报告

## 1. 官方基准固件与镜像结构

- **原始固件文件**：`stock/OLY_E_139_1600_0000_0000.BIN`（通过官方更新接口下载，只读保留，绝不覆盖）
- **文件大小**：`109,838,336` 字节
- **SHA-256**：`4f9ea315a2f2280dd5746abc39b5e4b038f183836eadfbe9d96b266e49a09aac`（与 `om-emu` `BLOBS.sha256` 及两套源码基线 **100% 一致**）
- **Block 0 运行时基址**：`BASE = 0x60021020`（总长度 `0x019fffc0` 字节，VA 范围 `0x60021020..0x61a20fe0`）

| Block | Type | Load Addr | Size (Hex) | Size (Bytes) | Flags | 用途 | 校验和 |
|---:|:---:|---:|---:|---:|---:|---|:---:|
| 0 | `OE` | `0x40800000` | `0x019fffc0` | 27,262,912 | `0x0100` | MN10300 主 RTOS 代码（含 LZ4/olycompress 压缩段 Blob A/B） | OK |
| 1 | `OE` | `0x42400000` | `0x01afffc0` | 28,311,488 | `0x0101` | 多语言字符串表、字库、UI 资源 | OK |
| 2 | `OE` | `0x43f00000` | `0x0323ffc0` | 52,690,880 | `0x0106` | Linux 协处理器镜像（含 `initramfs` / `squashfs`，负责 Wi-Fi） | OK |
| 3 | `OE` | `0x00000000` | `0x0003ffc0` | 262,080 | `0x010e` | 引导/杂项数据 | OK |
| 4 | `OE` | `0x47140000` | `0x000fffc0` | 1,048,512 | `0x0102` | 图像资源 | OK |
| 5 | `OE` | `0x08000000` | `0x0003ffc0` | 262,080 | `0x0107` | SCPU 固件 | OK |

> **关键结构说明**：Block 0 内部包含两个压缩段（`olycompress`）：
> - **Blob A**：运行时 VA `0x60803000..0x60c6c000`
> - **Blob B**：运行时 VA `0x60c6c000..0x612f1000`
>
> `0x60021020..0x60803000` 及 `0x612f1000..0x61a20fe0` 在 Block 0 中为未压缩明文段。

---

## 2. 5 大核心功能补丁偏移与 Code Cave 全量清单

以下所有修改位点均已针对 `stock/OLY_E_139_1600_0000_0000.BIN`（及其展开后的运行时镜像）完成逐字节前置校验，**全部 100% 匹配**。

### 2.1 来源 A：`dfeldt91-blip/E-M1-Miii`

#### 功能 1：自动 ISO 下限扩展至 ISO 64（`tools/patch_iso_auto_low.py`）
- **修改块**：Block 0（未压缩区）
- **前置校验**：11/11 MATCH
- **Hook / 指令修改点**：
  - `0x60433c88`（off `0x412c68`, 3B）：`mov 0x600,d3` → `mov 0x455,d3`（ISO-Auto 基准下限 200 → L64）
  - `0x60433ccc`（off `0x412cac`, 11B）：跳转至 Stub 1（`case 0xa000`，默认 200 视为无下限 L64）
  - `0x60433cdb`（off `0x412cbb`, 15B）：跳转至 Stub 2（`case 0xa100`，同上）
  - `0x60434633`（off `0x413613`, 4B）& `0x60434639`（off `0x413619`, 3B）：曝光钳位下限 `0x600` → `0x455`
  - `0x604372ca`（off `0x4162aa`, 4B）& `0x604372d0`（off `0x4162b0`, 3B）：各模式副本钳位下限 `0x600` → `0x455`
- **Code Cave 占用（BASE1 `0x600d8010..0x600e0000`）**：
  - `0x600d9400..0x600d9440`（off `0xb83e0`, 64B）：Stub 1 代码
  - `0x600d9440..0x600d9480`（off `0xb8420`, 64B）：Stub 2 代码
- **可选 `--menu-lists` 数据区（用于菜单直接显示 `64 / 80 / 100 / 125 / 160`）**：
  - `0x600d9280..0x600d92aa`（42B）：21 项 APEX 值表
  - `0x600d92c0..0x600d9314`（84B）：21 项显示数值表（`64..6400`）
  - `0x604dbf90`（`0x68b` Upper Limit 记录）& `0x604dbfb8`（`0x68d` Default 记录）指针重定向
  - *注：原作者实机测试发现直接启用 `--menu-lists` 时新增项标签为空白，阶段三需检查菜单标签渲染路径以决定是否一并修复或保持默认“200 即无下限 L64”模式。*

#### 功能 2：全镜头机内景深合成（`tools/patch_stack_any_lens.py`）
- **修改块**：Block 0（未压缩区）
- **前置校验**：1/1 MATCH
- **Hook / 指令修改点**：
  - `0x606983f9`（off `0x6773d9`, 2B）：`fcs_check_focus_stacking_enable` 中 `c9 04` (`bne`) → `cb cb` (`nop; nop`)，跳过官方 Pro 镜头白名单校验。
- **Code Cave 占用**：无（0 字节）。
- *注：`om-c-firmware` 的 `profiles.json` 也包含一个独立实现 `focus-stack-all-lens`（位于 `0x602219e9`, 2B）。两者不冲突，按需求仅采用来源 A 已经实机验证的 `0x606983f9`。*

---

### 2.2 来源 B：`azqeurio/om-c-firmware`（`dbv0.4.7` Release 资产）

> 说明：`om-c-firmware` Git 仓库仅含 `README.md`，实际补丁表与构建逻辑位于 `dbv0.4.7` Release 归档的 `profiles.json` 与 `assets/quasi-lut-em1iii.json` 中。`dbv0.4.7` 已完整支持 `em1iii-1.6` 的 Quasi LUT、5 GHz Wi-Fi 与松下光圈环。

#### 功能 3：Quasi LUT（`assets/quasi-lut-em1iii.json`，支持 `.cube`/`.xmp` 转 `QSB4` SD 卡库 + 快捷键 + 独立菜单）
- **修改块**：Block 0（跨越未压缩区、Blob A、Blob B 及高地址未压缩区）
- **前置校验**：主钩子 3/3、UI 钩子 12/12、菜单编辑 20/20、SD 加载器 27/27、菜单洞区全 `0xFF`，**全部 MATCH**
- **主要 Hook 点**：
  - 色彩引擎 3 处（未压缩区）：`0x603e0004` (`mat`), `0x603df052` (`hsl`), `0x603e0064` (`tone`)
  - SD 加载器 6 处（未压缩区）：`0x60370fb8`, `0x603dd2a6`, `0x603dd43f`, `0x603dd559`, `0x603e0304`, `0x603e031f`
  - 按键/拨盘/LV 指示器 UI 12 处（**位于 Blob B**）：`0x60ca8a11` (`key`), `0x60cc03be`/`0x60cc075b`/`0x60cc0886` (`dial`), `0x60cf92ba` (`str`), `0x60cc4ca4` (`rel`), `0x60d92221`/`0x60d928ae` (`ind`), `0x611d8948`/`0x61295e34`/`0x612960a4`/`0x61296398` (`lbl_0..3`)
  - 独立相机菜单 20 处（**跨越 Blob A `0x60b6a654..` 与 Blob B `0x60df6587..0x611e187c`**）：在设置菜单中注入 `Quasi LUT` 行（Key `6003`, `Off / Q1..Q8`）
  - **段 1 加载器上限修改**：`0x60046584`（off `0x25564`, 6B），要求段 1 拷贝终点至少扩展至 `0x602474c0`
- **Code Cave 占用**：
  - 段 1 菜单块（未压缩区）：`0x602454c0..0x60247220`（7,520B，含英文菜单字符串 `Quasi LUT` / `Off` / `Q1..Q8`）
  - 段 2：`0x605768ac..0x60577000`（1,876B，`.stubs` + 8 槽位 `PT` 表 + `.gamma_mgr` + `.curve_free`）
  - 段 3：`0x605e3590..0x605e37f0`（608B，`.validate`）
  - 段 4：`0x607f1894..0x607f1aa4`（528B，`.packed` / `.curve_*` / `.hsl_geo`）
  - 段 5：`0x608018e8..0x60801ffc`（1,812B，`.io` / `.ctrl` / `.gamma_bend` / `.curve_*` / `.unpin`）
  - 段 6（**Blob A 尾部**）：`0x60c61b90..0x60c62000`（1,136B，`.body`）
  - 段 8：`0x613a0388..0x613a07e8`（1,120B，`.ui` / `.hsl_wt`）
  - 段 9：`0x61594530..0x615947fc`（716B，`.snapshot` / `.hsl_own` / `.curve_validate`）
  - 段 10：`0x616404f8..0x61640800`（776B，`.runtime` / `.ind`）

#### 功能 4：5 GHz Wi-Fi 热点模式解锁（`profiles.json` → `wifi-5ghz`）
- **修改块**：Block 0（高地址未压缩区）+ Block 2（Linux `initramfs`）
- **前置校验**：3/3 MATCH
- **修改点**：
  - Block 0 `0x613d65f5`（off `0x13b55d5`, 12B）& `0x613d6634`（off `0x13b5614`, 6B）：RTOS 侧 AP 信道强制解锁至 5 GHz Channel 36（保留原厂国家码）
  - Block 2 `off 0x22d1fe0`（长度 `2,843,644` 字节）：替换 Linux `initramfs` 中的 `isc_olnet` 以放行 5 GHz 信道配置
- **Code Cave 占用**：无（RTOS 侧内联修改，0 字节额外常驻代码）。

#### 功能 5：松下徕卡镜头物理光圈环支持（`profiles.json` → `ring-native`）
- **修改块**：Block 0（未压缩区）
- **前置校验**：12/12 MATCH
- **Hook 点**：
  - **段 1 加载器上限修改**：`0x60046584`（off `0x25564`, 6B），原 `0x6023f800` → `0x60240000`
  - 镜头协议钩子 9 处：`0x6021dbd9` (`identity`), `0x60220b63` (`parser`), `0x60227f9d` (`request`), `0x6022833d`/`0x60228363`/`0x602283af`/`0x602283eb`/`0x60228435`/`0x60228481` (`response 69/81/84/75/88/90`)
  - 光圈输入钩子 1 处：`0x60462003` (`selected_av`，仅在 A/M 档接管光圈环值)
- **Code Cave 占用**：
  - 段 1 尾部：`0x6023f430..0x6023fa68`（off `0x21e410`, 1,592B，`payload_cave`）

---

## 3. 冲突点汇总与消解方案

经全量区间交叉检测，**来源 A 与来源 B 的所有 Code Cave 均无字节重叠**（来源 A 位于 `0x600d9280..0x600d9480`，来源 B 分布在 `0x6023f430..`、`0x602454c0..` 及段 2–10 尾部）。但存在以下 **3 处必须显式处理的架构/字节冲突**：

| 编号 | 冲突类型 | 涉及地址 / 区域 | 冲突双方 | 冲突详情 | 阶段二消解方案 |
|:---:|---|---|---|---|---|
| **C1** | **硬字节覆盖冲突** | Block 0 `0x60046584`（off `0x25564`, 6B） | `ring-native` vs `quasi-lut` (`menu.loader_bank1`) | 两者均修改引导加载器对段 1 的拷贝终点指令 `mov imm32, d0`（原值 `0x6023f800`）。`ring-native` 改为 `0x60240000`，`quasi-lut` 需要至少 `0x602474c0`。若直接覆盖或后打 `ring-native`，会导致 `quasi-lut` 菜单代码（`0x602454c0..0x60247220`）未被加载进内存而直接崩溃。 | **合并取最大值**：统一将 `0x60046584` 设为 `fc cc c0 74 24 60`（`0x602474c0`），同时完整覆盖 `ring-native`（至 `0x6023fa68`）与 `quasi-lut` 菜单块（至 `0x60247220`），无需重定位任何相对跳转。 |
| **C2** | **压缩段构建管线冲突** | Block 0 Blob A (`0x60803000..0x60c6c000`) & Blob B (`0x60c6c000..0x612f1000`) | 来源 A 工具链 vs 来源 B `quasi-lut` | 来源 A 的 `iso_auto_low` / `stack_any_lens` 直接读写未压缩 Block 0；来源 B 的 `quasi-lut` 同时修改压缩段 Blob A（`.body`、`menu_method_*`）与 Blob B（`ui`、`menu` 注册表）。若在压缩前/后顺序不当，会导致偏移错位或解压校验失败。 | 统一在 `build_custom_e139.py` 中实现单管线：**解包 .BIN → 展开 Block 0 (Blob A/B) → 一次性应用全部 5 项补丁（含 C1 合并与前置字节断言）→ 重新压缩 Blob A/B 并回填长度头 → 替换 Block 2 initramfs → 重算全部 6 块 Checksum**。 |
| **C3** | **Block 2 `initramfs` 互斥边界** | Block 2 `off 0x22d1fe0` (`2,843,644` B) | `wifi-5ghz` vs `quasi-lut` 无线传输扩展 | 纯 SD 卡模式（`QSB4`）的 Quasi LUT 不修改 Block 2，与 `wifi-5ghz` **零冲突**；若未来需要同时开启 `db_link` 手机无线传 LUT，则不能单独叠加 `wifi-5ghz`，必须改用 `quasi-wireless-v4-em1iii/wifi-5ghz` 合并根文件系统。 | 本次构建默认采用 **SD 卡 `.cube`/`.xmp` 打包模式 + `wifi-5ghz`**（零冲突，且支持脚本直接传入 `.cube` 生成 SD 卡 `QSB4` 银行文件）。 |

---

## 4. 阶段三中文汉化前置排查发现

1. **原厂中文语言包**：位于 Block 1（`flags=0x0101`，`28,311,488` 字节），本次所有代码补丁均**完全不触碰 Block 1 原厂中文字库结构**，原厂简体/繁体中文 UI 语言选项天然完整无损。
2. **新增功能涉及的 UI 文本位点**：
   - **Quasi LUT 菜单标题与选项**：位于 `menu.standalone_block`（VA `0x602458c0` 起），当前为 ASCII 硬编码 `Quasi LUT` / `Off` / `Q1..Q8`；自定义按键标签位于 Blob B `lbl_0..lbl_3`（`0x611d8948` 等）。阶段三需核实 `E139` 菜单字面量路径对 UTF-16LE / 原厂中文字库索引的渲染机制（原厂字面量扩展例程默认仅支持 7-bit ASCII 符号扩展，直接写 UTF-8/GBK 会乱码，必须通过字符串表槽位 ID 或挂钩 UTF-16LE 渲染路径来安全显示简体中文）。
   - **ISO 64 / 景深合成 / 5GHz Wi-Fi / 松下光圈环**：这 4 项功能在原厂固件中本身复用原厂菜单项（“ISO自动设置”、“景深合成”、“Wi-Fi设置”），其原厂简体中文界面已自带地道中文；阶段三将重点检查：① `Quasi LUT` 菜单行与自定义按键名全汉化；② 是否需要为 `ISO-Auto` 菜单补充 `64` 标签显示；③ 在 `om-emu` 简体中文模式下验证全部 5 项入口无乱码、无截断。

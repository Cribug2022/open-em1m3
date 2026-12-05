# E-M1 Mark III (`E139` v1.6) vs OM-5 (`E144` v1.2) 12 帧手持超解（HHHR）交叉逆向研究报告

## 1. 结论与安全判定（**暂缓生成刷机补丁**）

经对官方 **E-M1 Mark III (`E139` v1.6)** 与 **OM-5 (`E144` v1.2)** 主固件（Block 0）的 `iseq_pixshift_sr_*.c` 模块逐指令反汇编对比：

- **已精准定位 5 处主控循环帧数计数（`16 → 12`）**；
- **未在 MN10300 主代码中发现独立的 16 帧 vs 12 帧“归一化除数 / 权重表”**（ImgPro DSP 接口层在两款机型间 100% 相同，真正的像素累加与曝光归一化运算由 TruePic IX **SASIC / ImgPro 硬件 DSP 协处理器**执行）；
- **`om-emu` 模拟器不仿真 TruePic IX ImgPro DSP 像素数学与硬件寄存器超时**（拍摄与合成路径由 `S-RELSEQ` / `S-EXPOSE` / `S-CPU2` / `S-CPU3` 桩件接管）。

根据安全约束（*“仅当完整定位到‘帧数计数 + 权重归一化系数’两组联动参数时，才生成 `fast_hhhr_12frames` 补丁模块，严禁只改帧数不改归一化权重”*），**本次不将该实验性补丁合入固件**，以防引发真机合成曝光异常或 DSP 超时卡死。

---

## 2. E139 (16 帧) vs E144 (12 帧) 交叉定位记录

两款机型共享同一套 TruePic IX `iseq_pixshift_sr_*.c` 源码与跟踪 ID（如 `0x1d6`, `0x1d8`, `0x1ba`, `0x1cb`）：

| 源码模块 | E-M1 Mark III (`E139` v1.6) | OM-5 (`E144` v1.2) | 说明 |
|---|---|---|---|
| `iseq_pixshift_sr_comp.c` | `0x60642e61`: `CMP 16,d3` | `0x60680164`: `CMP 12,d3` | 合成帧计数循环上限 |
| `iseq_pixshift_sr_comp.c` | `0x60643275`: `CMP 16,d2` | `0x60680689`: `CMP 12,d2` | 帧缓冲遍历上限 |
| `iseq_pixshift_sr_comp.c` | `0x60643358`: `CMP 16,d3` | `0x60680775`: `CMP 12,d2` | 后处理帧遍历上限 |
| `iseq_pixshift_sr_mng_info.c` | `0x606481c1`: `CMP 16,d2` | `0x60685c3c`: `CMP 12,d2` | 帧信息管理表循环上限 |
| `iseq_pixshift_sr_start.c` | `0x60648432`: `CMP 16,d0` | `0x6068617e`: `CMP 12,d0` | 启动参数帧数合法性检查（`1..16` vs `1..12`） |

### ImgPro DSP 接口层排查（`iseq_pixshift_sr_if_imgpro.c`）
- `E139 0x60645912..0x60645948` ↔ `E144 0x6068301e..0x60683054`：两机完全一致，映射 `8/9/10/12/14/16 → 0x100/0x101/0x104/0x107/0x10a/0x10d`，经回溯调用者 `0x60644540 (MOV 12,d0)` 确认为 **12-bit Bayer RAW 位深参数**，而非帧数权重表。
- `iseq_pixshift_sr_if_imgpro.c` 全段常量与硬件寄存器写入调用（`E139 0x615e893e..0x615e8a85` ↔ `E144 0x61643a9e..0x61643be5`）完全 1:1 一致。
- 后续若需继续推进该实验模块，需进一步逆向拍摄连拍状态机（`takepic` 侧下发给传感器的 16 vs 12 帧快门次数）及 `pixshift_sr_sasic` / `pixshift_sr_arm` DSP 协处理器权重配置，并在测试机上实拍验证曝光与合成稳定性。

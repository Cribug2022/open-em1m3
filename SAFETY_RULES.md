# Olympus E-M1 Mark III (E139 v1.6) 防变砖铁律与安全开发规范

本规范根据真机变砖事故复盘制定，所有后续固件修改、打包与测试必须强制遵守，并由本地门禁工具 [fw_safety_gate.py](file:///d:/奥林巴斯em13/tools/fw_safety_gate.py) 自动拦截。

---

## 一、五条防变砖红线（硬性禁止，违反即拒绝生成 `.BIN`）

1. **红线 1：开机零侵入（Zero-Boot-Intrusion）**
   - 开机早期启动区（`0x60021020..0x60046500`）、USTART、中断向量、`FIRMUP_SRV` / `DCOLYMP` 升级服务路径**绝对禁止修改**。
   - **开机全过程（直到进入取景/正常待机）不允许自动执行任何 SD 卡文件 I/O（`fopen/fread/fwrite`）或外部插件代码**。
   - 插件加载必须采用**手动按键解锁（Manual-Arm）**：只有开机完全稳定后，用户主动按下指定触发键（如 `DELETE`）才置位加载标志，再由大栈应用任务加载。

2. **红线 2：严格任务栈与上下文隔离**
   - 底层输入任务 **`UI_IN` (`0x600467F3`)** 与显示刷新任务 **`osd1_flip` (`0x601A9A24`)** 栈空间极小且对实时性敏感，**严禁直接或间接调用任何文件系统 API（`fopen/fread/fwrite/fseek/ftell/fclose`）或 `plugin_loader`**。
   - 任何自定义汇编跳板栈帧不得超过 **128 字节**，必须完整保存/恢复所有被改写寄存器并保持 SP 严格平衡。

3. **红线 3：合法盘符与精确原生 ABI**
   - E139 真机 SD 卡槽盘符**仅允许 `C:\`（卡槽 1）与 `D:\`（卡槽 2）**；严禁出现 `A:\`、`B:\`、`E:\` 等非法盘符。
   - 调用原生库函数必须严格匹配已反汇编验证的 MN10300 `CALL` 帧参数：
     - `fopen (0x6066CBC3)`: `regmask=0x00, frame=0x04`
     - `fclose (0x6066CBCC)`: `regmask=0xB0, frame=0x10`
     - `fread (0x6066CD52)`: `regmask=0xF0, frame=0x18`
     - `ftell (0x6066CDE0)`: `regmask=0xB0, frame=0x10`
     - `fseek (0x6066CE4A)`: `regmask=0xF0, frame=0x14`
     - `fwrite (0x6066CEBE)`: `regmask=0xF0, frame=0x24`

4. **红线 4：已验证安全 RAM 区域（零 BSS 冲突）**
   - 严禁向原厂 BSS 区（如 `0x61F00000`）或未验证为全 `0xFF` 的内存洞写入数据。
   - 仅允许使用经原厂固件镜像验证为 100% 空闲 `0xFF` 的区域：
     - Bank 1 代码/状态洞：`0x60247380 .. 0x60249FFF`（`loader_bank1` 扩展上限 `0x6024A000`）
     - Section 2 静态 RAM 槽：`0x60580000 .. 0x60590000`（32 字节 Cache Line 对齐）

5. **红线 5：单变量小步验证，禁止多区块混刷**
   - 默认构建**只修改 Block 0（纯原厂 + 最小单功能补丁）**，严禁在未单独真机验证前将 `panorama`、`high-bitrate` 等涉及 Block 1..5 的多区块补丁与新 Hook 打包混刷。
   - 任何输出到用户目录的 `.BIN` 必须先通过 `tools/fw_safety_gate.py --run-emu` 全项 **PASS**。

---

## 二、真机测试前强制检查清单

- [ ] `python tools/fw_safety_gate.py <固件.BIN> --run-emu` 全部 PASS（0 警告 / 0 错误）
- [ ] `om-emu` 空载开机 3000ms（不按触发键）：`loader_done == 0`、`plugin_ready == 0`、0 异常
- [ ] 确认只改动了 Block 0（Block 1..5 字节级 0 差异）
- [ ] 确认本次刷机仅包含**单一待测变更**
- [ ] 备好一张 ≤32GB FAT32 SD 卡，内置纯原厂 `DCOLYMP\E1399999.BIN`

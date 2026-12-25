# MSI Alpha 17 C7VF 原生控制器 (Native ACPI-WMI)

轻量、零第三方依赖、零内核驱动的 **MSI Alpha 17 C7VF** 硬件控制工具，通过 Windows 原生 `root\wmi:MSI_ACPI` 接口直接读写 EC 寄存器，替代臃肿的 Dragon Center / MSI Center。

> 详细 EC 寄存器逆向与 WMI 协议文档见 [EC_REFERENCE.md](EC_REFERENCE.md)。

## 主要特性

- **纯标准库 & 零驱动**：仅需 Python 3.8+（含标准库 Tkinter），不安装任何第三方内核驱动（无 WinRing0 风险）或 pip 依赖。
- **6 档 Shift 运行场景**：一键切换 `极致模式`、`效能高`、`均衡 / 中`、`静音模式`、`效能低`、`节能模式`（支持 `Ctrl+1` ~ `Ctrl+6` 快捷键）。
- **CPU / GPU 独立细分调节（零第三方内核驱动，互不干扰）**：
  - **CPU 独立限频 & 睿频策略**：调用 Windows 原生 `powrprof.dll`（`PROCFREQMAX` 与 `PERFBOOSTMODE`），支持 `100 MHz` 步进或快捷档位（`无限制 / 5000 / 4600 / 4200 / 3800 / 3400 / 3000 / 2600 MHz`）及 5 种睿频模式，100% 兼容反作弊。
  - **GPU 独立核心锁频 & 实时功耗遥测**：通过官方 `nvml.dll`（自动回退 `nvidia-smi`）实时读取 RTX 显卡功耗 (W) 与核心频率 (MHz)，支持 `50 MHz` 步进或快捷档位（`无限制 / 2400 ~ 1200 MHz`）单独压低 GPU 功耗；当 EC 报告独显休眠（`0°C`）时自动跳过 NVML 查询，不唤醒独显耗电。
- **可视化自定义风扇曲线**：
  - 6 档温度节点独立调速（`0~150%`），内置实时曲线预览图与当前温度竖线指示。
  - 支持鼠标滚轮微调（`±5%`）、**单调递增保护**、高温低转速安全二次确认、未应用更改提示。
  - 内置 4 套一键预设：`出厂默认`、`安静办公`、`均衡游戏`、`激进散热`。
  - 支持 `Cooler Boost` 一键强冷（`Ctrl+B`）。
- **智能温控护盾（四层纵深防 100°C+ 死锁降频 · “谁热降谁”）**：
  - **Tier 1 · 动态细腻调速 + 升温斜率前馈**：突破原厂 6 档 7°C 粗跳步长，结合实时升温速率（`dT/dt`）提前 2.5 秒拉升转速，同时保留 EC 硬件递增安全底线（软件异常退出仍由硬件兜底）。
  - **Tier 2 · 双源测温自动强冷**：联合监测 `EC[0x68]`/`EC[0x80]` 与 Windows ACPI 热区峰值温度（弥补 EC ~10°C 滞后），温度超限或 2 秒骤升 ≥8°C 时自动开启 Cooler Boost，高温阶段自动提速至 700ms 高频巡检。
  - **Tier 3A · CPU / GPU 独立细步限频（谁热只降谁）**：仅 CPU 过热时优先按 `4600→4200→3800→3400→3000 MHz` 细步压 CPU 频率（GPU 保持满血）；仅 GPU 过热时优先按 `2200→2000→1800→1600→1400→1200 MHz` 细步锁 GPU 频率（CPU 保持满血）。
  - **Tier 3B · 全局阶梯降档 + 极限防死锁**：若单侧细调仍压不住、双烤同时过热或触发紧急红线，自动联动下调 Shift 效能挡位（`极致 → 效能高 → 均衡 → 效能低 → 节能`）；降至节能档仍触及紧急线时可选临时限频至 99% 暂停睿频。降温稳定后自动带滞回逐级恢复，程序退出时保证全部还原。
- **电池保养上限**：支持 60% / 80% / 100% 快捷切换以及 `60~100%` 任意自定义上限，并同步显示 Windows 系统实际电量与插电/电池状态。
- **系统托盘与后台守护**：
  - 原生 Win32 系统托盘图标（动态颜色指示状态，悬停显示 CPU/GPU 温度与转速，右键菜单快捷切换场景/强冷/电池上限）。
  - 单实例防多开：重复启动自动唤出已有窗口。
  - **睡眠唤醒自动恢复**：基于 64 位安全 Win32 窗口监听 `WM_POWERBROADCAST` 并注册 `RegisterSuspendResumeNotification`（同时兼容 S3 睡眠与 Modern Standby），唤醒后延迟重连、下发配置并读回校验。
  - **插电 / 电池自动切换场景**（可选开启）。
  - **一键开机静默自启**：通过 Windows 计划任务 XML 注册高权限登录自启（支持电池下启动、断电不终止、取消 72 小时超时限制）。
- **硬件安全保护**：
  - 严格限制 EC 写入地址白名单（拦截任何非控制类/只读寄存器写入）。
  - EC 固件前缀校验（`17KKIMS*`）：若在其他型号笔记本上运行，自动进入**只读保护模式**避免误写。
- **命令行 (CLI) 与无真机调试 (`--demo`)**：支持脚本化控制及离线界面仿真。

## 快速开始

### 1. 图形界面启动（推荐）

双击运行 [启动_Alpha17控制器.bat](启动_Alpha17控制器.bat)（自动请求管理员权限并自动规避 Microsoft Store 的 `WindowsApps` 空壳命令）。

或以管理员身份运行命令：

```powershell
py -3 app.py              # 正常启动
py -3 app.py --minimized  # 静默启动到系统托盘
py -3 app.py --demo       # 无需 MSI 硬件的内存模拟模式
```

### 2. 命令行控制 (`msi_ec.py`)

```powershell
py -3 msi_ec.py status                # 查看当前遥测与 EC 状态
py -3 msi_ec.py status --json         # JSON 格式输出
py -3 msi_ec.py scenario extreme      # 切换极致模式 (extreme|high|balanced|silent|low|eco)
py -3 msi_ec.py boost on              # 开启 Cooler Boost 强冷 (on|off)
py -3 msi_ec.py fan advanced          # 开启高级自定义风扇曲线 (auto|advanced)
py -3 msi_ec.py battery 80            # 设置电池充电上限 (60..100)
```

## 项目结构

| 文件 | 说明 |
| --- | --- |
| [app.py](app.py) | 深色主题 Tkinter GUI、可视化曲线编辑器、托盘与自动化调度 |
| [msi_ec.py](msi_ec.py) | 原生 ACPI-WMI PowerShell 桥接、安全白名单、EC/ACPI 温度解码、仿真客户端与 CLI |
| [hw_tuning.py](hw_tuning.py) | 零依赖 CPU（`powrprof.dll` MHz 频限/睿频策略）与 NVIDIA GPU（`nvml.dll` 核心锁频/防唤醒遥测）控制器 |
| [thermal_guard.py](thermal_guard.py) | 四层智能温控护盾状态机（细腻调速/自动强冷/CPU·GPU 独立细步限频/效能降档与恢复） |
| [power_watch.py](power_watch.py) | 64 位安全 Win32 睡眠/Modern Standby 唤醒与 AC/DC 电源切换监听 |
| [win_utils.py](win_utils.py) | 零依赖 Win32 系统托盘、单实例互斥锁、UAC 提权与计划任务开机自启 |
| [config.py](config.py) | 原子写入 JSON 配置管理、字段校验与风扇曲线预设 |
| [EC_REFERENCE.md](EC_REFERENCE.md) | Alpha 17 C7VF 实测 EC 寄存器映射与 WMI 协议参考 |
| [tests/test_controller.py](tests/test_controller.py) | 自动化单元测试与集成测试 |

## 运行测试

```powershell
py -3 -m unittest discover -s tests -v
```

## 安全提示

- 本工具的 EC 寄存器映射仅在 **MSI Alpha 17 C7VF**（BIOS `E17KKAMS.121` / EC `17KKIMS1.114`）上实测验证。
- 如检测到其他 EC 固件前缀，软件会自动启用只读保护；除非您已逆向确认目标机型的寄存器布局完全一致，否则请勿强行解锁写入。

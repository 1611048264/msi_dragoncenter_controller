# MSI Alpha 17 C7VF EC 寄存器与 WMI 调用文档

> 基于本机实测逆向整理（全只读 diff 定位 + `Set_Data` 写入实测验证）。

## 1. 适用环境

| 项目 | 值 |
| --- | --- |
| 机型 | `Alpha 17 C7VF` (`Micro-Star International Co., Ltd.`) |
| BIOS 版本 | `E17KKAMS.121` (`2024/11/21`) |
| EC 固件版本 | `17KKIMS1.114` (`10/17/2024 15:01:34`) |
| WMI 命名空间 / 类 | `root\wmi` / `MSI_ACPI`（实例 `ACPI\PNP0C14\0_0`） |
| WMI 协议版本 | `2.8`（`Get_WMI` 返回 `01 02 08 ...`） |
| 权限要求 | **管理员权限**（无需任何第三方内核驱动） |

> 注：本机直接枚举 `MSI_System` / `MSI_CPU` / `MSI_VGA` 等静态属性类会返回 `NotImplemented (0x8004100c)`，必须通过 `MSI_ACPI` 的方法调用访问。

---

## 2. `MSI_ACPI` 调用协议

所有方法均使用嵌入式对象 **`Package_32`**（属性 `Bytes` 为 32 字节 `uint8[32]`）：

- 返回缓冲区 `Bytes[0]` 为状态码：`0x01` 表示成功。
- 常用底层方法：

| 方法 | 输入 `Data.Bytes` | 输出 `Data.Bytes` | 说明 |
| --- | --- | --- | --- |
| `Get_EC()` | 无 | `01 81 <ASCII 版本串...>` | 读取 EC 固件版本 |
| `Get_WMI()` | 无 | `01 02 08 ...` | 读取 WMI 协议版本 |
| **`Get_Data(Data)`** | `[addr, 0, ...]` | `[0x01, value, 0, ...]` | **读取 EC RAM 单字节 (`0x00..0xFF`)** |
| **`Set_Data(Data)`** | `[addr, value, 0, ...]` | `[0x01, 0, ...]` | **写入 EC RAM 单字节 (`0x00..0xFF`)** |

其他封装方法（`Get_Temperature` / `Get_Thermal` / `Get_Fan` / `Get_Power` / `Get_AP` / `Get_BIOS` / `Get_Device` / `Get_Debug`）传入 `[sub, 0, ...]`，本质上都是对上述 EC 寄存器分段的只读/写封装。

---

## 3. EC 寄存器映射表（`0x00..0xFF`）

### 3.1 可写控制寄存器

| EC 地址 | 取值 / 位掩码 | 含义与说明 |
| --- | --- | --- |
| **`0xD2`** | `0xC4` / `0xC0` / `0xC1` / `0xC2` | **Shift 主模式**：`0xC4`=极致、`0xC0`=效能高、`0xC1`=均衡/中/静音、`0xC2`=效能低/节能 |
| **`0xD3`** | `0x03` / `0x00` | **超级省电标志**：`0x03`=正常、`0x00`=节能模式 |
| **`0xD6`** | `0x03` / `0x05` | **高功耗档位标志**：`0x03`=极致/效能高、`0x05`=均衡/中/静音/低/节能 |
| **`0xD4`** | `bit 4 (0x10)` / `bit 6 (0x40)` | **风扇模式位掩码**（默认 `0x0D`）：`bit 4`=静音、`bit 6`=高级自定义风扇曲线（`0x4D`） |
| **`0x34`** | `0x00` / `0x01` | **高级风扇曲线联动位**：`0x00`=高级曲线激活、`0x01`=自动 |
| **`0x98`** | `bit 7 (0x80)` | **Cooler Boost 强冷开关**：`0x06`=关、`0x86`=开（修改时保留低 7 位） |
| **`0xD7`** | `0x80 + percent` | **电池充电上限**：60%=`0xBC`、80%=`0xD0`、100%=`0xE4` |

> 坑点提醒：网上老款 MSI 工具常用的 `0xF4` 并非本机风扇模式寄存器。本机实际使用 **`0xD4` + `0x34`**。

#### 运行场景寄存器组合速查表

| 场景 | `0xD2` | `0xD3` | `0xD6` | `0xD4`（静音位） | `0x34` |
| --- | :---: | :---: | :---: | :---: | :---: |
| 极致模式 (`extreme`) | `0xC4` | `0x03` | `0x03` | 清除 `0x10` | 按风扇模式 |
| 效能高 (`high`) | `0xC0` | `0x03` | `0x03` | 清除 `0x10` | 按风扇模式 |
| 均衡 / 效能中 (`balanced`) | `0xC1` | `0x03` | `0x05` | 清除 `0x10` | 按风扇模式 |
| 静音模式 (`silent`) | `0xC1` | `0x03` | `0x05` | 置位 `0x10`、清 `0x40` | `0x01` |
| 效能低 (`low`) | `0xC2` | `0x03` | `0x05` | 清除 `0x10` | 按风扇模式 |
| 节能模式 (`eco`) | `0xC2` | `0x00` | `0x05` | 清除 `0x10` | 按风扇模式 |

### 3.2 自定义风扇曲线表

| 区域 | EC 地址 | 默认值 | 说明 |
| --- | --- | --- | --- |
| CPU 温度节点 | `0x6A..0x70` | `50, 57, 64, 71, 78, 85, 108` | 7 个字节，单位 °C |
| **CPU 转速节点（可写）** | **`0x72..0x77`** | `0, 40, 45, 50, 57, 65` | 6 个字节，范围 `0..150`（%） |
| CPU 滞后温度 | `0x7A..0x7F` | `4, 4, 4, 4, 4, 9` | 6 个字节，降速防抖 |
| GPU 温度节点 | `0x82..0x88` | `55, 60, 65, 70, 75, 80, 98` | 7 个字节，单位 °C |
| **GPU 转速节点（可写）** | **`0x8A..0x8F`** | `0, 48, 55, 62, 68, 77` | 6 个字节，范围 `0..150`（第 1 档为 0 时低温停转） |
| GPU 滞后温度 | `0x92..0x97` | `4, 4, 4, 4, 4, 4` | 6 个字节，降速防抖 |

> 写入曲线后，需同时设置 `0xD4 |= 0x40`（且清除 `0x10`）并将 `0x34 = 0x00` 才会生效。

### 3.3 只读遥测寄存器

| EC 地址 | 类型 | 含义 / 换算 |
| --- | --- | --- |
| `0x31` | uint8 | 充电状态：`0x01`=达上限/待机，`0x03`=充电中 |
| `0x46..0x47` | uint16 LE | 实时充电电流（mA） |
| `0x68` | uint8 | CPU 实时温度（°C） |
| `0x71` | uint8 | CPU 当前目标风扇占空比（%） |
| `0x80` | uint8 | GPU 实时温度（°C） |
| `0xA0..0xBB` | ASCII | EC 固件版本与编译日期 |
| `0xC8..0xC9` | uint16 BE | CPU 风扇转速周期（`0`=停转；否则 `RPM ≈ 478000 / raw`） |
| `0xCA..0xCB` | uint16 BE | GPU 风扇转速周期（`0`=停转；否则 `RPM ≈ 478000 / raw`） |
| `0xED` | uint8 | 充电/电池指示状态 |
| `0xFD` | uint8 | **只读** 实时风扇档位索引（勿写入） |
| `0xF4..0xF9` | 3×uint16 BE | 动态传感器/计数（低 4 位恒为 0，勿写入） |

> 另：实测 Dragon Center 的「电竞模式（Gaming Mode）」不额外修改任何 EC 控制寄存器，仅属于软件层按游戏自动化预设。

---

## 4. 调用方法示例

### 4.1 PowerShell 直接读写（管理员）

```powershell
$pkgClass = [wmiclass]"root\wmi:Package_32"
$acpi = Get-WmiObject -Namespace root\wmi -Class MSI_ACPI

function Read-EC([byte]$addr) {
    $pkg = $pkgClass.CreateInstance()
    $b = New-Object byte[] 32
    $b[0] = $addr
    $pkg.Bytes = $b
    $in = $acpi.GetMethodParameters("Get_Data")
    $in["Data"] = $pkg
    $r = $acpi.InvokeMethod("Get_Data", $in, $null)
    if ($r.Data.Bytes[0] -ne 1) { throw "Read failed: status=$($r.Data.Bytes[0])" }
    return [int]$r.Data.Bytes[1]
}

function Write-EC([byte]$addr, [byte]$val) {
    $pkg = $pkgClass.CreateInstance()
    $b = New-Object byte[] 32
    $b[0] = $addr
    $b[1] = $val
    $pkg.Bytes = $b
    $in = $acpi.GetMethodParameters("Set_Data")
    $in["Data"] = $pkg
    $r = $acpi.InvokeMethod("Set_Data", $in, $null)
    if ($r.Data.Bytes[0] -ne 1) { throw "Write failed: status=$($r.Data.Bytes[0])" }
}

# 示例：读取 CPU 温度与电池上限
Write-Host "CPU Temp: $(Read-EC 0x68) C"
Write-Host ("Battery Limit: 0x{0:X2} ({1}%)" -f (Read-EC 0xD7), ((Read-EC 0xD7) -band 0x7F))

# 示例：设置电池上限 80%
Write-EC 0xD7 (0x80 + 80)

# 示例：开关 Cooler Boost（读-改-写，保留低 7 位）
$r98 = Read-EC 0x98
Write-EC 0x98 ($r98 -bor 0x80)   # 开启
Write-EC 0x98 ($r98 -band 0x7F)  # 关闭
```

### 4.2 Python 调用（复用本仓库 [msi_ec.py](msi_ec.py)）

```python
from msi_ec import MsiEcClient

ec = MsiEcClient()
print("EC:", ec.connect())

# 读取完整状态
st = ec.get_status()
print(f"CPU {st.cpu_temp}°C / {st.cpu_rpm} RPM, GPU {st.gpu_temp}°C / {st.gpu_rpm} RPM")
print(f"场景={st.scenario}, 高级风扇={st.advanced_fan}, 强冷={st.cooler_boost}, 电池上限={st.battery_limit}%")

# 切换运行场景: extreme | high | balanced | silent | low | eco
ec.set_scenario("balanced")

# 设置自定义 6 档风扇曲线（0~150%）并启用高级模式
ec.set_fan_curves([0, 40, 50, 65, 90, 120], [0, 45, 55, 70, 95, 130])
ec.set_fan_mode(True)

# 开关 Cooler Boost
ec.set_cooler_boost(True)
ec.set_cooler_boost(False)

# 设置电池充电上限（60~100）
ec.set_battery_limit(80)

ec.close()
```

---

## 5. 温度与传感器读取方式

在 `Alpha 17 C7VF` 上读取 CPU / GPU 温度有 3 种实测可用方式：

1. **`MSI_ACPI.Get_Temperature(0)` / `Get_Data(0x68, 0x80)`（推荐，与风扇曲线完全同步）**
   - `Get_Temperature(0)` 一次返回 `[0x01, CPU温度, GPU温度, ...]`，等价于读取 `EC[0x68]` 和 `EC[0x80]`。
   - 示例：`01 58 32 00` → CPU `88°C`、GPU `50°C`。
   ```powershell
   $pkg = $pkgClass.CreateInstance()
   $b = New-Object byte[] 32; $b[0] = 0; $pkg.Bytes = $b
   $in = $acpi.GetMethodParameters("Get_Temperature"); $in["Data"] = $pkg
   $r = $acpi.InvokeMethod("Get_Temperature", $in, $null)
   Write-Host ("CPU={0}°C, GPU={1}°C" -f $r.Data.Bytes[1], $r.Data.Bytes[2])
   ```
2. **`nvidia-smi`（无需管理员权限，含 GPU 功耗与频率）**
   ```powershell
   nvidia-smi --query-gpu=temperature.gpu,power.draw,clocks.gr --format=csv,noheader,nounits
   ```
   - 实测返回示例：`51, 9.35, 1095`（`51°C`、`9.35 W`、`1095 MHz`）。
3. **`MSAcpi_ThermalZoneTemperature`（系统通用热区）**
   ```powershell
   Get-CimInstance -Namespace root\wmi -ClassName MSAcpi_ThermalZoneTemperature | ForEach-Object {
       "{0}: {1:F1}°C" -f $_.InstanceName, (($_.CurrentTemperature / 10) - 273.15)
   }
   ```
   - 注：本机 `THRM_0` / `TZ01_0` 实测约为 `99.1°C` / `98.8°C`，口径高于 EC 的 `88°C`；做风扇控制建议以 `EC[0x68]` / `EC[0x80]` 为准。

---

## 6. 睡眠唤醒自动恢复机制

系统从 S3 / Modern Standby 唤醒后，EC 可能重置部分寄存器，且原有 WMI 对象句柄可能失效。推荐流程（已在 [power_watch.py](power_watch.py) 与 [app.py](app.py) 实现）：

1. 隐藏 Win32 窗口监听 `WM_POWERBROADCAST (0x0218)`。
2. 收到 `PBT_APMRESUMEAUTOMATIC (0x0012)` 或 `PBT_APMRESUMESUSPEND (0x0007)` 后延迟 `2~5 秒`（等待 EC 和传感器就绪）。
3. 调用 `ec.reconnect()` 重建 `MSI_ACPI` WMI 对象。
4. 按保存的目标配置调用 `ec.apply_profile(cfg)` 重新写入。
5. 调用 `ec.get_status()` 读回校验。

---

## 7. 安全注意事项

- 严禁向未确认用途的 EC 地址盲写数据，可能导致散热失效或键盘控制器异常。
- 修改位掩码寄存器（`0x98`、`0xD4`）时务必**先读后改再写**，避免覆盖其他未知位。
- `0xFD` 与 `0xF4..0xF9` 属于只读/动态区域，不要写入。

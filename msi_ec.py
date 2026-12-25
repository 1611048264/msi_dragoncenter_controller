"""Pure Python + native Windows ACPI-WMI (MSI_ACPI) EC controller for Alpha 17 C7VF."""

from __future__ import annotations

import argparse
from collections import deque
import ctypes
from dataclasses import dataclass, field
import json
import math
import queue
import subprocess
import sys
import threading
import time
from typing import Deque, Dict, List, Optional, Tuple

# Verified EC register map for MSI Alpha 17 C7VF (BIOS E17KKAMS.121 / EC 17KKIMS1.114)
REG_ADV_FAN_FLAG = 0x34   # 0x00 = advanced fan curve active, 0x01 = auto
REG_CHARGE_STATE = 0x31   # 0x01 = idle/full, 0x03 = charging
REG_CHARGE_CUR_LO = 0x46
REG_CHARGE_CUR_HI = 0x47
REG_CPU_TEMP = 0x68
REG_CPU_CURVE_TEMP = tuple(range(0x6A, 0x71))   # 7 bytes: 50,57,64,71,78,85,108
REG_CPU_FAN_DUTY = 0x71
REG_CPU_CURVE_SPEED = tuple(range(0x72, 0x78))  # 6 bytes: editable 0..150
REG_GPU_TEMP = 0x80
REG_GPU_CURVE_TEMP = tuple(range(0x82, 0x89))   # 7 bytes: 55,60,65,70,75,80,98
REG_GPU_CURVE_SPEED = tuple(range(0x8A, 0x90))  # 6 bytes: editable 0..150
REG_COOLER_BOOST = 0x98   # bit 7 (0x80)
REG_CPU_RPM_HI = 0xC8
REG_CPU_RPM_LO = 0xC9
REG_GPU_RPM_HI = 0xCA
REG_GPU_RPM_LO = 0xCB
REG_SHIFT_MODE = 0xD2     # C4=Extreme, C0=High, C1=Balanced/Mid/Silent, C2=Low/Eco
REG_ECO_FLAG = 0xD3       # 00=Eco, 03=Normal
REG_FAN_MODE = 0xD4       # bit 4 (0x10)=Silent, bit 6 (0x40)=Advanced fan curve
REG_HIGH_POWER = 0xD6     # 03=Extreme/High, 05=Mid/Silent/Low/Eco
REG_BATTERY_LIMIT = 0xD7  # 0x80 + percent (60..100)
REG_FAN_STEP = 0xFD       # read-only current fan step index

# Strict allowlist of verified writable EC registers (never write to unknown/RO registers)
WRITABLE_EC_ADDRS = frozenset(
    [
        REG_ADV_FAN_FLAG,
        REG_COOLER_BOOST,
        REG_SHIFT_MODE,
        REG_ECO_FLAG,
        REG_FAN_MODE,
        REG_HIGH_POWER,
        REG_BATTERY_LIMIT,
    ]
    + list(REG_CPU_CURVE_SPEED)
    + list(REG_GPU_CURVE_SPEED)
)

EXPECTED_EC_PREFIX = "17KKIMS"

DEFAULT_CPU_CURVE = [0, 40, 45, 50, 57, 65]
DEFAULT_GPU_CURVE = [0, 48, 55, 62, 68, 77]
DEFAULT_CPU_TEMPS = [50, 57, 64, 71, 78, 85]
DEFAULT_GPU_TEMPS = [55, 60, 65, 70, 75, 80]

SCENARIOS: Dict[str, Dict[str, object]] = {
    "extreme": {
        "label": "极致模式",
        "desc": "最高功耗释放，适合重度游戏与渲染",
        "d2": 0xC4,
        "d3": 0x03,
        "d6": 0x03,
        "silent": False,
    },
    "high": {
        "label": "效能高",
        "desc": "高功耗释放，略低于极致模式",
        "d2": 0xC0,
        "d3": 0x03,
        "d6": 0x03,
        "silent": False,
    },
    "balanced": {
        "label": "均衡 / 中",
        "desc": "日常性能与噪音均衡",
        "d2": 0xC1,
        "d3": 0x03,
        "d6": 0x05,
        "silent": False,
    },
    "silent": {
        "label": "静音模式",
        "desc": "低噪运行，自动关闭高级自定义风扇曲线",
        "d2": 0xC1,
        "d3": 0x03,
        "d6": 0x05,
        "silent": True,
    },
    "low": {
        "label": "效能低",
        "desc": "限制功耗，降低发热",
        "d2": 0xC2,
        "d3": 0x03,
        "d6": 0x05,
        "silent": False,
    },
    "eco": {
        "label": "节能模式",
        "desc": "超级省电模式，适合离电续航",
        "d2": 0xC2,
        "d3": 0x00,
        "d6": 0x05,
        "silent": False,
    },
}

_JSON_PREFIX = "@@MSI_EC_JSON@@"

_PS_WORKER = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$script:pkgClass = $null
$script:acpi = $null

function Reconnect-Acpi {
    $script:pkgClass = [wmiclass]"root\wmi:Package_32"
    $objs = @(Get-WmiObject -Namespace root\wmi -Class MSI_ACPI)
    if ($objs.Count -eq 0 -or $null -eq $objs[0]) {
        throw "未找到 root\wmi:MSI_ACPI 实例（请确认机型支持且以管理员身份运行）"
    }
    $script:acpi = $objs[0]
}

function Ensure-Acpi {
    if ($null -eq $script:pkgClass -or $null -eq $script:acpi) {
        Reconnect-Acpi
    }
}

function Read-EcByte([byte]$addr) {
    Ensure-Acpi
    $pkg = $script:pkgClass.CreateInstance()
    $b = New-Object byte[] 32
    $b[0] = $addr
    $pkg.Bytes = $b
    $in = $script:acpi.GetMethodParameters("Get_Data")
    $in["Data"] = $pkg
    $r = $script:acpi.InvokeMethod("Get_Data", $in, $null)
    if ($r.Data.Bytes[0] -ne 0x01) {
        throw ("Get_Data failed at 0x{0:X2} status={1}" -f $addr, $r.Data.Bytes[0])
    }
    return [int]$r.Data.Bytes[1]
}

function Write-EcByte([byte]$addr, [byte]$val) {
    Ensure-Acpi
    $pkg = $script:pkgClass.CreateInstance()
    $b = New-Object byte[] 32
    $b[0] = $addr
    $b[1] = $val
    $pkg.Bytes = $b
    $in = $script:acpi.GetMethodParameters("Set_Data")
    $in["Data"] = $pkg
    $r = $script:acpi.InvokeMethod("Set_Data", $in, $null)
    $st = [int]$r.Data.Bytes[0]
    if ($st -ne 1) {
        throw ("Set_Data failed at 0x{0:X2}=0x{1:X2} status={2}" -f $addr, $val, $st)
    }
    return $st
}

function Read-EcInfo {
    Ensure-Acpi
    $r = $script:acpi.Get_EC()
    $bytes = $r.Data.Bytes
    $chars = $bytes[2..29] | Where-Object { $_ -ge 32 -and $_ -le 126 }
    return (-join ($chars | ForEach-Object { [char]$_ })).Trim()
}

function Read-WmiInfo {
    try {
        Ensure-Acpi
        $r = $script:acpi.Get_WMI()
        $bytes = $r.Data.Bytes
        if ($bytes.Length -ge 3 -and $bytes[0] -eq 0x01) {
            return ("{0}.{1}" -f [int]$bytes[1], [int]$bytes[2])
        }
    } catch {
    }
    return ""
}

function Read-AcpiMaxTemp {
    try {
        $zones = @(Get-WmiObject -Namespace root\wmi -Class MSAcpi_ThermalZoneTemperature -ErrorAction Stop)
        $maxC = $null
        foreach ($z in $zones) {
            $c = ([double]$z.CurrentTemperature / 10.0) - 273.15
            if ($c -gt 0 -and $c -lt 130) {
                if ($null -eq $maxC -or $c -gt $maxC) { $maxC = $c }
            }
        }
        if ($null -ne $maxC) { return [math]::Round($maxC, 1) }
    } catch {
    }
    return $null
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    try {
        $req = $line | ConvertFrom-Json
        $op = $req.op
        if ($op -eq 'ping') {
            Ensure-Acpi
            $resp = @{ ok = $true; ec = (Read-EcInfo); wmi = (Read-WmiInfo) }
        } elseif ($op -eq 'reconnect') {
            Reconnect-Acpi
            $resp = @{ ok = $true; ec = (Read-EcInfo); wmi = (Read-WmiInfo) }
        } elseif ($op -eq 'read_many') {
            $vals = @{}
            foreach ($a in $req.addrs) {
                $vals["$a"] = (Read-EcByte ([byte]$a))
            }
            $resp = @{ ok = $true; values = $vals }
            if ($req.include_acpi -eq $true) {
                $resp["acpi_temp"] = (Read-AcpiMaxTemp)
            }
        } elseif ($op -eq 'write_many') {
            foreach ($p in $req.pairs) {
                [void](Write-EcByte ([byte]$p[0]) ([byte]$p[1]))
            }
            $resp = @{ ok = $true }
        } elseif ($op -eq 'exit') {
            $resp = @{ ok = $true }
            [Console]::Out.WriteLine("@@MSI_EC_JSON@@" + ($resp | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
            break
        } else {
            $resp = @{ ok = $false; error = "Unknown op: $op" }
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message }
    }
    [Console]::Out.WriteLine("@@MSI_EC_JSON@@" + ($resp | ConvertTo-Json -Compress -Depth 4))
    [Console]::Out.Flush()
}
"""


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_verified_ec(ec_version: str) -> bool:
    return ec_version.strip().upper().startswith(EXPECTED_EC_PREFIX)


def raw_to_rpm(hi: int, lo: int) -> int:
    val = (hi << 8) | lo
    if val <= 0:
        return 0
    return int(round(478000.0 / val))


def decode_signed_ma(lo: int, hi: int) -> int:
    raw = (lo & 0xFF) | ((hi & 0xFF) << 8)
    # Laptop battery charge/discharge current cannot exceed 32A; >=0x8000 indicates int16 negative
    if raw >= 0x8000:
        return raw - 0x10000
    return raw


def format_charge_state(code: int) -> str:
    if code == 0x03:
        return "充电中"
    if code == 0x01:
        return "待机/满电"
    if code == 0x00:
        return "未充电"
    return f"状态 0x{code:02X}"


def validate_write_pairs(pairs: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    validated: List[Tuple[int, int]] = []
    for addr, val in pairs:
        a = int(addr)
        v = int(val)
        if a not in WRITABLE_EC_ADDRS:
            raise ValueError(f"安全拦截: 禁止写入未授权的 EC 地址 0x{a:02X}")
        if not (0 <= v <= 0xFF):
            raise ValueError(f"无效字节值: 0x{a:02X} = {v}")
        validated.append((a, v))
    return validated


@dataclass
class EcStatus:
    cpu_temp: int = 0
    gpu_temp: int = 0
    cpu_rpm: int = 0
    gpu_rpm: int = 0
    cpu_duty: int = 0
    fan_step: int = 0
    charge_state: int = 0
    charge_ma: int = 0
    battery_limit: int = 60
    cooler_boost: bool = False
    advanced_fan: bool = False
    scenario: str = "balanced"
    d2: int = 0
    d3: int = 0
    d4: int = 0
    d6: int = 0
    r34: int = 1
    r98: int = 0
    cpu_temps: List[int] = field(default_factory=lambda: list(DEFAULT_CPU_TEMPS))
    gpu_temps: List[int] = field(default_factory=lambda: list(DEFAULT_GPU_TEMPS))
    cpu_curve: List[int] = field(default_factory=lambda: list(DEFAULT_CPU_CURVE))
    gpu_curve: List[int] = field(default_factory=lambda: list(DEFAULT_GPU_CURVE))
    fan_mode_mismatch: bool = False
    wmi_version: str = ""
    acpi_temp: Optional[float] = None


_FAST_STATUS_ADDRS = sorted(
    set(
        [
            REG_CHARGE_STATE,
            REG_ADV_FAN_FLAG,
            REG_CHARGE_CUR_LO,
            REG_CHARGE_CUR_HI,
            REG_CPU_TEMP,
            REG_CPU_FAN_DUTY,
            REG_GPU_TEMP,
            REG_COOLER_BOOST,
            REG_CPU_RPM_HI,
            REG_CPU_RPM_LO,
            REG_GPU_RPM_HI,
            REG_GPU_RPM_LO,
            REG_SHIFT_MODE,
            REG_ECO_FLAG,
            REG_FAN_MODE,
            REG_HIGH_POWER,
            REG_BATTERY_LIMIT,
            REG_FAN_STEP,
        ]
    )
)

_CURVE_ADDRS = sorted(
    set(
        list(REG_CPU_CURVE_TEMP[:6])
        + list(REG_CPU_CURVE_SPEED)
        + list(REG_GPU_CURVE_TEMP[:6])
        + list(REG_GPU_CURVE_SPEED)
    )
)

_STATUS_ADDRS = sorted(set(_FAST_STATUS_ADDRS + _CURVE_ADDRS))


def decode_status_from_regs(
    vals: Dict[int, int],
    *,
    cached_cpu_temps: Optional[List[int]] = None,
    cached_gpu_temps: Optional[List[int]] = None,
    cached_cpu_curve: Optional[List[int]] = None,
    cached_gpu_curve: Optional[List[int]] = None,
    wmi_version: str = "",
    acpi_temp: Optional[float] = None,
) -> EcStatus:
    d2 = vals.get(REG_SHIFT_MODE, 0xC1)
    d3 = vals.get(REG_ECO_FLAG, 0x03)
    d4 = vals.get(REG_FAN_MODE, 0x0D)
    d6 = vals.get(REG_HIGH_POWER, 0x05)
    r34 = vals.get(REG_ADV_FAN_FLAG, 0x01)
    r98 = vals.get(REG_COOLER_BOOST, 0x06)
    silent = bool(d4 & 0x10)
    d4_adv = bool(d4 & 0x40)
    r34_adv = r34 == 0x00
    adv = d4_adv and r34_adv
    mismatch = d4_adv != r34_adv

    if d2 == 0xC4:
        scenario = "extreme"
    elif d2 == 0xC0:
        scenario = "high"
    elif d2 == 0xC1:
        scenario = "silent" if silent else "balanced"
    elif d2 == 0xC2:
        scenario = "eco" if d3 == 0x00 else "low"
    else:
        scenario = "balanced"

    raw_limit = vals.get(REG_BATTERY_LIMIT, 0xBC)
    bat_limit = max(50, min(100, raw_limit & 0x7F)) if (raw_limit & 0x80) else 100
    charge_ma = decode_signed_ma(vals.get(REG_CHARGE_CUR_LO, 0), vals.get(REG_CHARGE_CUR_HI, 0))

    has_curves = REG_CPU_CURVE_SPEED[0] in vals
    if has_curves:
        cpu_temps = [vals.get(a, d) for a, d in zip(REG_CPU_CURVE_TEMP[:6], DEFAULT_CPU_TEMPS)]
        gpu_temps = [vals.get(a, d) for a, d in zip(REG_GPU_CURVE_TEMP[:6], DEFAULT_GPU_TEMPS)]
        cpu_curve = [vals.get(a, d) for a, d in zip(REG_CPU_CURVE_SPEED, DEFAULT_CPU_CURVE)]
        gpu_curve = [vals.get(a, d) for a, d in zip(REG_GPU_CURVE_SPEED, DEFAULT_GPU_CURVE)]
    else:
        cpu_temps = list(cached_cpu_temps or DEFAULT_CPU_TEMPS)
        gpu_temps = list(cached_gpu_temps or DEFAULT_GPU_TEMPS)
        cpu_curve = list(cached_cpu_curve or DEFAULT_CPU_CURVE)
        gpu_curve = list(cached_gpu_curve or DEFAULT_GPU_CURVE)

    return EcStatus(
        cpu_temp=vals.get(REG_CPU_TEMP, 0),
        gpu_temp=vals.get(REG_GPU_TEMP, 0),
        cpu_rpm=raw_to_rpm(vals.get(REG_CPU_RPM_HI, 0), vals.get(REG_CPU_RPM_LO, 0)),
        gpu_rpm=raw_to_rpm(vals.get(REG_GPU_RPM_HI, 0), vals.get(REG_GPU_RPM_LO, 0)),
        cpu_duty=vals.get(REG_CPU_FAN_DUTY, 0),
        fan_step=vals.get(REG_FAN_STEP, 0),
        charge_state=vals.get(REG_CHARGE_STATE, 0),
        charge_ma=charge_ma,
        battery_limit=bat_limit,
        cooler_boost=bool(r98 & 0x80),
        advanced_fan=adv,
        scenario=scenario,
        d2=d2,
        d3=d3,
        d4=d4,
        d6=d6,
        r34=r34,
        r98=r98,
        cpu_temps=cpu_temps,
        gpu_temps=gpu_temps,
        cpu_curve=cpu_curve,
        gpu_curve=gpu_curve,
        fan_mode_mismatch=mismatch,
        wmi_version=wmi_version,
        acpi_temp=acpi_temp,
    )


def verify_profile(status: EcStatus, cfg: dict) -> List[str]:
    """Compare readback EcStatus against target profile dict, returning mismatch descriptions."""
    issues: List[str] = []
    target_scenario = str(cfg.get("scenario", "balanced"))
    if target_scenario in SCENARIOS and status.scenario != target_scenario:
        issues.append(f"场景未生效(期望 {target_scenario}, 实测 {status.scenario})")

    target_adv = bool(cfg.get("advanced_fan", False)) and target_scenario != "silent"
    if status.advanced_fan != target_adv:
        issues.append(f"高级曲线状态不符(期望 {target_adv}, 实测 {status.advanced_fan})")
    if status.fan_mode_mismatch:
        issues.append(f"D4/34 寄存器状态不一致(D4={status.d4:02X}, 34={status.r34:02X})")

    target_boost = bool(cfg.get("cooler_boost", False))
    if status.cooler_boost != target_boost:
        issues.append(f"Cooler Boost 不符(期望 {target_boost}, 实测 {status.cooler_boost})")

    target_bat = max(60, min(100, int(cfg.get("battery_limit", 60))))
    if status.battery_limit != target_bat:
        issues.append(f"电池上限不符(期望 {target_bat}%, 实测 {status.battery_limit}%)")

    if target_adv:
        target_cpu = [max(0, min(150, int(x))) for x in cfg.get("cpu_curve", DEFAULT_CPU_CURVE)[:6]]
        target_gpu = [max(0, min(150, int(x))) for x in cfg.get("gpu_curve", DEFAULT_GPU_CURVE)[:6]]
        if len(target_cpu) == 6 and status.cpu_curve != target_cpu:
            issues.append(f"CPU 曲线不符(实测 {status.cpu_curve})")
        if len(target_gpu) == 6 and status.gpu_curve != target_gpu:
            issues.append(f"GPU 曲线不符(实测 {status.gpu_curve})")
    return issues


class MsiEcClient:
    """Thread-safe persistent PowerShell WMI bridge to MSI_ACPI."""

    def __init__(self, io_timeout: float = 8.0, allow_unverified_write: bool = False) -> None:
        self._op_lock = threading.RLock()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._stdout_q: Optional[queue.Queue[Optional[str]]] = None
        self._stderr_tail: Deque[str] = deque(maxlen=20)
        self._io_timeout = float(io_timeout)
        self.allow_unverified_write = bool(allow_unverified_write)
        self.ec_version: str = "Unknown"
        self.wmi_version: str = ""
        self.last_verify_issues: List[str] = []
        self._cached_cpu_temps: Optional[List[int]] = None
        self._cached_gpu_temps: Optional[List[int]] = None
        self._cached_cpu_curve: Optional[List[int]] = None
        self._cached_gpu_curve: Optional[List[int]] = None

    @property
    def is_ec_verified(self) -> bool:
        return is_verified_ec(self.ec_version)

    def connect(self) -> str:
        with self._op_lock:
            with self._lock:
                self._start_locked()
                resp = self._send_locked({"op": "ping"})
                self.ec_version = str(resp.get("ec", "Unknown"))
                self.wmi_version = str(resp.get("wmi", ""))
                return self.ec_version

    def reconnect(self) -> str:
        with self._op_lock:
            with self._lock:
                try:
                    if self._proc is None or self._proc.poll() is not None:
                        self._start_locked()
                    resp = self._send_locked({"op": "reconnect"})
                    self.ec_version = str(resp.get("ec", "Unknown"))
                    self.wmi_version = str(resp.get("wmi", ""))
                    return self.ec_version
                except Exception:
                    self._kill_locked()
                    self._start_locked()
                    resp = self._send_locked({"op": "ping"})
                    self.ec_version = str(resp.get("ec", "Unknown"))
                    self.wmi_version = str(resp.get("wmi", ""))
                    return self.ec_version

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._send_locked({"op": "exit"}, timeout=1.5)
                except Exception:
                    pass
            self._kill_locked()

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._kill_locked()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _PS_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        out_q: queue.Queue[Optional[str]] = queue.Queue()
        stderr_tail: Deque[str] = deque(maxlen=20)

        def read_stdout() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    out_q.put(line)
            except Exception:
                pass
            finally:
                out_q.put(None)

        def read_stderr() -> None:
            assert proc.stderr is not None
            try:
                for line in proc.stderr:
                    stripped = line.strip()
                    if stripped:
                        stderr_tail.append(stripped)
            except Exception:
                pass

        threading.Thread(target=read_stdout, name="MsiEcStdout", daemon=True).start()
        threading.Thread(target=read_stderr, name="MsiEcStderr", daemon=True).start()

        self._proc = proc
        self._stdout_q = out_q
        self._stderr_tail = stderr_tail

    def _kill_locked(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            self._stdout_q = None
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def _send_locked(self, payload: dict, timeout: Optional[float] = None) -> dict:
        if self._proc is None or self._proc.poll() is not None:
            self._start_locked()
        assert self._proc is not None and self._proc.stdin is not None and self._stdout_q is not None
        wait_sec = self._io_timeout if timeout is None else float(timeout)
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except Exception as exc:
            err = " | ".join(self._stderr_tail)
            self._kill_locked()
            raise RuntimeError(f"写入 WMI Worker 失败: {exc} {err}".strip()) from exc

        deadline = time.monotonic() + wait_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill_locked()
                raise TimeoutError(f"WMI 通信超时 ({wait_sec:.1f}s)，已重置后台进程")
            try:
                line = self._stdout_q.get(timeout=remaining)
            except queue.Empty:
                self._kill_locked()
                raise TimeoutError(f"WMI 通信超时 ({wait_sec:.1f}s)，已重置后台进程") from None

            if line is None:
                err = " | ".join(self._stderr_tail)
                self._kill_locked()
                raise RuntimeError(f"WMI worker disconnected. {err}".strip())

            text = line.strip()
            if not text:
                continue
            if text.startswith(_JSON_PREFIX):
                text = text[len(_JSON_PREFIX):]
            elif not text.startswith("{"):
                # Ignore stray PowerShell warning/banner lines on stdout
                continue
            resp = json.loads(text)
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "Unknown WMI error"))
            return resp

    def read_many(self, addrs: List[int]) -> Dict[int, int]:
        with self._lock:
            resp = self._send_locked({"op": "read_many", "addrs": [int(a) for a in addrs]})
            raw = resp.get("values", {})
            return {int(k): int(v) for k, v in raw.items()}

    def _read_many_with_acpi(self, addrs: List[int], include_acpi: bool) -> Tuple[Dict[int, int], Optional[float]]:
        with self._lock:
            payload: Dict[str, object] = {"op": "read_many", "addrs": [int(a) for a in addrs]}
            if include_acpi:
                payload["include_acpi"] = True
            resp = self._send_locked(payload)
            raw = resp.get("values", {})
            vals = {int(k): int(v) for k, v in raw.items()}
            acpi_raw = resp.get("acpi_temp")
            acpi_temp = float(acpi_raw) if isinstance(acpi_raw, (int, float)) else None
            return vals, acpi_temp

    def write_many(self, pairs: List[Tuple[int, int]]) -> None:
        if not self.allow_unverified_write and not self.is_ec_verified:
            raise PermissionError(
                f"只读保护已启用：当前 EC 固件 '{self.ec_version}' 不是已验证的 {EXPECTED_EC_PREFIX}* 系列。"
            )
        validated = validate_write_pairs(pairs)
        with self._lock:
            self._send_locked({"op": "write_many", "pairs": [[a, v] for a, v in validated]})

    def get_status(self, include_curves: bool = True, include_acpi: bool = False) -> EcStatus:
        with self._op_lock:
            need_curves = include_curves or self._cached_cpu_curve is None
            addrs = _STATUS_ADDRS if need_curves else _FAST_STATUS_ADDRS
            vals, acpi_temp = self._read_many_with_acpi(addrs, include_acpi=include_acpi)
            st = decode_status_from_regs(
                vals,
                cached_cpu_temps=self._cached_cpu_temps,
                cached_gpu_temps=self._cached_gpu_temps,
                cached_cpu_curve=self._cached_cpu_curve,
                cached_gpu_curve=self._cached_gpu_curve,
                wmi_version=self.wmi_version,
                acpi_temp=acpi_temp,
            )
            if need_curves:
                self._cached_cpu_temps = list(st.cpu_temps)
                self._cached_gpu_temps = list(st.gpu_temps)
                self._cached_cpu_curve = list(st.cpu_curve)
                self._cached_gpu_curve = list(st.gpu_curve)
            return st

    def set_scenario(self, mode: str) -> None:
        if mode not in SCENARIOS:
            raise ValueError(f"Unknown scenario: {mode}")
        spec = SCENARIOS[mode]
        with self._op_lock:
            cur = self.read_many([REG_FAN_MODE])
            d4 = cur[REG_FAN_MODE]
            if spec["silent"]:
                d4 = (d4 | 0x10) & ~0x40  # silent mode uses auto fan
            else:
                d4 = d4 & ~0x10
            pairs = [
                (REG_SHIFT_MODE, int(spec["d2"])),
                (REG_ECO_FLAG, int(spec["d3"])),
                (REG_HIGH_POWER, int(spec["d6"])),
                (REG_FAN_MODE, d4),
            ]
            if spec["silent"]:
                pairs.append((REG_ADV_FAN_FLAG, 0x01))
            self.write_many(pairs)

    def set_cooler_boost(self, enabled: bool) -> None:
        with self._op_lock:
            cur = self.read_many([REG_COOLER_BOOST])[REG_COOLER_BOOST]
            val = (cur | 0x80) if enabled else (cur & 0x7F)
            self.write_many([(REG_COOLER_BOOST, val)])

    def set_fan_mode(self, advanced: bool) -> None:
        with self._op_lock:
            cur = self.read_many([REG_FAN_MODE])[REG_FAN_MODE]
            if advanced:
                d4 = (cur | 0x40) & ~0x10
                flag34 = 0x00
            else:
                d4 = cur & ~0x40
                flag34 = 0x01
            self.write_many([(REG_FAN_MODE, d4), (REG_ADV_FAN_FLAG, flag34)])

    def set_fan_curves(self, cpu_speeds: List[int], gpu_speeds: List[int]) -> None:
        if len(cpu_speeds) != 6 or len(gpu_speeds) != 6:
            raise ValueError("Fan curves must have exactly 6 points")
        with self._op_lock:
            cpu_clamped = [max(0, min(150, int(s))) for s in cpu_speeds]
            gpu_clamped = [max(0, min(150, int(s))) for s in gpu_speeds]
            pairs: List[Tuple[int, int]] = []
            for addr, spd in zip(REG_CPU_CURVE_SPEED, cpu_clamped):
                pairs.append((addr, spd))
            for addr, spd in zip(REG_GPU_CURVE_SPEED, gpu_clamped):
                pairs.append((addr, spd))
            self.write_many(pairs)
            self._cached_cpu_curve = list(cpu_clamped)
            self._cached_gpu_curve = list(gpu_clamped)

    def set_battery_limit(self, percent: int) -> None:
        with self._op_lock:
            pct = max(60, min(100, int(percent)))
            self.write_many([(REG_BATTERY_LIMIT, 0x80 + pct)])

    def apply_profile(self, cfg: dict, retries: int = 1) -> EcStatus:
        """Atomically apply full saved profile, read back status, and retry once if EC mismatched."""
        with self._op_lock:
            scenario = str(cfg.get("scenario", "balanced"))
            if scenario not in SCENARIOS:
                scenario = "balanced"
            advanced = bool(cfg.get("advanced_fan", False))
            cooler_boost = bool(cfg.get("cooler_boost", False))
            battery_limit = max(60, min(100, int(cfg.get("battery_limit", 60))))
            cpu_curve = [max(0, min(150, int(x))) for x in cfg.get("cpu_curve", DEFAULT_CPU_CURVE)[:6]]
            gpu_curve = [max(0, min(150, int(x))) for x in cfg.get("gpu_curve", DEFAULT_GPU_CURVE)[:6]]

            attempts = max(1, int(retries) + 1)
            st = EcStatus()
            for attempt in range(attempts):
                self.set_scenario(scenario)
                if scenario != "silent":
                    if advanced and len(cpu_curve) == 6 and len(gpu_curve) == 6:
                        self.set_fan_curves(cpu_curve, gpu_curve)
                    self.set_fan_mode(advanced)
                self.set_cooler_boost(cooler_boost)
                self.set_battery_limit(battery_limit)
                time.sleep(0.25)
                st = self.get_status(include_curves=True)
                issues = verify_profile(st, cfg)
                self.last_verify_issues = issues
                if not issues:
                    return st
                if attempt + 1 < attempts:
                    time.sleep(0.3)
            return st


class MockEcClient:
    """In-memory Alpha 17 C7VF EC simulator for --demo UI testing without MSI hardware."""

    def __init__(self) -> None:
        self._op_lock = threading.RLock()
        self.allow_unverified_write = True
        self.ec_version = "17KKIMS1.114 (DEMO)"
        self.wmi_version = "2.8"
        self.last_verify_issues: List[str] = []
        self._t0 = time.monotonic()
        self._regs: Dict[int, int] = {
            REG_CHARGE_STATE: 0x01,
            REG_ADV_FAN_FLAG: 0x01,
            REG_CHARGE_CUR_LO: 0x00,
            REG_CHARGE_CUR_HI: 0x00,
            REG_CPU_TEMP: 58,
            REG_CPU_FAN_DUTY: 42,
            REG_GPU_TEMP: 49,
            REG_COOLER_BOOST: 0x06,
            REG_CPU_RPM_HI: 0x00,
            REG_CPU_RPM_LO: 0xD0,
            REG_GPU_RPM_HI: 0x00,
            REG_GPU_RPM_LO: 0x00,
            REG_SHIFT_MODE: 0xC1,
            REG_ECO_FLAG: 0x03,
            REG_FAN_MODE: 0x0D,
            REG_HIGH_POWER: 0x05,
            REG_BATTERY_LIMIT: 0x80 + 80,
            REG_FAN_STEP: 2,
        }
        for a, t in zip(REG_CPU_CURVE_TEMP[:6], DEFAULT_CPU_TEMPS):
            self._regs[a] = t
        for a, s in zip(REG_CPU_CURVE_SPEED, DEFAULT_CPU_CURVE):
            self._regs[a] = s
        for a, t in zip(REG_GPU_CURVE_TEMP[:6], DEFAULT_GPU_TEMPS):
            self._regs[a] = t
        for a, s in zip(REG_GPU_CURVE_SPEED, DEFAULT_GPU_CURVE):
            self._regs[a] = s

    @property
    def is_ec_verified(self) -> bool:
        return True

    def connect(self) -> str:
        return self.ec_version

    def reconnect(self) -> str:
        return self.ec_version

    def close(self) -> None:
        pass

    def read_many(self, addrs: List[int]) -> Dict[int, int]:
        with self._op_lock:
            self._tick_simulation()
            return {int(a): self._regs.get(int(a), 0) for a in addrs}

    def write_many(self, pairs: List[Tuple[int, int]]) -> None:
        validated = validate_write_pairs(pairs)
        with self._op_lock:
            for a, v in validated:
                self._regs[a] = v

    def _tick_simulation(self) -> None:
        dt = time.monotonic() - self._t0
        boost = bool(self._regs[REG_COOLER_BOOST] & 0x80)
        d2 = self._regs[REG_SHIFT_MODE]
        base_cpu = 74 if d2 == 0xC4 else (68 if d2 == 0xC0 else (56 if d2 == 0xC1 else 48))
        base_gpu = 64 if d2 == 0xC4 else (58 if d2 == 0xC0 else (48 if d2 == 0xC1 else 42))
        if boost:
            base_cpu -= 10
            base_gpu -= 8
        cpu_temp = max(38, min(95, int(round(base_cpu + 5 * math.sin(dt * 0.45)))))
        gpu_temp = max(34, min(88, int(round(base_gpu + 4 * math.cos(dt * 0.35)))))
        self._regs[REG_CPU_TEMP] = cpu_temp
        self._regs[REG_GPU_TEMP] = gpu_temp

        # Determine active bracket & duty
        cpu_temps = [self._regs[a] for a in REG_CPU_CURVE_TEMP[:6]]
        cpu_speeds = [self._regs[a] for a in REG_CPU_CURVE_SPEED]
        gpu_temps = [self._regs[a] for a in REG_GPU_CURVE_TEMP[:6]]
        gpu_speeds = [self._regs[a] for a in REG_GPU_CURVE_SPEED]

        step = 0
        for idx, t in enumerate(cpu_temps):
            if cpu_temp >= t:
                step = idx
        self._regs[REG_FAN_STEP] = step

        adv = bool(self._regs[REG_FAN_MODE] & 0x40) and self._regs[REG_ADV_FAN_FLAG] == 0x00
        if boost:
            cpu_duty, gpu_duty = 150, 150
        elif adv:
            cpu_duty = cpu_speeds[step]
            g_step = 0
            for idx, t in enumerate(gpu_temps):
                if gpu_temp >= t:
                    g_step = idx
            gpu_duty = gpu_speeds[g_step]
        else:
            cpu_duty = DEFAULT_CPU_CURVE[step]
            gpu_duty = DEFAULT_GPU_CURVE[min(step, 5)]

        self._regs[REG_CPU_FAN_DUTY] = cpu_duty
        cpu_rpm = 0 if cpu_duty <= 0 else int(1200 + cpu_duty * 32)
        gpu_rpm = 0 if gpu_duty <= 0 else int(1100 + gpu_duty * 31)
        cpu_raw = 0 if cpu_rpm <= 0 else max(1, int(round(478000.0 / cpu_rpm)))
        gpu_raw = 0 if gpu_rpm <= 0 else max(1, int(round(478000.0 / gpu_rpm)))
        self._regs[REG_CPU_RPM_HI] = (cpu_raw >> 8) & 0xFF
        self._regs[REG_CPU_RPM_LO] = cpu_raw & 0xFF
        self._regs[REG_GPU_RPM_HI] = (gpu_raw >> 8) & 0xFF
        self._regs[REG_GPU_RPM_LO] = gpu_raw & 0xFF

    def get_status(self, include_curves: bool = True, include_acpi: bool = False) -> EcStatus:
        vals = self.read_many(_STATUS_ADDRS if include_curves else _FAST_STATUS_ADDRS)
        acpi_temp = round(vals.get(REG_CPU_TEMP, 50) + 9.5, 1) if include_acpi else None
        return decode_status_from_regs(
            vals,
            cached_cpu_temps=[self._regs[a] for a in REG_CPU_CURVE_TEMP[:6]],
            cached_gpu_temps=[self._regs[a] for a in REG_GPU_CURVE_TEMP[:6]],
            cached_cpu_curve=[self._regs[a] for a in REG_CPU_CURVE_SPEED],
            cached_gpu_curve=[self._regs[a] for a in REG_GPU_CURVE_SPEED],
            wmi_version=self.wmi_version,
            acpi_temp=acpi_temp,
        )

    set_scenario = MsiEcClient.set_scenario
    set_cooler_boost = MsiEcClient.set_cooler_boost
    set_fan_mode = MsiEcClient.set_fan_mode
    set_fan_curves = MsiEcClient.set_fan_curves
    set_battery_limit = MsiEcClient.set_battery_limit
    apply_profile = MsiEcClient.apply_profile


def _cli_main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="MSI Alpha 17 C7VF Native ACPI-WMI EC CLI")
    parser.add_argument("--demo", action="store_true", help="使用模拟 EC 客户端（不访问真实硬件）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出状态")
    parser.add_argument("--force-unverified", action="store_true", help="强制允许向未验证的 EC 写入（谨慎使用）")

    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="读取当前 EC 状态")

    p_scen = sub.add_parser("scenario", help="切换运行场景")
    p_scen.add_argument("mode", choices=list(SCENARIOS.keys()))

    p_boost = sub.add_parser("boost", help="开关 Cooler Boost 强冷")
    p_boost.add_argument("state", choices=["on", "off"])

    p_fan = sub.add_parser("fan", help="切换风扇模式")
    p_fan.add_argument("mode", choices=["auto", "advanced"])

    p_bat = sub.add_parser("battery", help="设置电池充电上限 (60..100)")
    p_bat.add_argument("percent", type=int)

    args = parser.parse_args(argv)
    cmd = args.cmd or "status"

    client = MockEcClient() if args.demo else MsiEcClient(allow_unverified_write=args.force_unverified)
    try:
        ec_ver = client.connect()
        if cmd == "scenario":
            client.set_scenario(args.mode)
        elif cmd == "boost":
            client.set_cooler_boost(args.state == "on")
        elif cmd == "fan":
            client.set_fan_mode(args.mode == "advanced")
        elif cmd == "battery":
            client.set_battery_limit(args.percent)

        st = client.get_status(include_curves=True)
        if args.as_json:
            out = {
                "ec_version": ec_ver,
                "wmi_version": st.wmi_version,
                "scenario": st.scenario,
                "cpu_temp": st.cpu_temp,
                "gpu_temp": st.gpu_temp,
                "cpu_rpm": st.cpu_rpm,
                "gpu_rpm": st.gpu_rpm,
                "cpu_duty": st.cpu_duty,
                "fan_step": st.fan_step,
                "cooler_boost": st.cooler_boost,
                "advanced_fan": st.advanced_fan,
                "battery_limit": st.battery_limit,
                "charge_state": st.charge_state,
                "charge_ma": st.charge_ma,
                "cpu_curve": st.cpu_curve,
                "gpu_curve": st.gpu_curve,
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            scen_label = SCENARIOS.get(st.scenario, {}).get("label", st.scenario)
            print(f"EC: {ec_ver} (WMI {st.wmi_version or '--'})")
            print(f"CPU: {st.cpu_temp}°C | {st.cpu_rpm} RPM (占空比 {st.cpu_duty}%, 档位 #{st.fan_step})")
            print(f"GPU: {st.gpu_temp}°C | {st.gpu_rpm} RPM")
            print(
                f"场景: {scen_label} ({st.scenario}) | 高级曲线: {'开' if st.advanced_fan else '关'} | "
                f"Cooler Boost: {'开' if st.cooler_boost else '关'}"
            )
            print(
                f"电池上限: {st.battery_limit}% | 充电状态: {format_charge_state(st.charge_state)} ({st.charge_ma} mA)"
            )
            print(f"CPU 曲线: {st.cpu_curve}  GPU 曲线: {st.gpu_curve}")
        return 0
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(_cli_main())

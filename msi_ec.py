"""Pure Python + native Windows ACPI-WMI (MSI_ACPI) EC controller for Alpha 17 C7VF."""

from __future__ import annotations

import ctypes
import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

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

DEFAULT_CPU_CURVE = [0, 40, 45, 50, 57, 65]
DEFAULT_GPU_CURVE = [0, 48, 55, 62, 68, 77]
DEFAULT_CPU_TEMPS = [50, 57, 64, 71, 78, 85]
DEFAULT_GPU_TEMPS = [55, 60, 65, 70, 75, 80]

SCENARIOS: Dict[str, Dict[str, object]] = {
    "extreme": {
        "label": "极致模式",
        "d2": 0xC4,
        "d3": 0x03,
        "d6": 0x03,
        "silent": False,
    },
    "high": {
        "label": "效能高",
        "d2": 0xC0,
        "d3": 0x03,
        "d6": 0x03,
        "silent": False,
    },
    "balanced": {
        "label": "均衡 / 中",
        "d2": 0xC1,
        "d3": 0x03,
        "d6": 0x05,
        "silent": False,
    },
    "silent": {
        "label": "静音模式",
        "d2": 0xC1,
        "d3": 0x03,
        "d6": 0x05,
        "silent": True,
    },
    "low": {
        "label": "效能低",
        "d2": 0xC2,
        "d3": 0x03,
        "d6": 0x05,
        "silent": False,
    },
    "eco": {
        "label": "节能模式",
        "d2": 0xC2,
        "d3": 0x00,
        "d6": 0x05,
        "silent": False,
    },
}

_PS_WORKER = r"""
$ErrorActionPreference = 'Stop'
$pkgClass = [wmiclass]"root\wmi:Package_32"
$acpi = Get-WmiObject -Namespace root\wmi -Class MSI_ACPI

function Reconnect-Acpi {
    $script:pkgClass = [wmiclass]"root\wmi:Package_32"
    $script:acpi = Get-WmiObject -Namespace root\wmi -Class MSI_ACPI
}

function Read-EcByte([byte]$addr) {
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
    $r = $script:acpi.Get_EC()
    $bytes = $r.Data.Bytes
    $chars = $bytes[2..29] | Where-Object { $_ -ge 32 -and $_ -le 126 }
    return -join ($chars | ForEach-Object { [char]$_ })
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    try {
        $req = $line | ConvertFrom-Json
        $op = $req.op
        if ($op -eq 'ping') {
            $resp = @{ ok = $true; ec = (Read-EcInfo) }
        } elseif ($op -eq 'reconnect') {
            Reconnect-Acpi
            $resp = @{ ok = $true; ec = (Read-EcInfo) }
        } elseif ($op -eq 'read_many') {
            $vals = @{}
            foreach ($a in $req.addrs) {
                $vals["$a"] = (Read-EcByte ([byte]$a))
            }
            $resp = @{ ok = $true; values = $vals }
        } elseif ($op -eq 'write_many') {
            foreach ($p in $req.pairs) {
                [void](Write-EcByte ([byte]$p[0]) ([byte]$p[1]))
            }
            $resp = @{ ok = $true }
        } elseif ($op -eq 'exit') {
            $resp = @{ ok = $true }
            [Console]::Out.WriteLine(($resp | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
            break
        } else {
            $resp = @{ ok = $false; error = "Unknown op: $op" }
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message }
    }
    [Console]::Out.WriteLine(($resp | ConvertTo-Json -Compress -Depth 4))
    [Console]::Out.Flush()
}
"""


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def raw_to_rpm(hi: int, lo: int) -> int:
    val = (hi << 8) | lo
    if val <= 0:
        return 0
    return int(round(478000.0 / val))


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


_STATUS_ADDRS = sorted(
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
        + list(REG_CPU_CURVE_TEMP[:6])
        + list(REG_CPU_CURVE_SPEED)
        + list(REG_GPU_CURVE_TEMP[:6])
        + list(REG_GPU_CURVE_SPEED)
    )
)


class MsiEcClient:
    """Thread-safe persistent PowerShell WMI bridge to MSI_ACPI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self.ec_version: str = "Unknown"

    def connect(self) -> str:
        with self._lock:
            self._start_locked()
            resp = self._send_locked({"op": "ping"})
            self.ec_version = str(resp.get("ec", "Unknown"))
            return self.ec_version

    def reconnect(self) -> str:
        with self._lock:
            try:
                if self._proc is None or self._proc.poll() is not None:
                    self._start_locked()
                resp = self._send_locked({"op": "reconnect"})
                self.ec_version = str(resp.get("ec", "Unknown"))
                return self.ec_version
            except Exception:
                self._kill_locked()
                self._start_locked()
                resp = self._send_locked({"op": "ping"})
                self.ec_version = str(resp.get("ec", "Unknown"))
                return self.ec_version

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._send_locked({"op": "exit"})
                except Exception:
                    pass
            self._kill_locked()

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _PS_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            creationflags=creationflags,
        )

    def _kill_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=2)
            except Exception:
                pass
            self._proc = None

    def _send_locked(self, payload: dict) -> dict:
        if self._proc is None or self._proc.poll() is not None:
            self._start_locked()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = ""
            if self._proc.stderr is not None:
                err = self._proc.stderr.read().strip()
            self._kill_locked()
            raise RuntimeError(f"WMI worker disconnected. {err}".strip())
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "Unknown WMI error"))
        return resp

    def read_many(self, addrs: List[int]) -> Dict[int, int]:
        with self._lock:
            resp = self._send_locked({"op": "read_many", "addrs": addrs})
            raw = resp.get("values", {})
            return {int(k): int(v) for k, v in raw.items()}

    def write_many(self, pairs: List[tuple[int, int]]) -> None:
        with self._lock:
            self._send_locked({"op": "write_many", "pairs": [[int(a), int(v)] for a, v in pairs]})

    def get_status(self) -> EcStatus:
        vals = self.read_many(_STATUS_ADDRS)
        d2 = vals.get(REG_SHIFT_MODE, 0xC1)
        d3 = vals.get(REG_ECO_FLAG, 0x03)
        d4 = vals.get(REG_FAN_MODE, 0x0D)
        d6 = vals.get(REG_HIGH_POWER, 0x05)
        r34 = vals.get(REG_ADV_FAN_FLAG, 0x01)
        r98 = vals.get(REG_COOLER_BOOST, 0x06)
        silent = bool(d4 & 0x10)
        adv = bool(d4 & 0x40)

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
        charge_ma = vals.get(REG_CHARGE_CUR_LO, 0) | (vals.get(REG_CHARGE_CUR_HI, 0) << 8)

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
            cpu_temps=[vals.get(a, d) for a, d in zip(REG_CPU_CURVE_TEMP[:6], DEFAULT_CPU_TEMPS)],
            gpu_temps=[vals.get(a, d) for a, d in zip(REG_GPU_CURVE_TEMP[:6], DEFAULT_GPU_TEMPS)],
            cpu_curve=[vals.get(a, d) for a, d in zip(REG_CPU_CURVE_SPEED, DEFAULT_CPU_CURVE)],
            gpu_curve=[vals.get(a, d) for a, d in zip(REG_GPU_CURVE_SPEED, DEFAULT_GPU_CURVE)],
        )

    def set_scenario(self, mode: str) -> None:
        if mode not in SCENARIOS:
            raise ValueError(f"Unknown scenario: {mode}")
        spec = SCENARIOS[mode]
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
        cur = self.read_many([REG_COOLER_BOOST])[REG_COOLER_BOOST]
        val = (cur | 0x80) if enabled else (cur & 0x7F)
        self.write_many([(REG_COOLER_BOOST, val)])

    def set_fan_mode(self, advanced: bool) -> None:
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
        pairs: List[tuple[int, int]] = []
        for addr, spd in zip(REG_CPU_CURVE_SPEED, cpu_speeds):
            pairs.append((addr, max(0, min(150, int(spd)))))
        for addr, spd in zip(REG_GPU_CURVE_SPEED, gpu_speeds):
            pairs.append((addr, max(0, min(150, int(spd)))))
        self.write_many(pairs)

    def set_battery_limit(self, percent: int) -> None:
        pct = max(60, min(100, int(percent)))
        self.write_many([(REG_BATTERY_LIMIT, 0x80 + pct)])

    def apply_profile(self, cfg: dict) -> EcStatus:
        """Apply full saved profile and read back status to verify."""
        scenario = str(cfg.get("scenario", "balanced"))
        advanced = bool(cfg.get("advanced_fan", False))
        cooler_boost = bool(cfg.get("cooler_boost", False))
        battery_limit = int(cfg.get("battery_limit", 60))
        cpu_curve = [int(x) for x in cfg.get("cpu_curve", DEFAULT_CPU_CURVE)]
        gpu_curve = [int(x) for x in cfg.get("gpu_curve", DEFAULT_GPU_CURVE)]

        self.set_scenario(scenario)
        if scenario != "silent":
            if advanced:
                self.set_fan_curves(cpu_curve, gpu_curve)
            self.set_fan_mode(advanced)
        self.set_cooler_boost(cooler_boost)
        self.set_battery_limit(battery_limit)
        time.sleep(0.25)
        return self.get_status()

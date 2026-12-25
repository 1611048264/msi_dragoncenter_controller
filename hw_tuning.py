"""Zero-dependency independent CPU (powrprof.dll) and NVIDIA GPU (nvml.dll / nvidia-smi) fine tuners."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from typing import Any, Dict, List, Optional, Tuple
import uuid

# Fine-grained frequency ladders (0 = unlimited / default boost)
CPU_FREQ_PRESETS_MHZ: Tuple[int, ...] = (0, 5000, 4600, 4200, 3800, 3400, 3000, 2600)
GPU_FREQ_PRESETS_MHZ: Tuple[int, ...] = (0, 2400, 2200, 2000, 1800, 1600, 1400, 1200)

# Windows SUB_PROCESSOR -> PERFBOOSTMODE values
CPU_BOOST_MODES: Dict[int, str] = {
    2: "积极 (默认)",
    4: "高效积极",
    3: "高效启用",
    1: "启用",
    0: "禁用睿频",
}


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(guid_str: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(guid_str).bytes_le)


_SUB_PROCESSOR = _make_guid("54533251-82be-4824-96c1-47b60b740d00")
_PROCTHROTTLEMAX = _make_guid("bc5038f7-23e0-4960-96da-33abaf5935ec")
_PROCFREQMAX = _make_guid("75b0ae3f-bce0-45a7-8c89-c9611c25e100")
_PERFBOOSTMODE = _make_guid("be337238-0d82-4146-a960-4f3749d470c7")


@dataclass
class CpuTuneState:
    freq_cap_mhz: int = 0       # 0 = unlimited
    boost_mode: int = 2         # 2 = Aggressive
    throttle_max_pct: int = 100


@dataclass
class GpuTelemetry:
    name: str = ""
    temp_c: int = 0
    power_w: float = 0.0
    graphics_mhz: int = 0
    mem_mhz: int = 0
    max_clock_mhz: int = 0
    locked_max_mhz: int = 0     # 0 = unlimited
    thermal_throttling: bool = False
    throttle_label: str = ""


class CpuPowerController:
    """Native powrprof.dll independent CPU frequency cap (MHz), boost mode, and throttle cap."""

    def __init__(self, *, demo: bool = False) -> None:
        self._demo = demo
        self._pp: Any = None
        self._k32: Any = None
        self._demo_state = CpuTuneState()

        # Saved original OS AC/DC values before temporary guard overrides
        self._baseline_freq: Optional[Tuple[int, int]] = None
        self._baseline_throttle: Optional[Tuple[int, int]] = None
        self._guard_freq_active = False
        self._guard_throttle_active = False
        self.current_freq_cap_mhz: int = 0
        self.current_boost_mode: int = 2
        self.current_throttle_pct: int = 100

        if not demo:
            try:
                pp = ctypes.WinDLL("powrprof", use_last_error=True)
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                pp.PowerGetActiveScheme.argtypes = [wintypes.HKEY, ctypes.POINTER(ctypes.POINTER(_GUID))]
                pp.PowerGetActiveScheme.restype = wintypes.DWORD
                pp.PowerSetActiveScheme.argtypes = [wintypes.HKEY, ctypes.POINTER(_GUID)]
                pp.PowerSetActiveScheme.restype = wintypes.DWORD
                pp.PowerReadACValueIndex.argtypes = [
                    wintypes.HKEY, ctypes.POINTER(_GUID), ctypes.POINTER(_GUID),
                    ctypes.POINTER(_GUID), ctypes.POINTER(wintypes.DWORD),
                ]
                pp.PowerReadACValueIndex.restype = wintypes.DWORD
                pp.PowerReadDCValueIndex.argtypes = pp.PowerReadACValueIndex.argtypes
                pp.PowerReadDCValueIndex.restype = wintypes.DWORD
                pp.PowerWriteACValueIndex.argtypes = [
                    wintypes.HKEY, ctypes.POINTER(_GUID), ctypes.POINTER(_GUID),
                    ctypes.POINTER(_GUID), wintypes.DWORD,
                ]
                pp.PowerWriteACValueIndex.restype = wintypes.DWORD
                pp.PowerWriteDCValueIndex.argtypes = pp.PowerWriteACValueIndex.argtypes
                pp.PowerWriteDCValueIndex.restype = wintypes.DWORD
                k32.LocalFree.argtypes = [wintypes.HLOCAL]
                k32.LocalFree.restype = wintypes.HLOCAL
                self._pp = pp
                self._k32 = k32
                st = self.read_state()
                self.current_freq_cap_mhz = st.freq_cap_mhz
                self.current_boost_mode = st.boost_mode
                self.current_throttle_pct = st.throttle_max_pct
            except Exception:
                self._pp = None

    @property
    def available(self) -> bool:
        return self._demo or self._pp is not None

    @property
    def is_throttle_clamped(self) -> bool:
        return self._guard_throttle_active

    def _read_setting_pair(self, setting_guid: _GUID) -> Optional[Tuple[int, int]]:
        if self._pp is None or self._k32 is None:
            return None
        scheme_ptr = ctypes.POINTER(_GUID)()
        if self._pp.PowerGetActiveScheme(None, ctypes.byref(scheme_ptr)) != 0 or not scheme_ptr:
            return None
        try:
            ac = wintypes.DWORD(0)
            dc = wintypes.DWORD(0)
            rc1 = self._pp.PowerReadACValueIndex(
                None, scheme_ptr, ctypes.byref(_SUB_PROCESSOR), ctypes.byref(setting_guid), ctypes.byref(ac)
            )
            rc2 = self._pp.PowerReadDCValueIndex(
                None, scheme_ptr, ctypes.byref(_SUB_PROCESSOR), ctypes.byref(setting_guid), ctypes.byref(dc)
            )
            if rc1 != 0 and rc2 != 0:
                return None
            return int(ac.value), int(dc.value if rc2 == 0 else ac.value)
        finally:
            self._k32.LocalFree(scheme_ptr)

    def _write_setting_pair(self, setting_guid: _GUID, ac_val: int, dc_val: int) -> bool:
        if self._pp is None or self._k32 is None:
            return False
        scheme_ptr = ctypes.POINTER(_GUID)()
        if self._pp.PowerGetActiveScheme(None, ctypes.byref(scheme_ptr)) != 0 or not scheme_ptr:
            return False
        try:
            rc1 = self._pp.PowerWriteACValueIndex(
                None, scheme_ptr, ctypes.byref(_SUB_PROCESSOR), ctypes.byref(setting_guid), int(ac_val)
            )
            rc2 = self._pp.PowerWriteDCValueIndex(
                None, scheme_ptr, ctypes.byref(_SUB_PROCESSOR), ctypes.byref(setting_guid), int(dc_val)
            )
            rc3 = self._pp.PowerSetActiveScheme(None, scheme_ptr)
            return rc1 == 0 and rc2 == 0 and rc3 == 0
        finally:
            self._k32.LocalFree(scheme_ptr)

    def read_state(self) -> CpuTuneState:
        if self._demo:
            return CpuTuneState(
                freq_cap_mhz=self._demo_state.freq_cap_mhz,
                boost_mode=self._demo_state.boost_mode,
                throttle_max_pct=self._demo_state.throttle_max_pct,
            )
        freq = self._read_setting_pair(_PROCFREQMAX)
        boost = self._read_setting_pair(_PERFBOOSTMODE)
        throt = self._read_setting_pair(_PROCTHROTTLEMAX)
        return CpuTuneState(
            freq_cap_mhz=freq[0] if freq else 0,
            boost_mode=boost[0] if boost else 2,
            throttle_max_pct=throt[0] if throt else 100,
        )

    def set_freq_cap(self, max_mhz: int, *, by_guard: bool = False) -> bool:
        val = 0 if int(max_mhz) <= 0 else max(1500, min(6000, int(max_mhz)))
        if self._demo:
            if by_guard and not self._guard_freq_active:
                self._baseline_freq = (self._demo_state.freq_cap_mhz, self._demo_state.freq_cap_mhz)
            self._demo_state.freq_cap_mhz = val
            self.current_freq_cap_mhz = val
            self._guard_freq_active = by_guard and (val != (self._baseline_freq[0] if self._baseline_freq else 0))
            if not by_guard:
                self._baseline_freq = (val, val)
                self._guard_freq_active = False
            return True

        if by_guard and not self._guard_freq_active:
            self._baseline_freq = self._read_setting_pair(_PROCFREQMAX) or (0, 0)
        ok = self._write_setting_pair(_PROCFREQMAX, val, val)
        if ok:
            self.current_freq_cap_mhz = val
            if by_guard:
                base_ac = self._baseline_freq[0] if self._baseline_freq else 0
                self._guard_freq_active = val != base_ac
            else:
                self._baseline_freq = (val, val)
                self._guard_freq_active = False
        return ok

    def set_boost_mode(self, mode: int) -> bool:
        m = max(0, min(5, int(mode)))
        if self._demo:
            self._demo_state.boost_mode = m
            self.current_boost_mode = m
            return True
        ok = self._write_setting_pair(_PERFBOOSTMODE, m, m)
        if ok:
            self.current_boost_mode = m
        return ok

    def set_throttle_clamp(self, clamped: bool, cap_percent: int = 99) -> bool:
        if self._demo:
            if clamped and not self._guard_throttle_active:
                self._baseline_throttle = (self._demo_state.throttle_max_pct, self._demo_state.throttle_max_pct)
            val = max(50, min(99, int(cap_percent))) if clamped else (
                self._baseline_throttle[0] if self._baseline_throttle else 100
            )
            self._demo_state.throttle_max_pct = val
            self.current_throttle_pct = val
            self._guard_throttle_active = bool(clamped)
            return True

        if clamped:
            if not self._guard_throttle_active:
                self._baseline_throttle = self._read_setting_pair(_PROCTHROTTLEMAX) or (100, 100)
            cap = max(50, min(99, int(cap_percent)))
            ok = self._write_setting_pair(_PROCTHROTTLEMAX, cap, cap)
            if ok:
                self.current_throttle_pct = cap
                self._guard_throttle_active = True
            return ok
        else:
            if not self._guard_throttle_active:
                return True
            ac_r, dc_r = self._baseline_throttle if self._baseline_throttle else (100, 100)
            ok = self._write_setting_pair(_PROCTHROTTLEMAX, ac_r, dc_r)
            if ok:
                self.current_throttle_pct = ac_r
                self._guard_throttle_active = False
            return ok

    def restore_guard_overrides(self) -> None:
        if self._guard_throttle_active:
            try:
                self.set_throttle_clamp(False)
            except Exception:
                pass
        if self._guard_freq_active:
            try:
                ac_r, dc_r = self._baseline_freq if self._baseline_freq else (0, 0)
                if self._demo:
                    self._demo_state.freq_cap_mhz = ac_r
                else:
                    self._write_setting_pair(_PROCFREQMAX, ac_r, dc_r)
                self.current_freq_cap_mhz = ac_r
                self._guard_freq_active = False
            except Exception:
                pass


# ------------------------------------------------------------------ NVIDIA NVML GPU Controller

_NVML_SUCCESS = 0
_NVML_TEMP_GPU = 0
_NVML_CLOCK_GRAPHICS = 0
_NVML_CLOCK_MEM = 2
_NVML_THROTTLE_SW_THERMAL = 0x0000000000000020
_NVML_THROTTLE_HW_THERMAL = 0x0000000000000040
_NVML_THROTTLE_HW_POWER_BRAKE = 0x0000000000000080


def _load_nvml_dll() -> Any:
    candidates = [
        "nvml.dll",
        str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvml.dll"),
        r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll",
    ]
    for path in candidates:
        try:
            return ctypes.WinDLL(path)
        except Exception:
            continue
    return None


class GpuClockController:
    """Official NVIDIA NVML (with nvidia-smi fallback) independent GPU clock cap & telemetry."""

    def __init__(self, *, demo: bool = False) -> None:
        self._demo = demo
        self._nvml: Any = None
        self._handle: Optional[ctypes.c_void_p] = None
        self._initialized = False
        self._has_smi = False
        self.gpu_name: str = ""
        self.max_clock_mhz: int = 2505
        self.locked_max_mhz: int = 0
        self._guard_locked_active = False
        self._user_target_mhz: int = 0

        if demo:
            self.gpu_name = "NVIDIA GeForce RTX 4060 Laptop GPU (DEMO)"
            self.max_clock_mhz = 2490
            return

        self._init_nvml()
        if not self._initialized:
            self._probe_smi()

    @property
    def available(self) -> bool:
        return self._demo or self._initialized or self._has_smi

    def _init_nvml(self) -> None:
        lib = _load_nvml_dll()
        if lib is None:
            return
        try:
            init_fn = getattr(lib, "nvmlInit_v2", None) or getattr(lib, "nvmlInit")
            init_fn.argtypes = []
            init_fn.restype = ctypes.c_int
            if init_fn() != _NVML_SUCCESS:
                return

            lib.nvmlShutdown.argtypes = []
            lib.nvmlShutdown.restype = ctypes.c_int

            cnt_fn = getattr(lib, "nvmlDeviceGetCount_v2", None) or getattr(lib, "nvmlDeviceGetCount")
            cnt_fn.argtypes = [ctypes.POINTER(ctypes.c_uint)]
            cnt_fn.restype = ctypes.c_int
            cnt = ctypes.c_uint(0)
            if cnt_fn(ctypes.byref(cnt)) != _NVML_SUCCESS or cnt.value == 0:
                lib.nvmlShutdown()
                return

            hdl_fn = getattr(lib, "nvmlDeviceGetHandleByIndex_v2", None) or getattr(lib, "nvmlDeviceGetHandleByIndex")
            hdl_fn.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            hdl_fn.restype = ctypes.c_int
            hdl = ctypes.c_void_p()
            if hdl_fn(0, ctypes.byref(hdl)) != _NVML_SUCCESS or not hdl.value:
                lib.nvmlShutdown()
                return

            lib.nvmlDeviceGetName.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
            lib.nvmlDeviceGetName.restype = ctypes.c_int
            lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
            lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
            lib.nvmlDeviceGetPowerUsage.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
            lib.nvmlDeviceGetPowerUsage.restype = ctypes.c_int
            lib.nvmlDeviceGetClockInfo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
            lib.nvmlDeviceGetClockInfo.restype = ctypes.c_int
            lib.nvmlDeviceGetMaxClockInfo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
            lib.nvmlDeviceGetMaxClockInfo.restype = ctypes.c_int

            if hasattr(lib, "nvmlDeviceSetGpuLockedClocks"):
                lib.nvmlDeviceSetGpuLockedClocks.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
                lib.nvmlDeviceSetGpuLockedClocks.restype = ctypes.c_int
            if hasattr(lib, "nvmlDeviceResetGpuLockedClocks"):
                lib.nvmlDeviceResetGpuLockedClocks.argtypes = [ctypes.c_void_p]
                lib.nvmlDeviceResetGpuLockedClocks.restype = ctypes.c_int
            if hasattr(lib, "nvmlDeviceGetCurrentClocksThrottleReasons"):
                lib.nvmlDeviceGetCurrentClocksThrottleReasons.argtypes = [
                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulonglong)
                ]
                lib.nvmlDeviceGetCurrentClocksThrottleReasons.restype = ctypes.c_int

            name_buf = ctypes.create_string_buffer(96)
            if lib.nvmlDeviceGetName(hdl, name_buf, 96) == _NVML_SUCCESS:
                self.gpu_name = name_buf.value.decode("utf-8", errors="replace").strip()

            max_clk = ctypes.c_uint(0)
            if lib.nvmlDeviceGetMaxClockInfo(hdl, _NVML_CLOCK_GRAPHICS, ctypes.byref(max_clk)) == _NVML_SUCCESS and max_clk.value > 0:
                self.max_clock_mhz = int(max_clk.value)

            self._nvml = lib
            self._handle = hdl
            self._initialized = True
        except Exception:
            try:
                if lib is not None and hasattr(lib, "nvmlShutdown"):
                    lib.nvmlShutdown()
            except Exception:
                pass

    def _probe_smi(self) -> None:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,clocks.max.gr", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                creationflags=creationflags,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
                self.gpu_name = parts[0]
                if len(parts) > 1 and parts[1].isdigit():
                    self.max_clock_mhz = int(parts[1])
                self._has_smi = True
        except Exception:
            self._has_smi = False

    def get_telemetry(self, *, ec_gpu_temp: int = 1) -> Optional[GpuTelemetry]:
        """Query GPU power/clocks without waking a sleeping Optimus dGPU (skips when EC temp == 0)."""
        if ec_gpu_temp <= 0:
            return None
        if self._demo:
            cap = self.locked_max_mhz if self.locked_max_mhz > 0 else self.max_clock_mhz
            gr = min(cap, 1850 + max(0, (ec_gpu_temp - 45) * 20))
            pwr = round(14.0 + max(0.0, (gr - 900) / 16.0), 1)
            return GpuTelemetry(
                name=self.gpu_name,
                temp_c=ec_gpu_temp,
                power_w=pwr,
                graphics_mhz=gr,
                mem_mhz=8001,
                max_clock_mhz=self.max_clock_mhz,
                locked_max_mhz=self.locked_max_mhz,
                thermal_throttling=ec_gpu_temp >= 87,
            )

        if self._initialized and self._nvml is not None and self._handle is not None:
            lib = self._nvml
            hdl = self._handle
            temp = ctypes.c_uint(0)
            pwr_mw = ctypes.c_uint(0)
            gr = ctypes.c_uint(0)
            mem = ctypes.c_uint(0)
            reasons = ctypes.c_ulonglong(0)
            lib.nvmlDeviceGetTemperature(hdl, _NVML_TEMP_GPU, ctypes.byref(temp))
            lib.nvmlDeviceGetPowerUsage(hdl, ctypes.byref(pwr_mw))
            lib.nvmlDeviceGetClockInfo(hdl, _NVML_CLOCK_GRAPHICS, ctypes.byref(gr))
            lib.nvmlDeviceGetClockInfo(hdl, _NVML_CLOCK_MEM, ctypes.byref(mem))
            if hasattr(lib, "nvmlDeviceGetCurrentClocksThrottleReasons"):
                rc = lib.nvmlDeviceGetCurrentClocksThrottleReasons(hdl, ctypes.byref(reasons))
                if rc != _NVML_SUCCESS:
                    reasons.value = 0
            r_val = int(reasons.value)
            throttling = bool(r_val & (_NVML_THROTTLE_SW_THERMAL | _NVML_THROTTLE_HW_THERMAL | _NVML_THROTTLE_HW_POWER_BRAKE))
            t_label = ""
            if r_val & _NVML_THROTTLE_HW_THERMAL:
                t_label = "HW热锁"
            elif r_val & _NVML_THROTTLE_HW_POWER_BRAKE:
                t_label = "功耗刹车"
            elif r_val & _NVML_THROTTLE_SW_THERMAL:
                t_label = "SW热降频"
            return GpuTelemetry(
                name=self.gpu_name,
                temp_c=int(temp.value),
                power_w=round(pwr_mw.value / 1000.0, 1),
                graphics_mhz=int(gr.value),
                mem_mhz=int(mem.value),
                max_clock_mhz=self.max_clock_mhz,
                locked_max_mhz=self.locked_max_mhz,
                thermal_throttling=throttling,
                throttle_label=t_label,
            )
        return None

    def set_clock_cap(self, max_mhz: int, *, by_guard: bool = False) -> Tuple[bool, str]:
        cap = 0 if int(max_mhz) <= 0 else max(900, min(3200, int(max_mhz)))
        if not by_guard:
            self._user_target_mhz = cap
            self._guard_locked_active = False
        else:
            self._guard_locked_active = cap != self._user_target_mhz

        if self._demo:
            self.locked_max_mhz = cap
            return True, ("已解除 GPU 核心频率限制" if cap == 0 else f"已设置 GPU 核心频率上限: {cap} MHz")

        if self._initialized and self._nvml is not None and self._handle is not None:
            try:
                if cap == 0:
                    if hasattr(self._nvml, "nvmlDeviceResetGpuLockedClocks"):
                        rc = self._nvml.nvmlDeviceResetGpuLockedClocks(self._handle)
                        if rc == _NVML_SUCCESS:
                            self.locked_max_mhz = 0
                            return True, "已解除 GPU 核心频率限制 (NVML)"
                else:
                    if hasattr(self._nvml, "nvmlDeviceSetGpuLockedClocks"):
                        rc = self._nvml.nvmlDeviceSetGpuLockedClocks(self._handle, 210, cap)
                        if rc != _NVML_SUCCESS:
                            rc = self._nvml.nvmlDeviceSetGpuLockedClocks(self._handle, 0, cap)
                        if rc == _NVML_SUCCESS:
                            self.locked_max_mhz = cap
                            return True, f"已设置 GPU 核心频率上限: {cap} MHz (NVML)"
            except Exception:
                pass

        # Fallback to nvidia-smi CLI
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = ["nvidia-smi", "-rgc"] if cap == 0 else ["nvidia-smi", "-lgc", f"210,{cap}"]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, creationflags=creationflags, timeout=5)
            if res.returncode == 0:
                self.locked_max_mhz = cap
                return True, ("已解除 GPU 核心频率限制 (nvidia-smi)" if cap == 0 else f"已设置 GPU 核心频率上限: {cap} MHz (nvidia-smi)")
            err = (res.stderr or res.stdout or "").strip()
            return False, err or f"nvidia-smi 返回码 {res.returncode}"
        except Exception as exc:
            return False, str(exc)

    def restore_guard_overrides(self) -> None:
        if self._guard_locked_active:
            try:
                self.set_clock_cap(self._user_target_mhz, by_guard=False)
            except Exception:
                pass

    def close(self) -> None:
        self.restore_guard_overrides()
        if self._initialized and self._nvml is not None:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass
            self._initialized = False
            self._nvml = None
            self._handle = None

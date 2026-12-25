"""Zero-dependency 64-bit-safe Windows sleep/resume & AC power listener."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import threading
import time
from typing import Callable, Optional

WM_DESTROY = 0x0002
WM_POWERBROADCAST = 0x0218
WM_APP_STOP = 0x8001

PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMPOWERSTATUSCHANGE = 0x000A
PBT_APMRESUMEAUTOMATIC = 0x0012
DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT,
    wintypes.HWND,
    wintypes.UINT,
    WPARAM,
    LPARAM,
)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


@dataclass
class SystemPowerStatus:
    ac_online: Optional[bool] = None
    battery_percent: Optional[int] = None
    charging: bool = False
    no_battery: bool = False
    saver_active: bool = False
    life_seconds: Optional[int] = None


def _setup_win32_apis() -> tuple:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]
    kernel32.GetSystemPowerStatus.restype = wintypes.BOOL

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT

    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM

    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL

    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None

    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = ctypes.c_int

    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL

    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT

    # Modern Standby (S0ix) suspend/resume notification (Windows 8+)
    if hasattr(user32, "RegisterSuspendResumeNotification"):
        user32.RegisterSuspendResumeNotification.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        user32.RegisterSuspendResumeNotification.restype = wintypes.HANDLE
    if hasattr(user32, "UnregisterSuspendResumeNotification"):
        user32.UnregisterSuspendResumeNotification.argtypes = [wintypes.HANDLE]
        user32.UnregisterSuspendResumeNotification.restype = wintypes.BOOL

    return kernel32, user32


_KERNEL32, _USER32 = _setup_win32_apis()


def get_system_power_status() -> SystemPowerStatus:
    """Query native Windows battery percentage and AC online status (zero dependencies)."""
    raw = SYSTEM_POWER_STATUS()
    if not _KERNEL32.GetSystemPowerStatus(ctypes.byref(raw)):
        return SystemPowerStatus()

    ac_online: Optional[bool]
    if raw.ACLineStatus == 1:
        ac_online = True
    elif raw.ACLineStatus == 0:
        ac_online = False
    else:
        ac_online = None

    pct = int(raw.BatteryLifePercent) if raw.BatteryLifePercent <= 100 else None
    life = int(raw.BatteryLifeTime) if raw.BatteryLifeTime != 0xFFFFFFFF else None
    return SystemPowerStatus(
        ac_online=ac_online,
        battery_percent=pct,
        charging=bool(raw.BatteryFlag & 0x08),
        no_battery=bool(raw.BatteryFlag & 0x80),
        saver_active=bool(raw.SystemStatusFlag & 0x01),
        life_seconds=life,
    )


class PowerResumeWatcher:
    """Listens on a hidden 64-bit-safe Win32 window for sleep/Modern Standby resume and AC power changes."""

    def __init__(
        self,
        on_resume: Callable[[int], None],
        on_power_change: Optional[Callable[[bool], None]] = None,
        debounce_sec: float = 2.5,
    ) -> None:
        self._on_resume = on_resume
        self._on_power_change = on_power_change
        self._debounce_sec = float(debounce_sec)
        self._thread: Optional[threading.Thread] = None
        self._hwnd: Optional[int] = None
        self._ready_event = threading.Event()
        self._stop_requested = False
        self._last_event_ts: float = 0.0
        self._last_ac_online: Optional[bool] = get_system_power_status().ac_online
        self._wndproc_ref: Optional[WNDPROC] = None
        self._suspend_notify_handle: Optional[int] = None

    @property
    def hwnd(self) -> Optional[int]:
        return self._hwnd

    def start(self, wait_ready: float = 1.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_requested = False
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run, name="PowerResumeWatcher", daemon=True)
        self._thread.start()
        if wait_ready > 0:
            self._ready_event.wait(timeout=wait_ready)

    def stop(self) -> None:
        self._stop_requested = True
        hwnd = self._hwnd
        if hwnd:
            _USER32.PostMessageW(hwnd, WM_APP_STOP, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        thread_id = _KERNEL32.GetCurrentThreadId()
        hinstance = _KERNEL32.GetModuleHandleW(None)
        class_name = f"Alpha17PowerWatcher_{thread_id}"

        def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_POWERBROADCAST:
                if wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                    now = time.monotonic()
                    if now - self._last_event_ts > self._debounce_sec:
                        self._last_event_ts = now
                        try:
                            self._on_resume(int(wparam))
                        except Exception:
                            pass
                    return 1
                if wparam == PBT_APMPOWERSTATUSCHANGE and self._on_power_change is not None:
                    st = get_system_power_status()
                    if st.ac_online is not None and st.ac_online != self._last_ac_online:
                        self._last_ac_online = st.ac_online
                        try:
                            self._on_power_change(st.ac_online)
                        except Exception:
                            pass
                    return 1
            elif msg == WM_APP_STOP:
                if self._suspend_notify_handle and hasattr(_USER32, "UnregisterSuspendResumeNotification"):
                    try:
                        _USER32.UnregisterSuspendResumeNotification(self._suspend_notify_handle)
                    except Exception:
                        pass
                    self._suspend_notify_handle = None
                _USER32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                _USER32.PostQuitMessage(0)
                return 0
            return int(_USER32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = WNDPROC(wndproc)

        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        atom = _USER32.RegisterClassW(ctypes.byref(wc))

        hwnd = _USER32.CreateWindowExW(
            0, class_name, class_name, 0, 0, 0, 0, 0, None, None, hinstance, None
        )
        self._hwnd = int(hwnd) if hwnd else None

        if self._hwnd and hasattr(_USER32, "RegisterSuspendResumeNotification"):
            try:
                handle = _USER32.RegisterSuspendResumeNotification(
                    self._hwnd, DEVICE_NOTIFY_WINDOW_HANDLE
                )
                self._suspend_notify_handle = int(handle) if handle else None
            except Exception:
                self._suspend_notify_handle = None

        self._ready_event.set()

        if not self._hwnd:
            if atom:
                _USER32.UnregisterClassW(class_name, hinstance)
            return

        if self._stop_requested:
            _USER32.PostMessageW(self._hwnd, WM_APP_STOP, 0, 0)

        msg = wintypes.MSG()
        while _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _USER32.TranslateMessage(ctypes.byref(msg))
            _USER32.DispatchMessageW(ctypes.byref(msg))

        self._hwnd = None
        if atom:
            _USER32.UnregisterClassW(class_name, hinstance)

"""Native zero-dependency Windows utilities: System Tray, Single-Instance, Admin Elevation, Autostart."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from typing import Callable, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from msi_ec import SCENARIOS

# Win32 constants
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP_TRAY = 0x8000 + 10
WM_APP_STOP = 0x8000 + 11
WM_APP_UPDATE = 0x8000 + 12
WM_APP_SHOW = 0x8000 + 13

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MF_STRING = 0x00000000
MF_POPUP = 0x00000010
MF_SEPARATOR = 0x00000800
MF_CHECKED = 0x00000008
MF_UNCHECKED = 0x00000000

TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002

BI_RGB = 0
DIB_RGB_COLORS = 0

ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5

TRAY_WINDOW_CLASS = "Alpha17C7VFController_TrayWnd_v1"
SINGLE_INSTANCE_MUTEX = "Local\\Alpha17C7VFController_SingleInstance_v1"
AUTOSTART_TASK_NAME = "Alpha17C7VFController"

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


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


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


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


def _setup_apis() -> tuple:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
    ]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    user32.SetMenuDefaultItem.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
    user32.CreateIconIndirect.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = wintypes.HINSTANCE

    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, wintypes.LPVOID]
    gdi32.CreateBitmap.restype = wintypes.HBITMAP
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    return kernel32, user32, shell32, gdi32


_KERNEL32, _USER32, _SHELL32, _GDI32 = _setup_apis()


def create_badge_hicon(hex_color: str, boost_ring: bool = False) -> Optional[int]:
    """Generate a crisp 32x32 RGBA HICON in memory (zero dependencies)."""
    size = 32
    color = hex_color.lstrip("#")
    r_acc = int(color[0:2], 16)
    g_acc = int(color[2:4], 16)
    b_acc = int(color[4:6], 16)

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    bits_ptr = ctypes.c_void_p()
    hdc = _USER32.GetDC(None)
    hbm_color = _GDI32.CreateDIBSection(hdc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0)
    _USER32.ReleaseDC(None, hdc)
    if not hbm_color or not bits_ptr.value:
        return None

    # Paint dark rounded tile with glowing accent fan/ring motif
    buf = bytearray(size * size * 4)
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    for y in range(size):
        for x in range(size):
            idx = (y * size + x) * 4
            dx = x - cx
            dy = y - cy
            dist = (dx * dx + dy * dy) ** 0.5
            # Rounded square mask (radius ~6)
            rx = max(0.0, abs(dx) - 10.0)
            ry = max(0.0, abs(dy) - 10.0)
            corner_d = (rx * rx + ry * ry) ** 0.5
            if corner_d > 5.2:
                continue  # transparent
            alpha = 255 if corner_d <= 4.3 else int(255 * max(0.0, (5.2 - corner_d) / 0.9))

            # Background dark slate
            r, g, b = 22, 27, 38
            # Outer accent border
            if corner_d >= 3.2:
                r, g, b = r_acc, g_acc, b_acc
            elif boost_ring and 9.0 <= dist <= 11.2:
                r, g, b = 255, 93, 93
            elif 6.2 <= dist <= 8.8:
                # 3-blade rotor segments
                ang_sector = ((dx >= 0 and dy < 0) or (dx < -1 and dy >= -1 and dx < dy) or (dy > 2 and dx > -3))
                if ang_sector or dist >= 7.6:
                    r, g, b = r_acc, g_acc, b_acc
            elif dist <= 3.6:
                r, g, b = 232, 237, 247

            # BGRA layout
            buf[idx] = b
            buf[idx + 1] = g
            buf[idx + 2] = r
            buf[idx + 3] = alpha

    ctypes.memmove(bits_ptr.value, (ctypes.c_ubyte * len(buf)).from_buffer(buf), len(buf))
    hbm_mask = _GDI32.CreateBitmap(size, size, 1, 1, None)
    icon_info = ICONINFO(fIcon=True, xHotspot=0, yHotspot=0, hbmMask=hbm_mask, hbmColor=hbm_color)
    hicon = _USER32.CreateIconIndirect(ctypes.byref(icon_info))
    _GDI32.DeleteObject(hbm_color)
    if hbm_mask:
        _GDI32.DeleteObject(hbm_mask)
    return int(hicon) if hicon else None


class SingleInstanceLock:
    """Ensures only one Alpha 17 controller runs per Windows desktop session."""

    def __init__(self, mutex_name: str = SINGLE_INSTANCE_MUTEX) -> None:
        self._mutex_name = mutex_name
        self._handle: Optional[int] = None

    def acquire(self) -> bool:
        handle = _KERNEL32.CreateMutexW(None, False, self._mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            if err == ERROR_ACCESS_DENIED:
                return False
            return True  # fail open on unexpected OS error
        if err == ERROR_ALREADY_EXISTS:
            _KERNEL32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        if self._handle:
            _KERNEL32.CloseHandle(self._handle)
            self._handle = None


def notify_existing_instance(window_class: str = TRAY_WINDOW_CLASS) -> bool:
    """Ask an already-running instance's tray window to bring its GUI to front."""
    hwnd = _USER32.FindWindowW(window_class, None)
    if hwnd:
        _USER32.PostMessageW(hwnd, WM_APP_SHOW, 0, 0)
        return True
    return False


def relaunch_as_admin(script_path: Path, extra_args: Optional[List[str]] = None) -> bool:
    """Relaunch the current Python script with UAC elevation ('runas')."""
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    launcher = str(pythonw if pythonw.exists() else exe)
    args = [f'"{script_path}"']
    if extra_args:
        args.extend(f'"{a}"' if " " in a else a for a in extra_args)
    params = " ".join(args)
    ret = _SHELL32.ShellExecuteW(None, "runas", launcher, params, str(script_path.parent), 1)
    return int(ret or 0) > 32


def _resolve_gui_python() -> str:
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return str(pythonw if pythonw.exists() else exe)


def is_autostart_enabled(task_name: str = AUTOSTART_TASK_NAME) -> bool:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", task_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def set_autostart(enabled: bool, script_path: Path, task_name: str = AUTOSTART_TASK_NAME) -> Tuple[bool, str]:
    """Create or delete a HIGHEST-privilege logon Task Scheduler entry (battery-friendly, no 72h limit)."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if not enabled:
        try:
            res = subprocess.run(
                ["schtasks.exe", "/Delete", "/TN", task_name, "/F"],
                capture_output=True,
                text=True,
                creationflags=creationflags,
                timeout=8,
            )
            if res.returncode == 0:
                return True, "已取消开机静默自启计划任务。"
            err = (res.stderr or res.stdout or "").strip()
            if "cannot find" in err.lower() or "找不到" in err:
                return True, "未发现自启计划任务。"
            return False, err or f"退出码 {res.returncode}"
        except Exception as exc:
            return False, str(exc)

    python_exe = _resolve_gui_python()
    args = f'"{script_path}" --minimized'
    workdir = str(script_path.parent)
    user_id = os.environ.get("USERDOMAIN", "")
    username = os.environ.get("USERNAME", "")
    full_user = f"{user_id}\\{username}" if user_id and username else username

    # Task Scheduler XML avoids classic laptop pitfalls:
    # - DisallowStartIfOnBatteries=false (still starts when booting on battery)
    # - StopIfGoingOnBatteries=false (does not kill app when unplugging charger)
    # - ExecutionTimeLimit=PT0S (does not kill app after 72 hours)
    xml_content = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>MSI Alpha 17 C7VF Native ACPI-WMI Controller (Auto-Start)</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      {f'<UserId>{xml_escape(full_user)}</UserId>' if full_user else ''}
      <Delay>PT5S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml_escape(python_exe)}</Command>
      <Arguments>{xml_escape(args)}</Arguments>
      <WorkingDirectory>{xml_escape(workdir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""
    tmp_file: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-16", suffix=".xml", delete=False) as fp:
            fp.write(xml_content)
            tmp_file = Path(fp.name)
        res = subprocess.run(
            ["schtasks.exe", "/Create", "/TN", task_name, "/XML", str(tmp_file), "/F"],
            capture_output=True,
            text=True,
            creationflags=creationflags,
            timeout=10,
        )
        if res.returncode == 0:
            return True, "已注册开机静默自启计划任务（高权限、支持电池启动、不限运行时长）。"
        err = (res.stderr or res.stdout or "").strip()
        return False, err or f"退出码 {res.returncode}"
    except Exception as exc:
        return False, str(exc)
    finally:
        if tmp_file is not None:
            try:
                tmp_file.unlink(missing_ok=True)
            except Exception:
                pass


# Menu command IDs
_CMD_SHOW = 1001
_CMD_BOOST = 1002
_CMD_ADV_FAN = 1003
_CMD_GUARD = 1006
_CMD_REAPPLY = 1004
_CMD_EXIT = 1005
_CMD_SCENARIO_BASE = 1100
_CMD_BAT_60 = 1260
_CMD_BAT_80 = 1280
_CMD_BAT_100 = 1300


class SystemTrayIcon:
    """Native Win32 system tray icon with dynamic icon/tooltip and quick-control context menu."""

    def __init__(
        self,
        *,
        on_show: Callable[[], None],
        on_exit: Callable[[], None],
        on_scenario: Callable[[str], None],
        on_toggle_boost: Callable[[], None],
        on_toggle_adv_fan: Callable[[], None],
        on_battery_limit: Callable[[int], None],
        on_reapply: Callable[[], None],
        on_toggle_guard: Optional[Callable[[], None]] = None,
        window_class: str = TRAY_WINDOW_CLASS,
    ) -> None:
        self._on_show = on_show
        self._on_exit = on_exit
        self._on_scenario = on_scenario
        self._on_toggle_boost = on_toggle_boost
        self._on_toggle_adv_fan = on_toggle_adv_fan
        self._on_battery_limit = on_battery_limit
        self._on_reapply = on_reapply
        self._on_toggle_guard = on_toggle_guard
        self._window_class = window_class

        self._scenario_keys = list(SCENARIOS.keys())
        self._lock = threading.Lock()
        self._tooltip = "Alpha 17 C7VF 控制器"
        self._accent = "#4c8dff"
        self._boost = False
        self._adv_fan = False
        self._guard_enabled = False
        self._scenario = "balanced"
        self._battery_limit = 60

        self._thread: Optional[threading.Thread] = None
        self._hwnd: Optional[int] = None
        self._ready = threading.Event()
        self._stop_requested = False
        self._wndproc_ref: Optional[WNDPROC] = None
        self._icons: Dict[Tuple[str, bool], int] = {}
        self._added = False

    def start(self, wait_ready: float = 1.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_requested = False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="SystemTrayIcon", daemon=True)
        self._thread.start()
        if wait_ready > 0:
            self._ready.wait(timeout=wait_ready)

    def stop(self) -> None:
        self._stop_requested = True
        hwnd = self._hwnd
        if hwnd:
            _USER32.PostMessageW(hwnd, WM_APP_STOP, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def update_state(
        self,
        *,
        tooltip: str,
        accent: str,
        scenario: str,
        cooler_boost: bool,
        advanced_fan: bool,
        battery_limit: int,
        guard_enabled: bool = False,
    ) -> None:
        with self._lock:
            self._tooltip = tooltip[:126]
            self._accent = accent
            self._scenario = scenario
            self._boost = cooler_boost
            self._adv_fan = advanced_fan
            self._battery_limit = battery_limit
            self._guard_enabled = guard_enabled
        hwnd = self._hwnd
        if hwnd:
            _USER32.PostMessageW(hwnd, WM_APP_UPDATE, 0, 0)

    def _get_or_create_icon(self, accent: str, boost: bool) -> Optional[int]:
        key = (accent, boost)
        if key not in self._icons:
            hicon = create_badge_hicon(accent, boost_ring=boost)
            if hicon:
                self._icons[key] = hicon
        return self._icons.get(key)

    def _apply_notify_icon(self, hwnd: int, action: int) -> None:
        with self._lock:
            tip = self._tooltip
            accent = self._accent
            boost = self._boost
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_TIP
        nid.uCallbackMessage = WM_APP_TRAY
        nid.szTip = tip
        hicon = self._get_or_create_icon(accent, boost)
        if hicon:
            nid.uFlags |= NIF_ICON
            nid.hIcon = hicon
        ok = _SHELL32.Shell_NotifyIconW(action, ctypes.byref(nid))
        if action == NIM_ADD and ok:
            self._added = True

    def _delete_notify_icon(self, hwnd: int) -> None:
        if not self._added:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        _SHELL32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        self._added = False

    def _show_context_menu(self, hwnd: int) -> None:
        with self._lock:
            cur_scen = self._scenario
            cur_boost = self._boost
            cur_adv = self._adv_fan
            cur_bat = self._battery_limit
            cur_guard = self._guard_enabled

        menu = _USER32.CreatePopupMenu()
        scen_menu = _USER32.CreatePopupMenu()
        bat_menu = _USER32.CreatePopupMenu()
        try:
            _USER32.AppendMenuW(menu, MF_STRING, _CMD_SHOW, "打开主界面")
            _USER32.SetMenuDefaultItem(menu, _CMD_SHOW, 0)
            _USER32.AppendMenuW(menu, MF_SEPARATOR, 0, None)

            for idx, key in enumerate(self._scenario_keys):
                flags = MF_STRING | (MF_CHECKED if key == cur_scen else MF_UNCHECKED)
                _USER32.AppendMenuW(scen_menu, flags, _CMD_SCENARIO_BASE + idx, str(SCENARIOS[key]["label"]))
            _USER32.AppendMenuW(menu, MF_POPUP, scen_menu, "切换运行场景")

            _USER32.AppendMenuW(
                menu,
                MF_STRING | (MF_CHECKED if cur_boost else MF_UNCHECKED),
                _CMD_BOOST,
                "Cooler Boost 强冷",
            )
            _USER32.AppendMenuW(
                menu,
                MF_STRING | (MF_CHECKED if cur_adv else MF_UNCHECKED),
                _CMD_ADV_FAN,
                "高级自定义风扇曲线",
            )
            if self._on_toggle_guard is not None:
                _USER32.AppendMenuW(
                    menu,
                    MF_STRING | (MF_CHECKED if cur_guard else MF_UNCHECKED),
                    _CMD_GUARD,
                    "智能温控护盾 (防过热降档)",
                )

            for pct, cmd_id, title in (
                (60, _CMD_BAT_60, "60% 最佳保养"),
                (80, _CMD_BAT_80, "80% 平衡保养"),
                (100, _CMD_BAT_100, "100% 长效使用"),
            ):
                flags = MF_STRING | (MF_CHECKED if cur_bat == pct else MF_UNCHECKED)
                _USER32.AppendMenuW(bat_menu, flags, cmd_id, title)
            _USER32.AppendMenuW(menu, MF_POPUP, bat_menu, "电池充电上限")

            _USER32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _USER32.AppendMenuW(menu, MF_STRING, _CMD_REAPPLY, "立即重应用配置")
            _USER32.AppendMenuW(menu, MF_STRING, _CMD_EXIT, "退出程序")

            pt = wintypes.POINT()
            _USER32.GetCursorPos(ctypes.byref(pt))
            _USER32.SetForegroundWindow(hwnd)
            _USER32.TrackPopupMenu(
                menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None
            )
            _USER32.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            _USER32.DestroyMenu(menu)

    def _run(self) -> None:
        hinstance = _KERNEL32.GetModuleHandleW(None)
        wm_taskbar_created = _USER32.RegisterWindowMessageW("TaskbarCreated")

        def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == wm_taskbar_created and wm_taskbar_created != 0:
                self._apply_notify_icon(hwnd, NIM_ADD)
                return 0
            if msg == WM_APP_TRAY:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    try:
                        self._on_show()
                    except Exception:
                        pass
                elif ev == WM_RBUTTONUP:
                    self._show_context_menu(hwnd)
                return 0
            if msg == WM_APP_SHOW:
                try:
                    self._on_show()
                except Exception:
                    pass
                return 0
            if msg == WM_APP_UPDATE:
                self._apply_notify_icon(hwnd, NIM_MODIFY if self._added else NIM_ADD)
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                try:
                    if cmd == _CMD_SHOW:
                        self._on_show()
                    elif cmd == _CMD_BOOST:
                        self._on_toggle_boost()
                    elif cmd == _CMD_ADV_FAN:
                        self._on_toggle_adv_fan()
                    elif cmd == _CMD_GUARD and self._on_toggle_guard is not None:
                        self._on_toggle_guard()
                    elif cmd == _CMD_REAPPLY:
                        self._on_reapply()
                    elif cmd == _CMD_EXIT:
                        self._on_exit()
                    elif cmd == _CMD_BAT_60:
                        self._on_battery_limit(60)
                    elif cmd == _CMD_BAT_80:
                        self._on_battery_limit(80)
                    elif cmd == _CMD_BAT_100:
                        self._on_battery_limit(100)
                    elif _CMD_SCENARIO_BASE <= cmd < _CMD_SCENARIO_BASE + len(self._scenario_keys):
                        self._on_scenario(self._scenario_keys[cmd - _CMD_SCENARIO_BASE])
                except Exception:
                    pass
                return 0
            if msg == WM_APP_STOP:
                self._delete_notify_icon(hwnd)
                _USER32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._delete_notify_icon(hwnd)
                _USER32.PostQuitMessage(0)
                return 0
            return int(_USER32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = WNDPROC(wndproc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = self._window_class
        atom = _USER32.RegisterClassW(ctypes.byref(wc))

        hwnd = _USER32.CreateWindowExW(
            0, self._window_class, "Alpha17Tray", 0, 0, 0, 0, 0, None, None, hinstance, None
        )
        self._hwnd = int(hwnd) if hwnd else None
        if self._hwnd:
            self._apply_notify_icon(self._hwnd, NIM_ADD)
        self._ready.set()

        if not self._hwnd:
            if atom:
                _USER32.UnregisterClassW(self._window_class, hinstance)
            return

        if self._stop_requested:
            _USER32.PostMessageW(self._hwnd, WM_APP_STOP, 0, 0)

        msg = wintypes.MSG()
        while _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _USER32.TranslateMessage(ctypes.byref(msg))
            _USER32.DispatchMessageW(ctypes.byref(msg))

        self._hwnd = None
        for hicon in self._icons.values():
            try:
                _USER32.DestroyIcon(hicon)
            except Exception:
                pass
        self._icons.clear()
        if atom:
            _USER32.UnregisterClassW(self._window_class, hinstance)

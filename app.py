"""Dark-themed Tkinter GUI for MSI Alpha 17 C7VF (native ACPI-WMI, zero third-party deps)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import datetime
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext
from typing import Any, Callable, Dict, List, Optional

from config import (
    FAN_CURVE_PRESETS,
    config_exists,
    load_config,
    save_config,
    sync_config_from_status,
)
from hw_tuning import (
    CPU_BOOST_MODES,
    CPU_FREQ_PRESETS_MHZ,
    GPU_FREQ_PRESETS_MHZ,
    CpuPowerController,
    GpuClockController,
    GpuTelemetry,
)
from msi_ec import (
    DEFAULT_CPU_CURVE,
    DEFAULT_CPU_TEMPS,
    DEFAULT_GPU_CURVE,
    DEFAULT_GPU_TEMPS,
    SCENARIOS,
    EcStatus,
    MockEcClient,
    MsiEcClient,
    format_charge_state,
    is_admin,
    verify_profile,
)
from power_watch import (
    PBT_APMRESUMEAUTOMATIC,
    PowerResumeWatcher,
    SystemPowerStatus,
    get_system_power_status,
)
from thermal_guard import (
    GUARD_PRESETS,
    GuardSettings,
    ThermalDecision,
    ThermalGuard,
)
from win_utils import (
    SingleInstanceLock,
    SystemTrayIcon,
    is_autostart_enabled,
    notify_existing_instance,
    relaunch_as_admin,
    set_autostart,
)

# Theme palette
BG = "#11141b"
CARD = "#1a1f2b"
CARD_ALT = "#222838"
BORDER = "#2d3548"
FG = "#e8edf7"
MUTED = "#8d99b3"
ACCENT = "#4c8dff"
ACCENT_HOVER = "#639cff"
GREEN = "#3ecf8e"
RED = "#ff5d5d"
AMBER = "#f5a623"
PURPLE = "#9b72ff"

FONT_TITLE = ("Microsoft YaHei UI", 13, "bold")
FONT_SECTION = ("Microsoft YaHei UI", 10, "bold")
FONT_BODY = ("Microsoft YaHei UI", 9)
FONT_SMALL = ("Microsoft YaHei UI", 8)
FONT_VALUE = ("Consolas", 15, "bold")
FONT_MONO = ("Consolas", 8)

MAX_LOG_LINES = 500
SCENARIO_KEYS = list(SCENARIOS.keys())
SCENARIO_LABEL_TO_KEY = {str(SCENARIOS[k]["label"]): k for k in SCENARIO_KEYS}
BOOST_MODE_LABELS = [CPU_BOOST_MODES[k] for k in (2, 4, 3, 1, 0)]
BOOST_LABEL_TO_MODE = {v: k for k, v in CPU_BOOST_MODES.items()}
CPU_FREQ_LABELS = ["无限制" if m == 0 else f"{m} MHz" for m in CPU_FREQ_PRESETS_MHZ]
GPU_FREQ_LABELS = ["无限制" if m == 0 else f"{m} MHz" for m in GPU_FREQ_PRESETS_MHZ]


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def temp_color(temp: int) -> str:
    if temp >= 85:
        return RED
    if temp >= 72:
        return AMBER
    if temp > 0:
        return FG
    return MUTED


class FanCurveCard(tk.Frame):
    """6-slider fan curve editor with live curve preview canvas, current-temp marker & wheel support."""

    def __init__(
        self,
        master: tk.Widget,
        title: str,
        temps: List[int],
        initial: List[int],
        accent: str,
        *,
        is_monotonic_fn: Callable[[], bool],
        on_change: Callable[[], None],
    ) -> None:
        super().__init__(master, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER)
        self._accent = accent
        self._temps = [int(t) for t in temps[:6]]
        self._current_temp: Optional[int] = None
        self._is_monotonic_fn = is_monotonic_fn
        self._on_change = on_change
        self._updating = False

        self.title_var = tk.StringVar(value=title)
        self.live_hint_var = tk.StringVar(value="")
        self.temp_labels: List[tk.Label] = []
        self.val_vars: List[tk.IntVar] = []
        self.val_labels: List[tk.Label] = []

        hdr = tk.Frame(self, bg=CARD_ALT)
        hdr.pack(fill="x", padx=10, pady=(6, 2))
        tk.Label(hdr, textvariable=self.title_var, bg=CARD_ALT, fg=FG, font=FONT_SECTION).pack(side="left")
        tk.Label(hdr, textvariable=self.live_hint_var, bg=CARD_ALT, fg=MUTED, font=FONT_SMALL).pack(side="right")

        self.canvas = tk.Canvas(
            self,
            height=46,
            bg="#121620",
            highlightthickness=1,
            highlightbackground="#262e40",
        )
        self.canvas.pack(fill="x", padx=10, pady=(2, 4))
        self.canvas.bind("<Configure>", lambda _e: self._redraw_chart())

        grid = tk.Frame(self, bg=CARD_ALT)
        grid.pack(fill="x", padx=6, pady=(0, 6))

        for i in range(6):
            col = tk.Frame(grid, bg=CARD_ALT)
            col.grid(row=0, column=i, padx=2, sticky="n")
            grid.columnconfigure(i, weight=1)

            v = tk.IntVar(value=int(initial[i]))
            vl = tk.Label(col, text=f"{v.get()}%", bg=CARD_ALT, fg=accent, font=FONT_SMALL)
            vl.pack()

            scale = tk.Scale(
                col,
                from_=150,
                to=0,
                orient="vertical",
                variable=v,
                showvalue=False,
                length=72,
                width=12,
                sliderlength=13,
                bg=CARD_ALT,
                fg=FG,
                troughcolor="#0e1118",
                activebackground=accent,
                highlightthickness=0,
                bd=0,
                command=lambda val, idx=i: self._on_slider_move(idx, int(float(val))),
            )
            scale.pack(pady=1)
            scale.bind("<MouseWheel>", lambda ev, idx=i: self._on_wheel(ev, idx))

            tl = tk.Label(col, text=f"{self._temps[i]}°C", bg=CARD_ALT, fg=MUTED, font=FONT_SMALL)
            tl.pack()

            self.val_vars.append(v)
            self.val_labels.append(vl)
            self.temp_labels.append(tl)

    def _on_wheel(self, event: tk.Event, idx: int) -> str:
        delta = 5 if event.delta > 0 else -5
        new_val = max(0, min(150, self.val_vars[idx].get() + delta))
        self.val_vars[idx].set(new_val)
        self._on_slider_move(idx, new_val)
        return "break"

    def _on_slider_move(self, idx: int, val: int) -> None:
        if self._updating:
            return
        self._updating = True
        try:
            clamped = max(0, min(150, int(val)))
            if self.val_vars[idx].get() != clamped:
                self.val_vars[idx].set(clamped)
            self.val_labels[idx].configure(text=f"{clamped}%")
            if self._is_monotonic_fn():
                for j in range(idx + 1, 6):
                    if self.val_vars[j].get() < clamped:
                        self.val_vars[j].set(clamped)
                        self.val_labels[j].configure(text=f"{clamped}%")
                for j in range(0, idx):
                    if self.val_vars[j].get() > clamped:
                        self.val_vars[j].set(clamped)
                        self.val_labels[j].configure(text=f"{clamped}%")
            self._redraw_chart()
            self._on_change()
        finally:
            self._updating = False

    def get_curve(self) -> List[int]:
        return [max(0, min(150, int(v.get()))) for v in self.val_vars]

    def set_curve(self, speeds: List[int], temps: Optional[List[int]] = None) -> None:
        self._updating = True
        try:
            for i, spd in enumerate(speeds[:6]):
                clamped = max(0, min(150, int(spd)))
                self.val_vars[i].set(clamped)
                self.val_labels[i].configure(text=f"{clamped}%")
            if temps and len(temps) >= 6:
                self._temps = [int(t) for t in temps[:6]]
                for i, t in enumerate(self._temps):
                    self.temp_labels[i].configure(text=f"{t}°C")
            self._redraw_chart()
        finally:
            self._updating = False

    def set_live_temp(self, temp: int) -> None:
        self._current_temp = int(temp)
        active_idx = -1
        for i, t in enumerate(self._temps):
            if temp >= t:
                active_idx = i
        for i, lbl in enumerate(self.temp_labels):
            if i == active_idx:
                lbl.configure(fg=self._accent, font=("Microsoft YaHei UI", 8, "bold"))
            else:
                lbl.configure(fg=MUTED, font=FONT_SMALL)
        target_spd = self.val_vars[active_idx].get() if active_idx >= 0 else self.val_vars[0].get()
        self.live_hint_var.set(f"当前 {temp}°C → 目标 {target_spd}%")
        self._redraw_chart()

    def _redraw_chart(self) -> None:
        c = self.canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 40 or h < 20:
            return
        c.delete("all")
        pad_x, pad_y = 14, 8
        plot_w = max(1, w - 2 * pad_x)
        plot_h = max(1, h - 2 * pad_y)

        # Horizontal reference grid at 50% and 100%
        for ref in (50, 100):
            y = pad_y + plot_h * (1.0 - ref / 150.0)
            c.create_line(pad_x, y, w - pad_x, y, fill="#232a3b", dash=(2, 3))
            c.create_text(pad_x + 2, y - 5, text=f"{ref}%", fill="#505c78", font=("Consolas", 7), anchor="w")

        speeds = self.get_curve()
        pts: List[tuple[float, float]] = []
        for i, spd in enumerate(speeds):
            x = pad_x + plot_w * (i / 5.0)
            y = pad_y + plot_h * (1.0 - spd / 150.0)
            pts.append((x, y))

        # Filled polygon below curve
        poly: List[float] = [pts[0][0], pad_y + plot_h]
        for x, y in pts:
            poly.extend([x, y])
        poly.extend([pts[-1][0], pad_y + plot_h])
        c.create_polygon(poly, fill="#1c273d", outline="")

        # Polyline and dots
        flat = [coord for pt in pts for coord in pt]
        c.create_line(flat, fill=self._accent, width=2, smooth=False)
        for x, y in pts:
            c.create_oval(x - 3, y - 3, x + 3, y + 3, fill=self._accent, outline="#0e1118", width=1)

        # Live temperature vertical cursor
        if self._current_temp is not None and len(self._temps) == 6:
            t_min = self._temps[0]
            t_max = max(t_min + 1, self._temps[-1])
            ratio = max(0.0, min(1.0, (self._current_temp - t_min) / float(t_max - t_min)))
            tx = pad_x + plot_w * ratio
            c.create_line(tx, pad_y, tx, pad_y + plot_h, fill=AMBER, width=1, dash=(3, 2))


class ThermalGuardDialog(tk.Toplevel):
    """Modal configuration dialog for the 3-tier Smart Thermal Guard."""

    def __init__(self, parent: "Alpha17App", cfg: Dict[str, Any], on_save: Callable[[], None]) -> None:
        super().__init__(parent)
        self.title("智能温控护盾参数设置")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self._cfg = cfg
        self._on_save = on_save

        wrap = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        wrap.pack(fill="both", expand=True, padx=12, pady=12)

        tk.Label(
            wrap,
            text="三层纵深防过热保护（防止 100°C+ 死锁降频）",
            bg=CARD,
            fg=FG,
            font=FONT_SECTION,
        ).pack(anchor="w", padx=12, pady=(10, 2))
        tk.Label(
            wrap,
            text="说明: 实测 Alpha 17 的 ACPI 热区温度比 EC[0x68] 约高 10°C，建议保持双源联动。",
            bg=CARD,
            fg=MUTED,
            font=FONT_SMALL,
        ).pack(anchor="w", padx=12, pady=(0, 8))

        # Presets row
        preset_row = tk.Frame(wrap, bg=CARD)
        preset_row.pack(fill="x", padx=12, pady=(0, 8))
        tk.Label(preset_row, text="快速方案:", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(0, 6))
        for pkey, pspec in GUARD_PRESETS.items():
            tk.Button(
                preset_row,
                text=str(pspec["label"]),
                font=FONT_SMALL,
                bg=CARD_ALT,
                fg=FG,
                activebackground=ACCENT,
                activeforeground="#ffffff",
                relief="flat",
                padx=8,
                pady=4,
                cursor="hand2",
                command=lambda k=pkey: self._apply_preset(k),
            ).pack(side="left", padx=3)

        # Feature switches
        sw_box = tk.Frame(wrap, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER)
        sw_box.pack(fill="x", padx=12, pady=4)
        self.dyn_var = tk.BooleanVar(value=bool(cfg.get("guard_dynamic_fan", True)))
        self.acpi_var = tk.BooleanVar(value=bool(cfg.get("guard_use_acpi_temp", True)))
        self.ind_cpu_var = tk.BooleanVar(value=bool(cfg.get("guard_independent_cpu_freq", True)))
        self.ind_gpu_var = tk.BooleanVar(value=bool(cfg.get("guard_independent_gpu_clock", True)))
        self.turbo_var = tk.BooleanVar(value=bool(cfg.get("guard_emergency_turbo_clamp", True)))

        for var, text in (
            (self.dyn_var, "Tier 1 · 动态细腻调速 + 升温斜率预判（突破 6 档粗步长，保留硬件安全底线）"),
            (self.acpi_var, "双源测温 · 联合读取 Windows ACPI 热区温度（提前感知芯片核心冲顶）"),
            (self.ind_cpu_var, "Tier 3A · CPU 过热优先独立细步降频 (4600→4200→3800→3400→3000 MHz，不连累 GPU)"),
            (self.ind_gpu_var, "Tier 3A · GPU 过热优先独立细步锁频 (2200→2000→1800→1600→1400→1200 MHz，不连累 CPU)"),
            (self.turbo_var, "Tier 3B 兜底 · 降至节能档仍达紧急温度时，临时限频 99% 暂停睿频（降温自动恢复）"),
        ):
            tk.Checkbutton(
                sw_box,
                text=text,
                variable=var,
                bg=CARD_ALT,
                fg=FG,
                selectcolor=CARD,
                activebackground=CARD_ALT,
                activeforeground=FG,
                font=FONT_SMALL,
                anchor="w",
            ).pack(fill="x", padx=8, pady=3)

        # Threshold grid
        grid = tk.Frame(wrap, bg=CARD)
        grid.pack(fill="x", padx=12, pady=8)

        self.vars: Dict[str, tk.IntVar] = {}
        rows = [
            ("Tier 2 强冷介入阈值 (°C)", [
                ("CPU EC", "guard_boost_cpu_temp", 70, 96, 88),
                ("GPU EC", "guard_boost_gpu_temp", 65, 90, 82),
                ("ACPI 热区", "guard_boost_acpi_temp", 80, 102, 95),
            ]),
            ("Tier 3 效能降档阈值 (°C)", [
                ("CPU EC", "guard_stepdown_cpu_temp", 75, 98, 91),
                ("GPU EC", "guard_stepdown_gpu_temp", 70, 93, 85),
                ("ACPI 热区", "guard_stepdown_acpi_temp", 84, 104, 97),
            ]),
            ("紧急快降 / 兜底阈值 (°C)", [
                ("CPU EC", "guard_emergency_cpu_temp", 80, 100, 94),
                ("ACPI 热区", "guard_emergency_acpi_temp", 86, 106, 99),
            ]),
            ("防抖确认时间 (秒)", [
                ("高温降档确认", "guard_stepdown_hold_sec", 2, 30, 6),
                ("低温回升确认", "guard_recover_hold_sec", 8, 120, 20),
            ]),
        ]

        for r_idx, (row_title, fields) in enumerate(rows):
            tk.Label(grid, text=row_title, bg=CARD, fg=FG, font=FONT_SMALL).grid(
                row=r_idx, column=0, sticky="w", pady=4, padx=(0, 8)
            )
            f_frame = tk.Frame(grid, bg=CARD)
            f_frame.grid(row=r_idx, column=1, sticky="w", pady=4)
            for label, key, lo, hi, default in fields:
                v = tk.IntVar(value=int(cfg.get(key, default)))
                self.vars[key] = v
                tk.Label(f_frame, text=label, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(4, 2))
                tk.Spinbox(
                    f_frame,
                    from_=lo,
                    to=hi,
                    width=4,
                    textvariable=v,
                    bg=CARD_ALT,
                    fg=FG,
                    insertbackground=FG,
                    buttonbackground=CARD_ALT,
                    relief="flat",
                ).pack(side="left", padx=(0, 6))

        # Action buttons
        btns = tk.Frame(wrap, bg=CARD)
        btns.pack(fill="x", padx=12, pady=(4, 10))
        tk.Button(
            btns,
            text="保存并生效",
            font=FONT_BODY,
            bg=ACCENT,
            fg="#ffffff",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            relief="flat",
            padx=14,
            pady=5,
            cursor="hand2",
            command=self._save,
        ).pack(side="right")
        tk.Button(
            btns,
            text="取消",
            font=FONT_BODY,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
            command=self.destroy,
        ).pack(side="right", padx=(0, 8))

        self.update_idletasks()
        px = parent.winfo_rootx() + max(20, (parent.winfo_width() - self.winfo_reqwidth()) // 2)
        py = parent.winfo_rooty() + max(20, (parent.winfo_height() - self.winfo_reqheight()) // 2)
        self.geometry(f"+{px}+{py}")

    def _apply_preset(self, key: str) -> None:
        p = GUARD_PRESETS[key]
        self.dyn_var.set(bool(p["dynamic_fan"]))
        self.acpi_var.set(bool(p["use_acpi_temp"]))
        self.ind_cpu_var.set(bool(p.get("independent_cpu_freq", True)))
        self.ind_gpu_var.set(bool(p.get("independent_gpu_clock", True)))
        self.turbo_var.set(bool(p["emergency_turbo_clamp"]))
        mapping = {
            "guard_boost_cpu_temp": "boost_cpu_temp",
            "guard_boost_gpu_temp": "boost_gpu_temp",
            "guard_boost_acpi_temp": "boost_acpi_temp",
            "guard_stepdown_cpu_temp": "stepdown_cpu_temp",
            "guard_stepdown_gpu_temp": "stepdown_gpu_temp",
            "guard_stepdown_acpi_temp": "stepdown_acpi_temp",
            "guard_emergency_cpu_temp": "emergency_cpu_temp",
            "guard_emergency_acpi_temp": "emergency_acpi_temp",
            "guard_stepdown_hold_sec": "stepdown_hold_sec",
            "guard_recover_hold_sec": "recover_hold_sec",
        }
        for cfg_k, p_k in mapping.items():
            if cfg_k in self.vars:
                self.vars[cfg_k].set(int(p[p_k]))

    def _save(self) -> None:
        self._cfg["guard_dynamic_fan"] = bool(self.dyn_var.get())
        self._cfg["guard_use_acpi_temp"] = bool(self.acpi_var.get())
        self._cfg["guard_independent_cpu_freq"] = bool(self.ind_cpu_var.get())
        self._cfg["guard_independent_gpu_clock"] = bool(self.ind_gpu_var.get())
        self._cfg["guard_emergency_turbo_clamp"] = bool(self.turbo_var.get())
        for key, var in self.vars.items():
            try:
                self._cfg[key] = int(var.get())
            except Exception:
                pass
        self._on_save()
        self.destroy()


class Alpha17App(tk.Tk):
    def __init__(self, *, demo: bool = False, start_minimized: bool = False) -> None:
        super().__init__()
        self.demo_mode = demo
        self.start_minimized = start_minimized
        self.script_path = Path(__file__).resolve()

        title_suffix = " [模拟模式]" if demo else " (Native WMI)"
        self.title(f"Alpha 17 C7VF 控制器{title_suffix}")
        self.configure(bg=BG)

        self._config_existed_on_start = True if demo else config_exists()
        self.cfg = load_config()
        self.ec: Any = MockEcClient() if demo else MsiEcClient()
        self.admin_ok = True if demo else is_admin()

        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._cmd_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="EcCmd")
        self._pending_cmds = 0
        self._cmd_count_lock = threading.Lock()
        self._resume_gen = 0
        self._closing = False
        self._hidden_to_tray = False
        self._tray_hint_shown = False
        self._poll_busy = False
        self._curves_loaded_once = False
        self._hw_cpu_curve: Optional[List[int]] = None
        self._hw_gpu_curve: Optional[List[int]] = None
        self._last_status: Optional[EcStatus] = None
        self._last_sys_power: SystemPowerStatus = get_system_power_status()
        self._last_gpu_tele: Optional[GpuTelemetry] = None
        self.cpu_ctrl = CpuPowerController(demo=demo)
        self.gpu_ctrl = GpuClockController(demo=demo)
        self.thermal_guard = ThermalGuard(GuardSettings.from_config(self.cfg))
        self.thermal_guard.notify_user_cpu_freq(int(self.cfg.get("cpu_freq_cap_mhz", 0)))
        self.thermal_guard.notify_user_gpu_clock(int(self.cfg.get("gpu_clock_cap_mhz", 0)))
        self._guard_fast_poll = False
        self._last_guard_decision = ThermalDecision()

        self._scenario_buttons: Dict[str, tk.Button] = {}
        self._battery_buttons: Dict[int, tk.Button] = {}

        self._build_ui()
        self._bind_shortcuts()
        self._fit_window_geometry()
        self.protocol("WM_DELETE_WINDOW", self._on_window_close_button)

        self.tray = SystemTrayIcon(
            on_show=lambda: self._post_ui(self._show_from_tray),
            on_exit=lambda: self._post_ui(self._shutdown),
            on_scenario=lambda m: self._post_ui(lambda: self._apply_scenario(m)),
            on_toggle_boost=lambda: self._post_ui(self._toggle_boost),
            on_toggle_adv_fan=lambda: self._post_ui(self._toggle_advanced_fan),
            on_battery_limit=lambda p: self._post_ui(lambda: self._apply_battery_limit(p)),
            on_reapply=lambda: self._post_ui(lambda: self._reapply_saved_profile("托盘重应用")),
            on_toggle_guard=lambda: self._post_ui(self._toggle_guard_from_tray),
        )
        self.tray.start()

        self.power_watcher = PowerResumeWatcher(
            on_resume=self._on_system_resume,
            on_power_change=self._on_power_source_change,
        )
        self.power_watcher.start()

        if self.demo_mode:
            self._log("已进入模拟模式 (--demo)，所有读写操作均作用于内存仿真 EC。")
            self._set_conn_status("模拟模式", PURPLE)
            self._submit_cmd(self._init_connection_worker, "初始化模拟连接")
        elif not self.admin_ok:
            self._log("提示: 当前未以管理员权限运行，无法读写 MSI_ACPI。可点击右上角「以管理员重启」。")
            self._set_conn_status("需要管理员权限", AMBER)
        else:
            self._set_conn_status("正在连接...", AMBER)
            self._submit_cmd(self._init_connection_worker, "连接 MSI_ACPI")

        self._log("已启动系统托盘与 Windows 睡眠/电源监听 (支持 S3 与 Modern Standby)。")

        if self.start_minimized:
            self._hide_to_tray(silent=True)

        self.after(40, self._drain_ui_queue)
        self.after(self._current_poll_ms(), self._schedule_poll)

    # ------------------------------------------------------------------ UI setup

    def _build_ui(self) -> None:
        # Header
        header = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        header.pack(fill="x", padx=12, pady=(10, 6))

        left = tk.Frame(header, bg=CARD)
        left.pack(side="left", padx=12, pady=8)
        tk.Label(left, text="MSI Alpha 17 C7VF 控制器", bg=CARD, fg=FG, font=FONT_TITLE).pack(anchor="w")
        self.subtitle_var = tk.StringVar(value="原生 ACPI-WMI (MSI_ACPI) · 零驱动 · 正在探测 EC...")
        tk.Label(left, textvariable=self.subtitle_var, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(anchor="w")

        right = tk.Frame(header, bg=CARD)
        right.pack(side="right", padx=12, pady=8)

        self.header_action_btn = tk.Button(
            right,
            text="",
            font=FONT_SMALL,
            bg=AMBER,
            fg="#11141b",
            relief="flat",
            padx=8,
            pady=3,
            cursor="hand2",
        )
        if not self.admin_ok and not self.demo_mode:
            self.header_action_btn.configure(text="以管理员重启", command=self._elevate_self)
            self.header_action_btn.pack(side="right", padx=(8, 0))

        self.conn_var = tk.StringVar(value="初始化")
        tk.Label(right, textvariable=self.conn_var, bg=CARD, fg=FG, font=FONT_BODY).pack(side="right")
        self.conn_dot = tk.Label(right, text="●", bg=CARD, fg=AMBER, font=("Microsoft YaHei UI", 11))
        self.conn_dot.pack(side="right", padx=(0, 4))

        # Telemetry cards row
        tele = tk.Frame(self, bg=BG)
        tele.pack(fill="x", padx=12, pady=3)
        for i in range(4):
            tele.columnconfigure(i, weight=1, uniform="tele")

        self.cpu_temp_var = tk.StringVar(value="-- °C")
        self.cpu_sub_var = tk.StringVar(value="-- RPM · 占空比 --%")
        self.gpu_temp_var = tk.StringVar(value="-- °C")
        self.gpu_sub_var = tk.StringVar(value="-- RPM · 档位 --")
        self.bat_main_var = tk.StringVar(value="-- %")
        self.bat_sub_var = tk.StringVar(value="上限 --% · -- mA")
        self.mode_main_var = tk.StringVar(value="--")
        self.mode_sub_var = tk.StringVar(value="曲线 -- · 强冷 --")

        self.cpu_val_lbl = self._make_metric_card(tele, 0, "CPU 温度 / 风扇", self.cpu_temp_var, self.cpu_sub_var, ACCENT)
        self.gpu_val_lbl = self._make_metric_card(tele, 1, "GPU 温度 / 风扇", self.gpu_temp_var, self.gpu_sub_var, GREEN)
        self._make_metric_card(tele, 2, "系统电量 / 电源", self.bat_main_var, self.bat_sub_var, PURPLE)
        self.mode_val_lbl = self._make_metric_card(tele, 3, "当前硬件模式", self.mode_main_var, self.mode_sub_var, AMBER)

        # Scenario selector card
        scen_card = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        scen_card.pack(fill="x", padx=12, pady=4)
        scen_hdr = tk.Frame(scen_card, bg=CARD)
        scen_hdr.pack(fill="x", padx=12, pady=(7, 3))
        tk.Label(scen_hdr, text="运行场景 (Shift 模式 · Ctrl+1~6)", bg=CARD, fg=FG, font=FONT_SECTION).pack(side="left")
        self.scen_hint_var = tk.StringVar(value="悬停按钮查看模式说明")
        tk.Label(scen_hdr, textvariable=self.scen_hint_var, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="right")

        btn_row = tk.Frame(scen_card, bg=CARD)
        btn_row.pack(fill="x", padx=10, pady=(0, 8))
        for i, key in enumerate(SCENARIO_KEYS):
            spec = SCENARIOS[key]
            btn_row.columnconfigure(i, weight=1, uniform="scen")
            b = tk.Button(
                btn_row,
                text=str(spec["label"]),
                font=FONT_BODY,
                bg=CARD_ALT,
                fg=FG,
                activebackground=ACCENT,
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                pady=7,
                cursor="hand2",
                command=lambda k=key: self._apply_scenario(k),
            )
            b.grid(row=0, column=i, padx=3, sticky="ew")
            hint = f"{spec['label']} (Ctrl+{i + 1}): {spec.get('desc', '')}"
            b.bind("<Enter>", lambda _e, text=hint: self.scen_hint_var.set(text))
            self._scenario_buttons[key] = b

        # Independent CPU & GPU fine-grained tuning row
        tune_row = tk.Frame(self, bg=BG)
        tune_row.pack(fill="x", padx=12, pady=3)
        tune_row.columnconfigure(0, weight=1, uniform="tune")
        tune_row.columnconfigure(1, weight=1, uniform="tune")

        # CPU independent fine control card
        cpu_tune = tk.Frame(tune_row, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        cpu_tune.grid(row=0, column=0, padx=(0, 4), sticky="nsew")
        ct_hdr = tk.Frame(cpu_tune, bg=CARD)
        ct_hdr.pack(fill="x", padx=10, pady=(6, 2))
        tk.Label(ct_hdr, text="CPU 独立细调 (原生 powrprof)", bg=CARD, fg=FG, font=FONT_SECTION).pack(side="left")
        self.cpu_cap_badge = tk.StringVar(value="不限频率")
        tk.Label(ct_hdr, textvariable=self.cpu_cap_badge, bg=CARD, fg=ACCENT, font=FONT_SMALL).pack(side="right")

        ct_ctl = tk.Frame(cpu_tune, bg=CARD)
        ct_ctl.pack(fill="x", padx=10, pady=(1, 6))
        tk.Label(ct_ctl, text="上限:", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left")
        init_cpu_mhz = int(self.cfg.get("cpu_freq_cap_mhz", 0))
        self.cpu_freq_var = tk.IntVar(value=init_cpu_mhz)
        self.cpu_freq_preset_var = tk.StringVar(value="无限制" if init_cpu_mhz == 0 else f"{init_cpu_mhz} MHz")
        cpu_opt = tk.OptionMenu(ct_ctl, self.cpu_freq_preset_var, *CPU_FREQ_LABELS, command=self._on_cpu_freq_preset)
        cpu_opt.configure(bg=CARD_ALT, fg=FG, activebackground=BORDER, activeforeground=FG, highlightthickness=0, bd=0, font=FONT_SMALL)
        cpu_opt["menu"].configure(bg=CARD_ALT, fg=FG, font=FONT_SMALL)
        cpu_opt.pack(side="left", padx=(2, 4))

        cpu_spin = tk.Spinbox(
            ct_ctl,
            from_=0,
            to=6000,
            increment=100,
            width=5,
            textvariable=self.cpu_freq_var,
            bg=CARD_ALT,
            fg=FG,
            insertbackground=FG,
            buttonbackground=CARD_ALT,
            relief="flat",
        )
        cpu_spin.pack(side="left")
        cpu_spin.bind("<Return>", lambda _e: self._apply_cpu_freq_cap())
        tk.Button(
            ct_ctl,
            text="应用",
            font=FONT_SMALL,
            bg=ACCENT,
            fg="#ffffff",
            relief="flat",
            padx=6,
            pady=2,
            cursor="hand2",
            command=self._apply_cpu_freq_cap,
        ).pack(side="left", padx=(4, 6))

        tk.Label(ct_ctl, text="睿频:", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left")
        cur_bm = int(self.cfg.get("cpu_boost_mode", 2))
        self.cpu_boost_mode_var = tk.StringVar(value=CPU_BOOST_MODES.get(cur_bm, CPU_BOOST_MODES[2]))
        bm_opt = tk.OptionMenu(ct_ctl, self.cpu_boost_mode_var, *BOOST_MODE_LABELS, command=self._on_cpu_boost_mode)
        bm_opt.configure(bg=CARD_ALT, fg=FG, activebackground=BORDER, activeforeground=FG, highlightthickness=0, bd=0, font=FONT_SMALL)
        bm_opt["menu"].configure(bg=CARD_ALT, fg=FG, font=FONT_SMALL)
        bm_opt.pack(side="left", padx=(2, 0))

        # GPU independent fine control card
        gpu_tune = tk.Frame(tune_row, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        gpu_tune.grid(row=0, column=1, padx=(4, 0), sticky="nsew")
        gt_hdr = tk.Frame(gpu_tune, bg=CARD)
        gt_hdr.pack(fill="x", padx=10, pady=(6, 2))
        tk.Label(gt_hdr, text="GPU 独立锁频 (NVIDIA NVML)", bg=CARD, fg=FG, font=FONT_SECTION).pack(side="left")
        self.gpu_tele_badge = tk.StringVar(
            value=(self.gpu_ctrl.gpu_name[:26] if self.gpu_ctrl.available else "未检测到 NVIDIA GPU")
        )
        tk.Label(gt_hdr, textvariable=self.gpu_tele_badge, bg=CARD, fg=GREEN if self.gpu_ctrl.available else MUTED, font=FONT_SMALL).pack(side="right")

        gt_ctl = tk.Frame(gpu_tune, bg=CARD)
        gt_ctl.pack(fill="x", padx=10, pady=(1, 6))
        tk.Label(gt_ctl, text="核心上限:", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left")
        init_gpu_mhz = int(self.cfg.get("gpu_clock_cap_mhz", 0))
        self.gpu_clock_var = tk.IntVar(value=init_gpu_mhz)
        self.gpu_clock_preset_var = tk.StringVar(value="无限制" if init_gpu_mhz == 0 else f"{init_gpu_mhz} MHz")
        gpu_opt = tk.OptionMenu(gt_ctl, self.gpu_clock_preset_var, *GPU_FREQ_LABELS, command=self._on_gpu_clock_preset)
        gpu_opt.configure(bg=CARD_ALT, fg=FG, activebackground=BORDER, activeforeground=FG, highlightthickness=0, bd=0, font=FONT_SMALL)
        gpu_opt["menu"].configure(bg=CARD_ALT, fg=FG, font=FONT_SMALL)
        gpu_opt.pack(side="left", padx=(2, 4))

        gpu_spin = tk.Spinbox(
            gt_ctl,
            from_=0,
            to=3200,
            increment=50,
            width=5,
            textvariable=self.gpu_clock_var,
            bg=CARD_ALT,
            fg=FG,
            insertbackground=FG,
            buttonbackground=CARD_ALT,
            relief="flat",
        )
        gpu_spin.pack(side="left")
        gpu_spin.bind("<Return>", lambda _e: self._apply_gpu_clock_cap())
        gpu_btn_state = "normal" if self.gpu_ctrl.available else "disabled"
        tk.Button(
            gt_ctl,
            text="应用",
            font=FONT_SMALL,
            bg=GREEN if self.gpu_ctrl.available else CARD_ALT,
            fg="#0c1118" if self.gpu_ctrl.available else MUTED,
            relief="flat",
            padx=6,
            pady=2,
            cursor="hand2",
            state=gpu_btn_state,
            command=self._apply_gpu_clock_cap,
        ).pack(side="left", padx=(4, 4))
        tk.Button(
            gt_ctl,
            text="解除限制",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=6,
            pady=2,
            cursor="hand2",
            state=gpu_btn_state,
            command=lambda: self._apply_gpu_clock_cap(0),
        ).pack(side="left")

        # Fan control & curves card
        fan_card = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        fan_card.pack(fill="x", padx=12, pady=4)

        fan_top = tk.Frame(fan_card, bg=CARD)
        fan_top.pack(fill="x", padx=12, pady=(7, 4))
        tk.Label(fan_top, text="风扇控制与自定义曲线 (0~150%，支持滚轮微调)", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            side="left"
        )

        self.dirty_lbl = tk.Label(fan_top, text="", bg=CARD, fg=AMBER, font=FONT_SMALL)
        self.dirty_lbl.pack(side="left", padx=(8, 0))

        self.boost_btn = tk.Button(
            fan_top,
            text="Cooler Boost 强冷: 关",
            font=FONT_BODY,
            bg=CARD_ALT,
            fg=FG,
            activebackground=RED,
            activeforeground="#ffffff",
            relief="flat",
            padx=9,
            pady=3,
            cursor="hand2",
            command=self._toggle_boost,
        )
        self.boost_btn.pack(side="right", padx=(6, 0))

        self.adv_btn = tk.Button(
            fan_top,
            text="高级曲线: 关 (自动)",
            font=FONT_BODY,
            bg=CARD_ALT,
            fg=FG,
            activebackground=ACCENT,
            activeforeground="#ffffff",
            relief="flat",
            padx=9,
            pady=3,
            cursor="hand2",
            command=self._toggle_advanced_fan,
        )
        self.adv_btn.pack(side="right")

        self.monotonic_var = tk.BooleanVar(value=bool(self.cfg.get("monotonic_curve", True)))
        tk.Checkbutton(
            fan_top,
            text="单调递增",
            variable=self.monotonic_var,
            bg=CARD,
            fg=MUTED,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._save_prefs_cfg,
        ).pack(side="right", padx=(0, 8))

        curves_row = tk.Frame(fan_card, bg=CARD)
        curves_row.pack(fill="x", padx=10, pady=2)
        curves_row.columnconfigure(0, weight=1)
        curves_row.columnconfigure(1, weight=1)

        self.cpu_curve_card = FanCurveCard(
            curves_row,
            "CPU 风扇曲线",
            DEFAULT_CPU_TEMPS,
            self.cfg["cpu_curve"],
            ACCENT,
            is_monotonic_fn=lambda: bool(self.monotonic_var.get()),
            on_change=self._refresh_dirty_badge,
        )
        self.cpu_curve_card.grid(row=0, column=0, padx=4, sticky="ew")

        self.gpu_curve_card = FanCurveCard(
            curves_row,
            "GPU 风扇曲线",
            DEFAULT_GPU_TEMPS,
            self.cfg["gpu_curve"],
            GREEN,
            is_monotonic_fn=lambda: bool(self.monotonic_var.get()),
            on_change=self._refresh_dirty_badge,
        )
        self.gpu_curve_card.grid(row=0, column=1, padx=4, sticky="ew")

        curve_actions = tk.Frame(fan_card, bg=CARD)
        curve_actions.pack(fill="x", padx=12, pady=(5, 8))
        tk.Button(
            curve_actions,
            text="应用自定义曲线 (Ctrl+S)",
            font=FONT_BODY,
            bg=ACCENT,
            fg="#ffffff",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            relief="flat",
            padx=11,
            pady=4,
            cursor="hand2",
            command=self._apply_curves,
        ).pack(side="left")

        tk.Label(curve_actions, text="预设:", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(10, 4))
        for pkey, pspec in FAN_CURVE_PRESETS.items():
            tk.Button(
                curve_actions,
                text=str(pspec["label"]),
                font=FONT_SMALL,
                bg=CARD_ALT,
                fg=FG,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                padx=8,
                pady=4,
                cursor="hand2",
                command=lambda k=pkey: self._load_curve_preset(k),
            ).pack(side="left", padx=2)

        tk.Button(
            curve_actions,
            text="从硬件读取 (F5)",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=8,
            pady=4,
            cursor="hand2",
            command=self._read_curves_from_hw,
        ).pack(side="right")

        # Smart Thermal Guard status strip (3-tier overheat protection)
        guard_bar = tk.Frame(fan_card, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER)
        guard_bar.pack(fill="x", padx=10, pady=(0, 8))

        self.guard_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("thermal_guard_enabled", False)))
        tk.Checkbutton(
            guard_bar,
            text="智能温控护盾 (细腻调速 + 防100°C死锁自动降档)",
            variable=self.guard_enabled_var,
            bg=CARD_ALT,
            fg=FG,
            selectcolor=CARD,
            activebackground=CARD_ALT,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._on_toggle_guard,
        ).pack(side="left", padx=(8, 6), pady=4)

        self.guard_status_var = tk.StringVar(
            value="护盾守护中" if self.guard_enabled_var.get() else "护盾未开启"
        )
        self.guard_status_lbl = tk.Label(
            guard_bar,
            textvariable=self.guard_status_var,
            bg=CARD_ALT,
            fg=GREEN if self.guard_enabled_var.get() else MUTED,
            font=FONT_SMALL,
        )
        self.guard_status_lbl.pack(side="left", padx=4)

        tk.Button(
            guard_bar,
            text="护盾参数...",
            font=FONT_SMALL,
            bg=CARD,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=8,
            pady=2,
            cursor="hand2",
            command=self._open_guard_settings,
        ).pack(side="right", padx=6, pady=3)

        # Bottom row: battery + automation & background guard
        bottom = tk.Frame(self, bg=BG)
        bottom.pack(fill="x", padx=12, pady=3)
        bottom.columnconfigure(0, weight=5)
        bottom.columnconfigure(1, weight=7)

        # Battery card
        bat_card = tk.Frame(bottom, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        bat_card.grid(row=0, column=0, padx=(0, 4), sticky="nsew")
        tk.Label(bat_card, text="电池充电上限 (EC[0xD7])", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            anchor="w", padx=10, pady=(7, 5)
        )
        bat_btns = tk.Frame(bat_card, bg=CARD)
        bat_btns.pack(fill="x", padx=8, pady=(0, 6))
        for i, (pct, label) in enumerate([(60, "60% 最佳"), (80, "80% 平衡"), (100, "100% 长效")]):
            bat_btns.columnconfigure(i, weight=1)
            b = tk.Button(
                bat_btns,
                text=label,
                font=FONT_BODY,
                bg=CARD_ALT,
                fg=FG,
                relief="flat",
                pady=5,
                cursor="hand2",
                command=lambda p=pct: self._apply_battery_limit(p),
            )
            b.grid(row=0, column=i, padx=2, sticky="ew")
            self._battery_buttons[pct] = b

        bat_custom = tk.Frame(bat_card, bg=CARD)
        bat_custom.pack(fill="x", padx=10, pady=(0, 8))
        tk.Label(bat_custom, text="自定义上限 (60~100%):", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left")
        self.custom_bat_var = tk.IntVar(value=int(self.cfg.get("battery_limit", 60)))
        bat_spin = tk.Spinbox(
            bat_custom,
            from_=60,
            to=100,
            increment=5,
            width=4,
            textvariable=self.custom_bat_var,
            bg=CARD_ALT,
            fg=FG,
            insertbackground=FG,
            buttonbackground=CARD_ALT,
            relief="flat",
        )
        bat_spin.pack(side="left", padx=6)
        bat_spin.bind("<Return>", lambda _e: self._apply_custom_battery_limit())
        tk.Button(
            bat_custom,
            text="设置",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=9,
            pady=3,
            cursor="hand2",
            command=self._apply_custom_battery_limit,
        ).pack(side="left")

        # Automation / background guard card
        auto_card = tk.Frame(bottom, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        auto_card.grid(row=0, column=1, padx=(4, 0), sticky="nsew")
        tk.Label(auto_card, text="后台守护与自动化", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            anchor="w", padx=10, pady=(7, 3)
        )

        # Row 1: Wake recovery
        r1 = tk.Frame(auto_card, bg=CARD)
        r1.pack(fill="x", padx=10, pady=1)
        self.auto_wake_var = tk.BooleanVar(value=bool(self.cfg.get("auto_reapply_on_wake", True)))
        tk.Checkbutton(
            r1,
            text="唤醒恢复",
            variable=self.auto_wake_var,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._save_prefs_cfg,
        ).pack(side="left")

        tk.Label(r1, text="延迟(s):", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(6, 2))
        self.wake_delay_var = tk.IntVar(value=int(self.cfg.get("wake_delay_sec", 3)))
        wake_spin = tk.Spinbox(
            r1,
            from_=1,
            to=15,
            width=3,
            textvariable=self.wake_delay_var,
            bg=CARD_ALT,
            fg=FG,
            insertbackground=FG,
            buttonbackground=CARD_ALT,
            relief="flat",
            command=self._save_prefs_cfg,
        )
        wake_spin.pack(side="left")
        wake_spin.bind("<FocusOut>", lambda _e: self._save_prefs_cfg())
        wake_spin.bind("<Return>", lambda _e: self._save_prefs_cfg())

        tk.Button(
            r1,
            text="立即重应用",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=8,
            pady=2,
            cursor="hand2",
            command=lambda: self._reapply_saved_profile("手动重应用"),
        ).pack(side="right")

        # Row 2: Start / Tray / Autostart
        r2 = tk.Frame(auto_card, bg=CARD)
        r2.pack(fill="x", padx=10, pady=1)
        self.apply_start_var = tk.BooleanVar(value=bool(self.cfg.get("apply_on_start", False)))
        tk.Checkbutton(
            r2,
            text="启动自动应用",
            variable=self.apply_start_var,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._save_prefs_cfg,
        ).pack(side="left")

        self.min_tray_var = tk.BooleanVar(value=bool(self.cfg.get("minimize_to_tray", True)))
        tk.Checkbutton(
            r2,
            text="关闭最小化到托盘",
            variable=self.min_tray_var,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._save_prefs_cfg,
        ).pack(side="left", padx=(6, 0))

        self.autostart_var = tk.BooleanVar(value=is_autostart_enabled())
        tk.Checkbutton(
            r2,
            text="开机静默自启",
            variable=self.autostart_var,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._toggle_autostart,
        ).pack(side="left", padx=(6, 0))

        # Row 3: AC / Battery auto switch
        r3 = tk.Frame(auto_card, bg=CARD)
        r3.pack(fill="x", padx=10, pady=(1, 7))
        self.auto_power_var = tk.BooleanVar(value=bool(self.cfg.get("auto_switch_power", False)))
        tk.Checkbutton(
            r3,
            text="插电/离电自动切换:",
            variable=self.auto_power_var,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_SMALL,
            command=self._save_prefs_cfg,
        ).pack(side="left")

        labels = [str(SCENARIOS[k]["label"]) for k in SCENARIO_KEYS]
        self.ac_scen_var = tk.StringVar(value=str(SCENARIOS[self.cfg["ac_scenario"]]["label"]))
        self.bat_scen_var = tk.StringVar(value=str(SCENARIOS[self.cfg["battery_scenario"]]["label"]))

        tk.Label(r3, text="插电", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(4, 2))
        ac_opt = tk.OptionMenu(r3, self.ac_scen_var, *labels, command=lambda _v: self._save_prefs_cfg())
        ac_opt.configure(bg=CARD_ALT, fg=FG, activebackground=BORDER, activeforeground=FG, highlightthickness=0, bd=0, font=FONT_SMALL)
        ac_opt["menu"].configure(bg=CARD_ALT, fg=FG, font=FONT_SMALL)
        ac_opt.pack(side="left")

        tk.Label(r3, text="电池", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(6, 2))
        bat_opt = tk.OptionMenu(r3, self.bat_scen_var, *labels, command=lambda _v: self._save_prefs_cfg())
        bat_opt.configure(bg=CARD_ALT, fg=FG, activebackground=BORDER, activeforeground=FG, highlightthickness=0, bd=0, font=FONT_SMALL)
        bat_opt["menu"].configure(bg=CARD_ALT, fg=FG, font=FONT_SMALL)
        bat_opt.pack(side="left")

        # Log area
        log_card = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        log_card.pack(fill="both", expand=True, padx=12, pady=(4, 10))
        log_hdr = tk.Frame(log_card, bg=CARD)
        log_hdr.pack(fill="x", padx=10, pady=(5, 2))
        tk.Label(log_hdr, text="事件日志", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left")

        tk.Button(
            log_hdr,
            text="清空",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=MUTED,
            relief="flat",
            padx=6,
            pady=1,
            cursor="hand2",
            command=self._clear_log,
        ).pack(side="right", padx=(4, 0))
        tk.Button(
            log_hdr,
            text="复制诊断",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=MUTED,
            relief="flat",
            padx=6,
            pady=1,
            cursor="hand2",
            command=self._copy_diagnostics,
        ).pack(side="right", padx=(6, 0))

        self.raw_reg_var = tk.StringVar(value="D2=-- D3=-- D4=-- D6=-- 34=-- 98=--")
        tk.Label(log_hdr, textvariable=self.raw_reg_var, bg=CARD, fg=MUTED, font=FONT_MONO).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            log_card,
            height=3,
            bg="#0e1118",
            fg="#c9d3e6",
            insertbackground=FG,
            relief="flat",
            font=FONT_MONO,
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True, padx=8, pady=(0, 7))

    def _make_metric_card(
        self,
        parent: tk.Widget,
        col: int,
        title: str,
        main_var: tk.StringVar,
        sub_var: tk.StringVar,
        accent: str,
    ) -> tk.Label:
        card = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        card.grid(row=0, column=col, padx=3, sticky="ew")
        tk.Frame(card, bg=accent, height=2).pack(fill="x")
        tk.Label(card, text=title, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(anchor="w", padx=9, pady=(5, 0))
        val_lbl = tk.Label(card, textvariable=main_var, bg=CARD, fg=FG, font=FONT_VALUE)
        val_lbl.pack(anchor="w", padx=9)
        tk.Label(card, textvariable=sub_var, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(anchor="w", padx=9, pady=(0, 5))
        return val_lbl

    def _bind_shortcuts(self) -> None:
        for i, key in enumerate(SCENARIO_KEYS):
            self.bind(f"<Control-Key-{i + 1}>", lambda _e, k=key: self._apply_scenario(k))
        self.bind("<Control-s>", lambda _e: self._apply_curves())
        self.bind("<Control-S>", lambda _e: self._apply_curves())
        self.bind("<Control-b>", lambda _e: self._toggle_boost())
        self.bind("<Control-B>", lambda _e: self._toggle_boost())
        self.bind("<F5>", lambda _e: self._read_curves_from_hw())

    def _fit_window_geometry(self) -> None:
        self.update_idletasks()
        sw = max(800, self.winfo_screenwidth())
        sh = max(600, self.winfo_screenheight())
        req_w = max(860, self.winfo_reqwidth() + 16)
        req_h = max(720, self.winfo_reqheight() + 16)
        w = min(req_w, sw - 48)
        h = min(req_h, sh - 80)
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 16)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(780, sw - 60), min(640, sh - 90))

    # ------------------------------------------------------------------ Thread-safe UI queue

    def _post_ui(self, fn: Callable[[], None]) -> None:
        if not self._closing:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except tk.TclError:
                    return
                except Exception:
                    pass
        except queue.Empty:
            pass
        if not self._closing:
            self.after(40, self._drain_ui_queue)

    def _log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {text}\n"

        def append() -> None:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line)
            line_count = int(self.log_box.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES:
                self.log_box.delete("1.0", f"{line_count - MAX_LOG_LINES + 1}.0")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        self._post_ui(append)

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _copy_diagnostics(self) -> None:
        st = self._last_status
        sp = self._last_sys_power
        lines = [
            "=== MSI Alpha 17 C7VF Controller Diagnostics ===",
            f"Time: {datetime.now().isoformat(timespec='seconds')}",
            f"Admin: {self.admin_ok} | Demo: {self.demo_mode}",
            f"EC Version: {self.ec.ec_version} (Verified: {self.ec.is_ec_verified}) | WMI: {self.ec.wmi_version or '--'}",
            f"OS Power: AC={sp.ac_online}, Battery={sp.battery_percent}%, Charging={sp.charging}",
        ]
        if st:
            lines.extend(
                [
                    f"Telemetry: CPU={st.cpu_temp}C/{st.cpu_rpm}RPM (duty {st.cpu_duty}%), GPU={st.gpu_temp}C/{st.gpu_rpm}RPM, ACPI={st.acpi_temp}, step={st.fan_step}",
                    f"Mode: scenario={st.scenario}, adv_fan={st.advanced_fan} (mismatch={st.fan_mode_mismatch}), boost={st.cooler_boost}, bat_limit={st.battery_limit}%",
                    f"ThermalGuard: enabled={self.thermal_guard.settings.enabled}, state={self._last_guard_decision.state}, downshifted={self.thermal_guard.downshifted}, desired={self.thermal_guard.desired_scenario}, turbo_clamped={self.cpu_ctrl.is_throttle_clamped}",
                    f"Per-Chip Tuning: CPU_cap={self.cpu_ctrl.current_freq_cap_mhz}MHz (boost_mode={self.cpu_ctrl.current_boost_mode}), GPU_cap={self.gpu_ctrl.locked_max_mhz}MHz (nvml={self.gpu_ctrl.available})",
                    f"Raw Regs: D2={st.d2:02X} D3={st.d3:02X} D4={st.d4:02X} D6={st.d6:02X} 34={st.r34:02X} 98={st.r98:02X}",
                    f"CPU Curve: {st.cpu_curve} @ {st.cpu_temps}",
                    f"GPU Curve: {st.gpu_curve} @ {st.gpu_temps}",
                ]
            )
        text = "\n".join(lines)
        self.clipboard_clear()
        self.clipboard_append(text)
        self._log("已复制诊断信息到剪贴板。")

    def _save_cfg(self) -> None:
        if not self.demo_mode:
            save_config(self.cfg)

    def _set_conn_status(self, text: str, color: str) -> None:
        self._post_ui(lambda: (self.conn_var.set(text), self.conn_dot.configure(fg=color)))

    # ------------------------------------------------------------------ Serialized EC execution

    def _submit_cmd(self, fn: Callable[[], None], label: str) -> None:
        if self._closing:
            return
        with self._cmd_count_lock:
            self._pending_cmds += 1

        def wrapped() -> None:
            try:
                fn()
            except PermissionError as exc:
                self._log(f"{label} 已拦截: {exc}")
                self._set_conn_status("只读保护", AMBER)
            except Exception as exc:
                self._log(f"{label} 失败: {exc}")
                self._set_conn_status("通信异常", RED)
            finally:
                with self._cmd_count_lock:
                    self._pending_cmds = max(0, self._pending_cmds - 1)

        try:
            self._cmd_executor.submit(wrapped)
        except RuntimeError:
            with self._cmd_count_lock:
                self._pending_cmds = max(0, self._pending_cmds - 1)

    def _init_connection_worker(self) -> None:
        try:
            ver = self.ec.connect()
            wmi_str = f" · WMI {self.ec.wmi_version}" if self.ec.wmi_version else ""
            sub = f"原生 ACPI-WMI (MSI_ACPI) · 零驱动 · EC {ver}{wmi_str}"
            self._post_ui(lambda: self.subtitle_var.set(sub))

            if not self.ec.is_ec_verified and not self.demo_mode:
                self._set_conn_status("只读保护", AMBER)
                self._log(
                    f"安全警告: 检测到 EC 固件 '{ver}' 并非已验证的 17KKIMS* 系列，已自动启用只读保护。"
                )
                self._post_ui(self._show_unlock_ec_button)
            else:
                self._set_conn_status("模拟模式" if self.demo_mode else "已连接", PURPLE if self.demo_mode else GREEN)
                self._log(f"成功连接 MSI_ACPI，EC 固件: {ver}{wmi_str}")

            st = self.ec.get_status(include_curves=True)
            # First launch without config.json: mirror live hardware so wake-reapply never clobbers user settings!
            if not self._config_existed_on_start:
                sync_config_from_status(self.cfg, st)
                self._save_cfg()
                self._config_existed_on_start = True
                self._log("首次启动：已将当前硬件状态同步并保存为初始配置。")

            self._curves_loaded_once = True
            self._post_ui(lambda s=st: self._update_ui_from_status(s, sync_curves=True))

            if self.cfg.get("apply_on_start") and (self.ec.is_ec_verified or self.ec.allow_unverified_write):
                self._log("启动时自动应用已保存配置...")
                st2 = self.ec.apply_profile(self.cfg)
                self._apply_saved_chip_tuning()
                self._post_ui(lambda s=st2: self._update_ui_from_status(s, sync_curves=True))
                if self.ec.last_verify_issues:
                    self._log("启动应用校验提示: " + "; ".join(self.ec.last_verify_issues))
        except Exception as exc:
            self._set_conn_status("连接失败", RED)
            self._log(f"连接 MSI_ACPI 失败: {exc}")

    def _show_unlock_ec_button(self) -> None:
        self.header_action_btn.configure(text="解锁写入(谨慎)", bg=RED, fg="#ffffff", command=self._unlock_unverified_ec)
        self.header_action_btn.pack(side="right", padx=(8, 0))

    def _unlock_unverified_ec(self) -> None:
        ok = messagebox.askyesno(
            "安全确认",
            f"当前检测到的 EC 固件为：{self.ec.ec_version}\n\n"
            "本工具寄存器映射仅在 MSI Alpha 17 C7VF (17KKIMS1.*) 上实测验证。\n"
            "向不同机型的 EC 写入寄存器可能导致风扇异常或硬件保护。\n\n"
            "确定要解除本次运行的只读保护吗？",
            icon="warning",
            default="no",
        )
        if ok:
            self.ec.allow_unverified_write = True
            self.header_action_btn.pack_forget()
            self._set_conn_status("已解锁写入", AMBER)
            self._log("用户已手动解除未验证 EC 的只读保护。")

    def _current_poll_ms(self) -> int:
        if self._guard_fast_poll and self.guard_enabled_var.get():
            return 700
        base = max(1000, min(10000, int(self.cfg.get("poll_interval_ms", 1500))))
        return max(4000, base * 2) if self._hidden_to_tray else base

    def _schedule_poll(self) -> None:
        if self._closing:
            return
        with self._cmd_count_lock:
            busy_cmds = self._pending_cmds > 0
        if self.admin_ok and not self._poll_busy and not busy_cmds:
            self._poll_busy = True
            threading.Thread(target=self._poll_once, name="EcPoll", daemon=True).start()
        self.after(self._current_poll_ms(), self._schedule_poll)

    def _poll_once(self) -> None:
        try:
            need_curves = not self._curves_loaded_once
            want_acpi = bool(self.cfg.get("thermal_guard_enabled") and self.cfg.get("guard_use_acpi_temp", True))
            st = self.ec.get_status(include_curves=need_curves, include_acpi=want_acpi)
            sp = get_system_power_status()
            gt = self.gpu_ctrl.get_telemetry(ec_gpu_temp=st.gpu_temp) if self.gpu_ctrl.available else None
            self._curves_loaded_once = True
            self._post_ui(
                lambda s=st, p=sp, g=gt, sc=need_curves: self._update_ui_from_status(
                    s, sync_curves=sc, sys_power=p, gpu_tele=g, run_guard=True
                )
            )
            if self.demo_mode:
                self._set_conn_status("模拟模式", PURPLE)
            elif not self.ec.is_ec_verified and not self.ec.allow_unverified_write:
                self._set_conn_status("只读保护", AMBER)
            else:
                self._set_conn_status("已连接", GREEN)
        except Exception as exc:
            self._set_conn_status("重连中...", AMBER)
            try:
                self.ec.reconnect()
                st = self.ec.get_status(include_curves=not self._curves_loaded_once)
                sp = get_system_power_status()
                self._post_ui(lambda s=st, p=sp: self._update_ui_from_status(s, sys_power=p))
                self._set_conn_status("已恢复", GREEN)
                self._log("WMI 连接已自动重连。")
            except Exception:
                self._log(f"读取遥测失败: {exc}")
        finally:
            self._poll_busy = False

    # ------------------------------------------------------------------ UI update

    def _update_ui_from_status(
        self,
        st: EcStatus,
        *,
        sync_curves: bool = False,
        sys_power: Optional[SystemPowerStatus] = None,
        gpu_tele: Optional[GpuTelemetry] = None,
        run_guard: bool = False,
    ) -> None:
        if sys_power is not None:
            self._last_sys_power = sys_power
        if gpu_tele is not None or st.gpu_temp <= 0:
            self._last_gpu_tele = gpu_tele
        sp = self._last_sys_power
        gt = self._last_gpu_tele

        # Telemetry cards
        self.cpu_temp_var.set(f"{st.cpu_temp} °C")
        self.cpu_val_lbl.configure(fg=temp_color(st.cpu_temp))
        cpu_rpm_txt = f"{st.cpu_rpm} RPM" if st.cpu_rpm > 0 else "0 RPM (停转)"
        self.cpu_sub_var.set(f"{cpu_rpm_txt} · 占空比 {st.cpu_duty}%")

        self.gpu_temp_var.set(f"{st.gpu_temp} °C")
        self.gpu_val_lbl.configure(fg=temp_color(st.gpu_temp))
        gpu_rpm_txt = f"{st.gpu_rpm} RPM" if st.gpu_rpm > 0 else "0 RPM (停转)"
        self.gpu_sub_var.set(f"{gpu_rpm_txt} · 档位 #{st.fan_step}")

        ac_txt = "电源" if sp.ac_online else ("电池" if sp.ac_online is False else "未知")
        if sp.battery_percent is not None:
            self.bat_main_var.set(f"{sp.battery_percent}% · {ac_txt}")
        else:
            self.bat_main_var.set(f"上限 {st.battery_limit}%")
        self.bat_sub_var.set(f"上限 {st.battery_limit}% · {st.charge_ma} mA ({format_charge_state(st.charge_state)})")

        scen_label = str(SCENARIOS.get(st.scenario, {}).get("label", st.scenario))
        self.mode_main_var.set(scen_label)
        if st.fan_mode_mismatch:
            self.mode_sub_var.set("⚠ D4/34 寄存器不一致 · 建议重应用")
            self.mode_val_lbl.configure(fg=AMBER)
        else:
            self.mode_val_lbl.configure(fg=FG)
            self.mode_sub_var.set(
                f"曲线: {'高级' if st.advanced_fan else '自动'} · 强冷: {'开' if st.cooler_boost else '关'}"
            )

        self.raw_reg_var.set(
            f"D2={st.d2:02X} D3={st.d3:02X} D4={st.d4:02X} D6={st.d6:02X} 34={st.r34:02X} 98={st.r98:02X}"
        )

        # Scenario buttons
        for key, btn in self._scenario_buttons.items():
            btn.configure(bg=ACCENT if key == st.scenario else CARD_ALT, fg="#ffffff" if key == st.scenario else FG)

        # Cooler Boost toggle
        if st.cooler_boost:
            self.boost_btn.configure(text="Cooler Boost 强冷: 开", bg=RED, fg="#ffffff")
        else:
            self.boost_btn.configure(text="Cooler Boost 强冷: 关", bg=CARD_ALT, fg=FG)

        # Advanced fan toggle
        if st.advanced_fan:
            self.adv_btn.configure(text="高级曲线: 开", bg=GREEN, fg="#0c1118")
        else:
            self.adv_btn.configure(text="高级曲线: 关 (自动)", bg=CARD_ALT, fg=FG)

        # Battery limit highlight
        for pct, btn in self._battery_buttons.items():
            btn.configure(bg="#7a56d6" if pct == st.battery_limit else CARD_ALT, fg="#ffffff" if pct == st.battery_limit else FG)

        # Live temperature markers on curves
        self.cpu_curve_card.set_live_temp(st.cpu_temp)
        self.gpu_curve_card.set_live_temp(st.gpu_temp)

        if sync_curves:
            self._hw_cpu_curve = list(st.cpu_curve)
            self._hw_gpu_curve = list(st.gpu_curve)
            self.cpu_curve_card.set_curve(st.cpu_curve, st.cpu_temps)
            self.gpu_curve_card.set_curve(st.gpu_curve, st.gpu_temps)
            self.custom_bat_var.set(st.battery_limit)

        # Update per-chip badges (CPU cap + Optimus-safe GPU telemetry)
        c_cap = self.cpu_ctrl.current_freq_cap_mhz
        c_bm = CPU_BOOST_MODES.get(self.cpu_ctrl.current_boost_mode, "")
        if self.cpu_ctrl.is_throttle_clamped:
            self.cpu_cap_badge.set("⚠ 99% 紧急限频")
        elif c_cap > 0:
            self.cpu_cap_badge.set(f"上限 {c_cap} MHz · {c_bm}")
        else:
            self.cpu_cap_badge.set(f"不限频率 · {c_bm}")

        if not self.gpu_ctrl.available:
            self.gpu_tele_badge.set("未检测到 NVIDIA GPU")
        elif st.gpu_temp <= 0:
            self.gpu_tele_badge.set("dGPU 休眠中 (不唤醒)")
        elif gt is not None:
            cap_txt = f" · 上限{gt.locked_max_mhz}" if gt.locked_max_mhz > 0 else ""
            throt_txt = " ⚠热降频" if gt.thermal_throttling else ""
            self.gpu_tele_badge.set(f"{gt.power_w:.0f}W · {gt.graphics_mhz}MHz{cap_txt}{throt_txt}")
        else:
            cap_txt = f"上限 {self.gpu_ctrl.locked_max_mhz} MHz" if self.gpu_ctrl.locked_max_mhz > 0 else "不限频率"
            self.gpu_tele_badge.set(cap_txt)

        self._last_status = st
        self._refresh_dirty_badge()

        # Run 4-tier Smart Thermal Guard on poll updates
        if run_guard and self.thermal_guard.settings.enabled and (self.ec.is_ec_verified or self.ec.allow_unverified_write):
            decision = self.thermal_guard.evaluate(
                st,
                base_cpu_curve=list(self.cfg.get("cpu_curve", DEFAULT_CPU_CURVE)),
                base_gpu_curve=list(self.cfg.get("gpu_curve", DEFAULT_GPU_CURVE)),
                acpi_temp=st.acpi_temp,
                gpu_control_available=self.gpu_ctrl.available,
                now=time.monotonic(),
            )
            self._handle_guard_decision(decision)

        # Sync system tray tooltip & icon color
        guard_state = self._last_guard_decision.state
        if guard_state in ("emergency", "downshifted", "stepping"):
            tray_accent = RED if guard_state == "emergency" else AMBER
        else:
            tray_accent = RED if st.cooler_boost else (GREEN if st.advanced_fan else ACCENT)
        guard_tag = f" | {self._last_guard_decision.summary}" if self.guard_enabled_var.get() else ""
        tip = (
            f"Alpha 17 C7VF · {scen_label}\n"
            f"CPU {st.cpu_temp}°C ({st.cpu_rpm} RPM) | GPU {st.gpu_temp}°C ({st.gpu_rpm} RPM)\n"
            f"电池上限 {st.battery_limit}%{' | 强冷开' if st.cooler_boost else ''}{guard_tag}"
        )
        self.tray.update_state(
            tooltip=tip,
            accent=tray_accent,
            scenario=st.scenario,
            cooler_boost=st.cooler_boost,
            advanced_fan=st.advanced_fan,
            battery_limit=st.battery_limit,
            guard_enabled=bool(self.guard_enabled_var.get()),
        )

    def _refresh_guard_badge(self, decision: ThermalDecision) -> None:
        self._last_guard_decision = decision
        self._guard_fast_poll = decision.fast_poll
        color_map = {
            "off": MUTED,
            "idle": GREEN,
            "dynamic": ACCENT,
            "boost": AMBER,
            "stepping": AMBER,
            "downshifted": AMBER,
            "emergency": RED,
        }
        self.guard_status_var.set(decision.summary)
        self.guard_status_lbl.configure(fg=color_map.get(decision.state, MUTED))

    def _handle_guard_decision(self, dec: ThermalDecision) -> None:
        self._refresh_guard_badge(dec)
        for msg in dec.logs:
            self._log(msg)

        has_hw_action = any(
            [
                dec.set_cooler_boost is not None,
                dec.set_scenario is not None,
                dec.set_curves is not None,
                dec.restore_user_curves,
                dec.set_cpu_freq_mhz is not None,
                dec.set_gpu_clock_mhz is not None,
                dec.set_turbo_clamp is not None,
            ]
        )
        if not has_hw_action:
            return

        user_cpu = list(self.cfg.get("cpu_curve", DEFAULT_CPU_CURVE))
        user_gpu = list(self.cfg.get("gpu_curve", DEFAULT_GPU_CURVE))
        user_adv = bool(self.cfg.get("advanced_fan", False))

        def work() -> None:
            if dec.set_cpu_freq_mhz is not None:
                ok = self.cpu_ctrl.set_freq_cap(dec.set_cpu_freq_mhz, by_guard=True)
                if not ok:
                    self._log("警告: 调整 CPU 频率上限 (PROCFREQMAX) 失败。")
            if dec.set_gpu_clock_mhz is not None and self.gpu_ctrl.available:
                ok, msg = self.gpu_ctrl.set_clock_cap(dec.set_gpu_clock_mhz, by_guard=True)
                if not ok:
                    self._log(f"警告: 调整 GPU 核心频率上限失败: {msg}")
            if dec.set_turbo_clamp is not None:
                ok = self.cpu_ctrl.set_throttle_clamp(dec.set_turbo_clamp, cap_percent=99)
                if not ok:
                    self._log("警告: 修改 Windows 处理器最大状态失败（powrprof.dll 返回异常）。")
            if dec.set_scenario is not None:
                self.ec.set_scenario(dec.set_scenario)
            if dec.set_cooler_boost is not None:
                self.ec.set_cooler_boost(dec.set_cooler_boost)
            if dec.set_curves is not None:
                cpu_c, gpu_c = dec.set_curves
                self.ec.set_fan_curves(cpu_c, gpu_c)
                if dec.enable_advanced_fan:
                    self.ec.set_fan_mode(True)
            elif dec.restore_user_curves:
                self.ec.set_fan_curves(user_cpu, user_gpu)
                self.ec.set_fan_mode(user_adv)
            time.sleep(0.12)
            st = self.ec.get_status(include_curves=False)
            self._post_ui(lambda s=st: self._update_ui_from_status(s))

        self._submit_cmd(work, "温控护盾调节")

    def _on_toggle_guard(self) -> None:
        enabled = bool(self.guard_enabled_var.get())
        self.cfg["thermal_guard_enabled"] = enabled
        self._save_cfg()
        self.thermal_guard.update_settings(GuardSettings.from_config(self.cfg))
        if enabled:
            if self._last_status is not None:
                self.thermal_guard.notify_user_scenario(self._last_status.scenario)
            self._refresh_guard_badge(ThermalDecision(state="idle", summary="护盾守护中 (已启动)"))
            self._log(
                f"已开启智能温控护盾（强冷≥{self.cfg['guard_boost_cpu_temp']}°C / "
                f"降档≥{self.cfg['guard_stepdown_cpu_temp']}°C / 紧急≥{self.cfg['guard_emergency_cpu_temp']}°C）。"
            )
        else:
            dec = self.thermal_guard.reset_for_disable()
            self._handle_guard_decision(dec)

    def _toggle_guard_from_tray(self) -> None:
        self.guard_enabled_var.set(not self.guard_enabled_var.get())
        self._on_toggle_guard()

    def _open_guard_settings(self) -> None:
        def on_saved() -> None:
            self._save_cfg()
            self.thermal_guard.update_settings(GuardSettings.from_config(self.cfg))
            self._log(
                f"已更新温控护盾参数: 强冷≥{self.cfg['guard_boost_cpu_temp']}°C, "
                f"降档≥{self.cfg['guard_stepdown_cpu_temp']}°C, 紧急≥{self.cfg['guard_emergency_cpu_temp']}°C。"
            )

        ThermalGuardDialog(self, self.cfg, on_saved)

    def _refresh_dirty_badge(self) -> None:
        if self._hw_cpu_curve is None or self._hw_gpu_curve is None:
            self.dirty_lbl.configure(text="")
            return
        dirty = (
            self.cpu_curve_card.get_curve() != self._hw_cpu_curve
            or self.gpu_curve_card.get_curve() != self._hw_gpu_curve
        )
        self.dirty_lbl.configure(text="● 有未应用的曲线修改" if dirty else "")

    # ------------------------------------------------------------------ Actions

    def _apply_saved_chip_tuning(self) -> None:
        cpu_mhz = int(self.cfg.get("cpu_freq_cap_mhz", 0))
        cpu_bm = int(self.cfg.get("cpu_boost_mode", 2))
        gpu_mhz = int(self.cfg.get("gpu_clock_cap_mhz", 0))
        if cpu_mhz > 0 or cpu_bm != 2:
            self.cpu_ctrl.set_freq_cap(cpu_mhz, by_guard=False)
            self.cpu_ctrl.set_boost_mode(cpu_bm)
        if gpu_mhz > 0 and self.gpu_ctrl.available:
            self.gpu_ctrl.set_clock_cap(gpu_mhz, by_guard=False)

    def _on_cpu_freq_preset(self, label: str) -> None:
        mhz = 0 if label == "无限制" else int(label.split()[0])
        self.cpu_freq_var.set(mhz)
        self._apply_cpu_freq_cap(mhz)

    def _apply_cpu_freq_cap(self, explicit_mhz: Optional[int] = None) -> None:
        try:
            raw = int(self.cpu_freq_var.get()) if explicit_mhz is None else int(explicit_mhz)
        except Exception:
            raw = 0
        mhz = 0 if raw <= 0 else max(1500, min(6000, raw))
        self.cpu_freq_var.set(mhz)
        self.cpu_freq_preset_var.set("无限制" if mhz == 0 else f"{mhz} MHz")
        self.cfg["cpu_freq_cap_mhz"] = mhz
        self.thermal_guard.notify_user_cpu_freq(mhz)
        self._save_cfg()

        def work() -> None:
            ok = self.cpu_ctrl.set_freq_cap(mhz, by_guard=False)
            if ok:
                txt = "无限制" if mhz == 0 else f"{mhz} MHz"
                self._log(f"已独立设置 CPU 频率上限 (PROCFREQMAX): {txt}")
                if self._last_status:
                    st = self._last_status
                    self._post_ui(lambda s=st: self._update_ui_from_status(s))
            else:
                self._log("设置 CPU 频率上限失败（powrprof.dll 返回异常）。")

        self._submit_cmd(work, "设置 CPU 频率上限")

    def _on_cpu_boost_mode(self, label: str) -> None:
        mode = BOOST_LABEL_TO_MODE.get(label, 2)
        self.cfg["cpu_boost_mode"] = mode
        self._save_cfg()

        def work() -> None:
            ok = self.cpu_ctrl.set_boost_mode(mode)
            if ok:
                self._log(f"已独立设置 CPU 睿频策略 (PERFBOOSTMODE): {label}")
                if self._last_status:
                    st = self._last_status
                    self._post_ui(lambda s=st: self._update_ui_from_status(s))
            else:
                self._log("设置 CPU 睿频策略失败。")

        self._submit_cmd(work, "设置 CPU 睿频策略")

    def _on_gpu_clock_preset(self, label: str) -> None:
        mhz = 0 if label == "无限制" else int(label.split()[0])
        self.gpu_clock_var.set(mhz)
        self._apply_gpu_clock_cap(mhz)

    def _apply_gpu_clock_cap(self, explicit_mhz: Optional[int] = None) -> None:
        if not self.gpu_ctrl.available:
            self._log("未检测到可用 NVIDIA GPU / NVML，无法调整 GPU 核心频限。")
            return
        try:
            raw = int(self.gpu_clock_var.get()) if explicit_mhz is None else int(explicit_mhz)
        except Exception:
            raw = 0
        mhz = 0 if raw <= 0 else max(900, min(3200, raw))
        self.gpu_clock_var.set(mhz)
        self.gpu_clock_preset_var.set("无限制" if mhz == 0 else f"{mhz} MHz")
        self.cfg["gpu_clock_cap_mhz"] = mhz
        self.thermal_guard.notify_user_gpu_clock(mhz)
        self._save_cfg()

        def work() -> None:
            ok, msg = self.gpu_ctrl.set_clock_cap(mhz, by_guard=False)
            self._log(msg if ok else f"设置 GPU 核心频限失败: {msg}")
            if ok and self._last_status:
                st = self._last_status
                gt = self.gpu_ctrl.get_telemetry(ec_gpu_temp=st.gpu_temp)
                self._post_ui(lambda s=st, g=gt: self._update_ui_from_status(s, gpu_tele=g))

        self._submit_cmd(work, "设置 GPU 核心频限")

    def _apply_scenario(self, mode: str) -> None:
        if mode not in SCENARIOS:
            return
        self.thermal_guard.notify_user_scenario(mode)
        self.cfg["scenario"] = mode
        if mode == "silent":
            self.cfg["advanced_fan"] = False
        self._save_cfg()

        def work() -> None:
            self.ec.set_scenario(mode)
            time.sleep(0.15)
            st = self.ec.get_status(include_curves=False)
            self._post_ui(lambda s=st: self._update_ui_from_status(s))
            self._log(
                f"已切换场景: {SCENARIOS[mode]['label']} "
                f"(D2={st.d2:02X} D3={st.d3:02X} D4={st.d4:02X} D6={st.d6:02X})"
            )

        self._submit_cmd(work, "切换场景")

    def _toggle_boost(self) -> None:
        cur = self._last_status
        target = not (cur.cooler_boost if cur else bool(self.cfg.get("cooler_boost", False)))
        self.thermal_guard.notify_user_boost(target)
        self.cfg["cooler_boost"] = target
        self._save_cfg()

        def work() -> None:
            self.ec.set_cooler_boost(target)
            time.sleep(0.15)
            st = self.ec.get_status(include_curves=False)
            self._post_ui(lambda s=st: self._update_ui_from_status(s))
            self._log(f"Cooler Boost 强冷已{'开启' if target else '关闭'} (0x98={st.r98:02X})")

        self._submit_cmd(work, "切换强冷")

    def _toggle_advanced_fan(self) -> None:
        cur = self._last_status
        target = not (cur.advanced_fan if cur else bool(self.cfg.get("advanced_fan", False)))
        cpu_c = self.cpu_curve_card.get_curve()
        gpu_c = self.gpu_curve_card.get_curve()
        if target and not self._confirm_curve_safety(cpu_c, gpu_c):
            return
        self.cfg["advanced_fan"] = target
        if target:
            self.cfg["cpu_curve"] = cpu_c
            self.cfg["gpu_curve"] = gpu_c
        self._save_cfg()

        def work() -> None:
            if target:
                self.ec.set_fan_curves(cpu_c, gpu_c)
            self.ec.set_fan_mode(target)
            time.sleep(0.15)
            st = self.ec.get_status(include_curves=True)
            self._post_ui(lambda s=st: self._update_ui_from_status(s, sync_curves=True))
            self._log(f"风扇模式已切换为: {'高级自定义曲线' if target else '自动'} (D4={st.d4:02X} 34={st.r34:02X})")

        self._submit_cmd(work, "切换风扇模式")

    def _confirm_curve_safety(self, cpu_c: List[int], gpu_c: List[int]) -> bool:
        if cpu_c[5] < 30 or gpu_c[5] < 30:
            return messagebox.askyesno(
                "高温风扇转速过低提醒",
                f"检测到最高温度档位转速偏低：\nCPU 85°C = {cpu_c[5]}%\nGPU 80°C = {gpu_c[5]}%\n\n"
                "高负载时可能导致过热降频。确定仍要写入硬件吗？",
                icon="warning",
                default="no",
            )
        return True

    def _apply_curves(self) -> None:
        cpu_c = self.cpu_curve_card.get_curve()
        gpu_c = self.gpu_curve_card.get_curve()
        if not self._confirm_curve_safety(cpu_c, gpu_c):
            return
        self.cfg["cpu_curve"] = cpu_c
        self.cfg["gpu_curve"] = gpu_c
        self.cfg["advanced_fan"] = True
        self.thermal_guard._last_written_curves = None
        self._save_cfg()

        def work() -> None:
            self.ec.set_fan_curves(cpu_c, gpu_c)
            self.ec.set_fan_mode(True)
            time.sleep(0.2)
            st = self.ec.get_status(include_curves=True)
            self._post_ui(lambda s=st: self._update_ui_from_status(s, sync_curves=True))
            self._log(f"已应用风扇曲线: CPU={cpu_c} GPU={gpu_c}")

        self._submit_cmd(work, "应用风扇曲线")

    def _read_curves_from_hw(self) -> None:
        def work() -> None:
            st = self.ec.get_status(include_curves=True)
            self._post_ui(lambda s=st: self._update_ui_from_status(s, sync_curves=True))
            self._log(f"已从硬件读取曲线: CPU={st.cpu_curve} GPU={st.gpu_curve}")

        self._submit_cmd(work, "读取风扇曲线")

    def _load_curve_preset(self, preset_key: str) -> None:
        preset = FAN_CURVE_PRESETS[preset_key]
        self.cpu_curve_card.set_curve(list(preset["cpu"]))
        self.gpu_curve_card.set_curve(list(preset["gpu"]))
        self._refresh_dirty_badge()
        self._log(f"已载入预设「{preset['label']}」（点击「应用自定义曲线」或 Ctrl+S 写入硬件）。")

    def _apply_battery_limit(self, pct: int) -> None:
        pct = max(60, min(100, int(pct)))
        self.cfg["battery_limit"] = pct
        self.custom_bat_var.set(pct)
        self._save_cfg()

        def work() -> None:
            self.ec.set_battery_limit(pct)
            time.sleep(0.15)
            st = self.ec.get_status(include_curves=False)
            self._post_ui(lambda s=st: self._update_ui_from_status(s))
            self._log(f"已设置电池充电上限: {pct}% (读回 {st.battery_limit}%)")

        self._submit_cmd(work, "设置电池上限")

    def _apply_custom_battery_limit(self) -> None:
        try:
            pct = int(self.custom_bat_var.get())
        except Exception:
            pct = 60
        pct = max(60, min(100, pct))
        self.custom_bat_var.set(pct)
        self._apply_battery_limit(pct)

    def _save_prefs_cfg(self) -> None:
        self.cfg["auto_reapply_on_wake"] = bool(self.auto_wake_var.get())
        try:
            delay = max(1, min(15, int(self.wake_delay_var.get())))
        except Exception:
            delay = 3
        self.wake_delay_var.set(delay)
        self.cfg["wake_delay_sec"] = delay
        self.cfg["apply_on_start"] = bool(self.apply_start_var.get())
        self.cfg["minimize_to_tray"] = bool(self.min_tray_var.get())
        self.cfg["monotonic_curve"] = bool(self.monotonic_var.get())
        self.cfg["auto_switch_power"] = bool(self.auto_power_var.get())
        self.cfg["ac_scenario"] = SCENARIO_LABEL_TO_KEY.get(self.ac_scen_var.get(), "balanced")
        self.cfg["battery_scenario"] = SCENARIO_LABEL_TO_KEY.get(self.bat_scen_var.get(), "silent")
        self._save_cfg()

    def _toggle_autostart(self) -> None:
        want = bool(self.autostart_var.get())
        if not is_admin() and not self.demo_mode:
            self.autostart_var.set(not want)
            messagebox.showwarning("需要管理员权限", "注册/取消高权限开机自启计划任务需要管理员权限。")
            return
        ok, msg = set_autostart(want, self.script_path)
        if not ok:
            self.autostart_var.set(not want)
            self._log(f"开机自启设置失败: {msg}")
            messagebox.showerror("计划任务设置失败", msg)
        else:
            self._log(msg)

    def _elevate_self(self) -> None:
        if relaunch_as_admin(self.script_path):
            self._shutdown()
        else:
            self._log("用户取消了管理员提权或提权失败。")

    def _reapply_saved_profile(self, reason: str = "手动重应用") -> None:
        if not self.admin_ok:
            self._log(f"{reason} 跳过：当前非管理员权限。")
            return
        snapshot = dict(self.cfg)

        def work() -> None:
            self._log(f"{reason}: 正在重连 MSI_ACPI 并重新下发目标配置...")
            self.ec.reconnect()
            st = self.ec.apply_profile(snapshot)
            self._apply_saved_chip_tuning()
            self._post_ui(lambda s=st: self._update_ui_from_status(s, sync_curves=True))
            issues = verify_profile(st, snapshot)
            if issues:
                self._log(f"{reason} 完成但存在校验差异: " + "; ".join(issues))
            else:
                self._log(
                    f"{reason} 完成并校验通过: 场景={st.scenario} 高级风扇={st.advanced_fan} "
                    f"强冷={st.cooler_boost} 电池上限={st.battery_limit}%"
                )

        self._submit_cmd(work, reason)

    # ------------------------------------------------------------------ Power & Tray events

    def _on_system_resume(self, wparam: int) -> None:
        kind = "自动唤醒" if wparam == PBT_APMRESUMEAUTOMATIC else "人工唤醒"
        if not self.admin_ok:
            self._log(f"检测到系统{kind}，但当前未以管理员身份运行，跳过恢复。")
            return
        if not self.cfg.get("auto_reapply_on_wake", True):
            self._log(f"检测到系统{kind}，但已关闭唤醒自动恢复。")
            return
        delay = max(1, min(15, int(self.cfg.get("wake_delay_sec", 3))))
        self._resume_gen += 1
        gen = self._resume_gen
        self._log(f"检测到系统{kind}，将在 {delay} 秒后重新下发并校验 EC 状态...")

        def delayed() -> None:
            time.sleep(delay)
            if not self._closing and gen == self._resume_gen:
                self._reapply_saved_profile(reason=f"睡眠{kind}自动恢复")

        threading.Thread(target=delayed, name="WakeDelay", daemon=True).start()

    def _on_power_source_change(self, ac_online: bool) -> None:
        src = "外接电源 (AC)" if ac_online else "电池供电 (DC)"
        self._log(f"检测到电源切换: {src}")
        if not self.admin_ok or not self.cfg.get("auto_switch_power", False):
            return
        target = str(self.cfg["ac_scenario"] if ac_online else self.cfg["battery_scenario"])
        if target in SCENARIOS:
            self._log(f"电源联动：自动切换场景为「{SCENARIOS[target]['label']}」...")
            self._post_ui(lambda m=target: self._apply_scenario(m))

    def _hide_to_tray(self, *, silent: bool = False) -> None:
        self._hidden_to_tray = True
        self.withdraw()
        if not silent and not self._tray_hint_shown:
            self._tray_hint_shown = True
            self._log("窗口已最小化至系统托盘，睡眠唤醒守护继续在后台运行（单击托盘图标恢复，右键快捷切换）。")

    def _show_from_tray(self) -> None:
        if self._closing:
            return
        self._hidden_to_tray = False
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _on_window_close_button(self) -> None:
        if self.min_tray_var.get():
            self._hide_to_tray()
        else:
            self._shutdown()

    def _shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.cpu_ctrl.restore_guard_overrides()
        except Exception:
            pass
        try:
            self.gpu_ctrl.close()
        except Exception:
            pass
        try:
            self.power_watcher.stop()
        except Exception:
            pass
        try:
            self.tray.stop()
        except Exception:
            pass
        try:
            self._cmd_executor.shutdown(wait=False)
        except Exception:
            pass
        try:
            self.ec.close()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MSI Alpha 17 C7VF Native ACPI-WMI Controller")
    parser.add_argument("--minimized", action="store_true", help="静默启动到系统托盘")
    parser.add_argument("--demo", action="store_true", help="使用内存仿真 EC 启动（便于无真机调试）")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    enable_dpi_awareness()

    instance_lock: Optional[SingleInstanceLock] = None
    if not args.demo:
        instance_lock = SingleInstanceLock()
        if not instance_lock.acquire():
            notify_existing_instance()
            return 0

    try:
        app = Alpha17App(demo=args.demo, start_minimized=args.minimized)
        app.mainloop()
        return 0
    finally:
        if instance_lock is not None:
            instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())

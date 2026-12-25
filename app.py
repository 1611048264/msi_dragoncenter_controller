"""Dark-themed Tkinter GUI for MSI Alpha 17 C7VF (native ACPI-WMI, no drivers)."""

from __future__ import annotations

import ctypes
from datetime import datetime
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext
from typing import Dict, List, Optional

from config import load_config, save_config
from msi_ec import (
    DEFAULT_CPU_CURVE,
    DEFAULT_CPU_TEMPS,
    DEFAULT_GPU_CURVE,
    DEFAULT_GPU_TEMPS,
    SCENARIOS,
    EcStatus,
    MsiEcClient,
    is_admin,
)
from power_watch import PBT_APMRESUMEAUTOMATIC, PowerResumeWatcher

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

FONT_TITLE = ("Microsoft YaHei UI", 14, "bold")
FONT_SECTION = ("Microsoft YaHei UI", 10, "bold")
FONT_BODY = ("Microsoft YaHei UI", 9)
FONT_SMALL = ("Microsoft YaHei UI", 8)
FONT_VALUE = ("Consolas", 16, "bold")
FONT_MONO = ("Consolas", 8)


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class FanCurveCard(tk.Frame):
    """Compact 6-slider fan curve editor for CPU or GPU."""

    def __init__(self, master: tk.Widget, title: str, temps: List[int], initial: List[int]) -> None:
        super().__init__(master, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER)
        self.title_var = tk.StringVar(value=title)
        self.temp_labels: List[tk.Label] = []
        self.val_vars: List[tk.IntVar] = []
        self.val_labels: List[tk.Label] = []

        hdr = tk.Label(self, textvariable=self.title_var, bg=CARD_ALT, fg=FG, font=FONT_SECTION)
        hdr.pack(anchor="w", padx=10, pady=(8, 2))

        grid = tk.Frame(self, bg=CARD_ALT)
        grid.pack(fill="x", padx=8, pady=(0, 8))

        for i in range(6):
            col = tk.Frame(grid, bg=CARD_ALT)
            col.grid(row=0, column=i, padx=4, sticky="n")
            grid.columnconfigure(i, weight=1)

            v = tk.IntVar(value=int(initial[i]))
            vl = tk.Label(col, text=f"{v.get()}%", bg=CARD_ALT, fg=ACCENT, font=FONT_SMALL)
            vl.pack()

            scale = tk.Scale(
                col,
                from_=150,
                to=0,
                orient="vertical",
                variable=v,
                showvalue=False,
                length=105,
                width=12,
                sliderlength=14,
                bg=CARD_ALT,
                fg=FG,
                troughcolor="#0e1118",
                activebackground=ACCENT,
                highlightthickness=0,
                bd=0,
                command=lambda val, lbl=vl: lbl.configure(text=f"{int(float(val))}%"),
            )
            scale.pack(pady=2)

            tl = tk.Label(col, text=f"{temps[i]}°C", bg=CARD_ALT, fg=MUTED, font=FONT_SMALL)
            tl.pack()

            self.val_vars.append(v)
            self.val_labels.append(vl)
            self.temp_labels.append(tl)

    def get_curve(self) -> List[int]:
        return [max(0, min(150, int(v.get()))) for v in self.val_vars]

    def set_curve(self, speeds: List[int], temps: Optional[List[int]] = None) -> None:
        for i, spd in enumerate(speeds[:6]):
            clamped = max(0, min(150, int(spd)))
            self.val_vars[i].set(clamped)
            self.val_labels[i].configure(text=f"{clamped}%")
        if temps:
            for i, t in enumerate(temps[:6]):
                self.temp_labels[i].configure(text=f"{int(t)}°C")


class Alpha17App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Alpha 17 C7VF 控制器 (Native WMI)")
        self.configure(bg=BG)
        self.geometry("820x740")
        self.minsize(760, 680)

        self.cfg = load_config()
        self.ec = MsiEcClient()
        self.power_watcher = PowerResumeWatcher(self._on_system_resume)
        self._closing = False
        self._poll_busy = False
        self._curves_loaded_once = False
        self._scenario_buttons: Dict[str, tk.Button] = {}
        self._battery_buttons: Dict[int, tk.Button] = {}

        self.admin_ok = is_admin()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if not self.admin_ok:
            self._log("提示: 当前未以管理员权限运行，MSI_ACPI 读写可能会失败。")
            self._set_conn_status("需要管理员权限", AMBER)
        else:
            self._set_conn_status("正在连接...", AMBER)
            threading.Thread(target=self._init_connection, daemon=True).start()

        self.power_watcher.start()
        self._log("已启动 Windows 睡眠唤醒监听 (WM_POWERBROADCAST)。")
        self.after(1500, self._schedule_poll)

    def _build_ui(self) -> None:
        # Header
        header = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        header.pack(fill="x", padx=14, pady=(12, 8))

        left = tk.Frame(header, bg=CARD)
        left.pack(side="left", padx=14, pady=10)
        tk.Label(left, text="MSI Alpha 17 C7VF 控制器", bg=CARD, fg=FG, font=FONT_TITLE).pack(anchor="w")
        self.subtitle_var = tk.StringVar(value="原生 ACPI-WMI (MSI_ACPI) · 零驱动 · 正在探测 EC...")
        tk.Label(left, textvariable=self.subtitle_var, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(anchor="w")

        right = tk.Frame(header, bg=CARD)
        right.pack(side="right", padx=14, pady=10)
        self.conn_dot = tk.Label(right, text="●", bg=CARD, fg=AMBER, font=("Microsoft YaHei UI", 11))
        self.conn_dot.pack(side="left", padx=(0, 4))
        self.conn_var = tk.StringVar(value="初始化")
        tk.Label(right, textvariable=self.conn_var, bg=CARD, fg=FG, font=FONT_BODY).pack(side="left")

        # Telemetry cards row
        tele = tk.Frame(self, bg=BG)
        tele.pack(fill="x", padx=14, pady=4)
        for i in range(4):
            tele.columnconfigure(i, weight=1, uniform="tele")

        self.cpu_temp_var = tk.StringVar(value="-- °C")
        self.cpu_rpm_var = tk.StringVar(value="-- RPM")
        self.gpu_temp_var = tk.StringVar(value="-- °C")
        self.gpu_rpm_var = tk.StringVar(value="-- RPM")
        self.duty_var = tk.StringVar(value="-- %")
        self.step_var = tk.StringVar(value="档位 --")
        self.bat_var = tk.StringVar(value="-- %")
        self.charge_var = tk.StringVar(value="-- mA")

        self._make_metric_card(tele, 0, "CPU 温度 / 风扇", self.cpu_temp_var, self.cpu_rpm_var, ACCENT)
        self._make_metric_card(tele, 1, "GPU 温度 / 风扇", self.gpu_temp_var, self.gpu_rpm_var, GREEN)
        self._make_metric_card(tele, 2, "EC 目标占空比", self.duty_var, self.step_var, AMBER)
        self._make_metric_card(tele, 3, "电池上限 / 电流", self.bat_var, self.charge_var, "#b78bff")

        # Scenario selector card
        scen_card = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        scen_card.pack(fill="x", padx=14, pady=6)
        tk.Label(scen_card, text="运行场景 (Shift 模式)", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            anchor="w", padx=12, pady=(8, 4)
        )
        btn_row = tk.Frame(scen_card, bg=CARD)
        btn_row.pack(fill="x", padx=10, pady=(0, 10))
        for i, (key, spec) in enumerate(SCENARIOS.items()):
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
                pady=8,
                cursor="hand2",
                command=lambda k=key: self._apply_scenario(k),
            )
            b.grid(row=0, column=i, padx=4, sticky="ew")
            self._scenario_buttons[key] = b

        # Fan control & curves card
        fan_card = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        fan_card.pack(fill="x", padx=14, pady=6)

        fan_top = tk.Frame(fan_card, bg=CARD)
        fan_top.pack(fill="x", padx=12, pady=(8, 6))
        tk.Label(fan_top, text="风扇控制与自定义曲线 (0~150%)", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            side="left"
        )

        self.boost_btn = tk.Button(
            fan_top,
            text="Cooler Boost 强冷: 关",
            font=FONT_BODY,
            bg=CARD_ALT,
            fg=FG,
            activebackground=RED,
            activeforeground="#ffffff",
            relief="flat",
            padx=10,
            pady=4,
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
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._toggle_advanced_fan,
        )
        self.adv_btn.pack(side="right")

        curves_row = tk.Frame(fan_card, bg=CARD)
        curves_row.pack(fill="x", padx=10, pady=2)
        curves_row.columnconfigure(0, weight=1)
        curves_row.columnconfigure(1, weight=1)

        self.cpu_curve_card = FanCurveCard(curves_row, "CPU 风扇曲线", DEFAULT_CPU_TEMPS, self.cfg["cpu_curve"])
        self.cpu_curve_card.grid(row=0, column=0, padx=4, sticky="ew")

        self.gpu_curve_card = FanCurveCard(curves_row, "GPU 风扇曲线", DEFAULT_GPU_TEMPS, self.cfg["gpu_curve"])
        self.gpu_curve_card.grid(row=0, column=1, padx=4, sticky="ew")

        curve_actions = tk.Frame(fan_card, bg=CARD)
        curve_actions.pack(fill="x", padx=12, pady=(6, 10))
        tk.Button(
            curve_actions,
            text="应用自定义曲线 (自动开启高级模式)",
            font=FONT_BODY,
            bg=ACCENT,
            fg="#ffffff",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
            command=self._apply_curves,
        ).pack(side="left")

        tk.Button(
            curve_actions,
            text="从硬件读取",
            font=FONT_BODY,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
            command=self._read_curves_from_hw,
        ).pack(side="left", padx=6)

        tk.Button(
            curve_actions,
            text="恢复默认曲线",
            font=FONT_BODY,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
            command=self._reset_default_curves,
        ).pack(side="left")

        # Bottom row: battery + sleep resume protection
        bottom = tk.Frame(self, bg=BG)
        bottom.pack(fill="x", padx=14, pady=4)
        bottom.columnconfigure(0, weight=1)
        bottom.columnconfigure(1, weight=1)

        bat_card = tk.Frame(bottom, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        bat_card.grid(row=0, column=0, padx=(0, 5), sticky="nsew")
        tk.Label(bat_card, text="电池充电上限 (EC[0xD7])", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            anchor="w", padx=12, pady=(8, 6)
        )
        bat_btns = tk.Frame(bat_card, bg=CARD)
        bat_btns.pack(fill="x", padx=10, pady=(0, 10))
        for i, (pct, label) in enumerate([(60, "60% 最佳保养"), (80, "80% 平衡保养"), (100, "100% 长效使用")]):
            bat_btns.columnconfigure(i, weight=1)
            b = tk.Button(
                bat_btns,
                text=label,
                font=FONT_BODY,
                bg=CARD_ALT,
                fg=FG,
                relief="flat",
                pady=6,
                cursor="hand2",
                command=lambda p=pct: self._apply_battery_limit(p),
            )
            b.grid(row=0, column=i, padx=3, sticky="ew")
            self._battery_buttons[pct] = b

        wake_card = tk.Frame(bottom, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        wake_card.grid(row=0, column=1, padx=(5, 0), sticky="nsew")
        tk.Label(wake_card, text="睡眠唤醒自动恢复", bg=CARD, fg=FG, font=FONT_SECTION).pack(
            anchor="w", padx=12, pady=(8, 4)
        )
        wake_row = tk.Frame(wake_card, bg=CARD)
        wake_row.pack(fill="x", padx=12, pady=(0, 10))

        self.auto_wake_var = tk.BooleanVar(value=bool(self.cfg.get("auto_reapply_on_wake", True)))
        tk.Checkbutton(
            wake_row,
            text="唤醒后重发",
            variable=self.auto_wake_var,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
            font=FONT_BODY,
            command=self._save_wake_cfg,
        ).pack(side="left")

        tk.Label(wake_row, text="延迟(秒):", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(8, 2))
        self.wake_delay_var = tk.IntVar(value=int(self.cfg.get("wake_delay_sec", 3)))
        tk.Spinbox(
            wake_row,
            from_=1,
            to=15,
            width=3,
            textvariable=self.wake_delay_var,
            bg=CARD_ALT,
            fg=FG,
            buttonbackground=CARD_ALT,
            relief="flat",
            command=self._save_wake_cfg,
        ).pack(side="left")

        tk.Button(
            wake_row,
            text="立即重应用",
            font=FONT_SMALL,
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=8,
            pady=4,
            cursor="hand2",
            command=self._reapply_saved_profile,
        ).pack(side="right")

        # Log area
        log_card = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        log_card.pack(fill="both", expand=True, padx=14, pady=(6, 12))
        log_hdr = tk.Frame(log_card, bg=CARD)
        log_hdr.pack(fill="x", padx=12, pady=(6, 2))
        tk.Label(log_hdr, text="事件日志", bg=CARD, fg=MUTED, font=FONT_SMALL).pack(side="left")
        self.raw_reg_var = tk.StringVar(value="D2=-- D3=-- D4=-- D6=-- 34=-- 98=--")
        tk.Label(log_hdr, textvariable=self.raw_reg_var, bg=CARD, fg=MUTED, font=FONT_MONO).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            log_card,
            height=5,
            bg="#0e1118",
            fg="#c9d3e6",
            insertbackground=FG,
            relief="flat",
            font=FONT_MONO,
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(0, 8))

    def _make_metric_card(
        self,
        parent: tk.Widget,
        col: int,
        title: str,
        main_var: tk.StringVar,
        sub_var: tk.StringVar,
        accent: str,
    ) -> None:
        card = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        card.grid(row=0, column=col, padx=4, sticky="ew")
        bar = tk.Frame(card, bg=accent, height=2)
        bar.pack(fill="x")
        tk.Label(card, text=title, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(anchor="w", padx=10, pady=(6, 0))
        tk.Label(card, textvariable=main_var, bg=CARD, fg=FG, font=FONT_VALUE).pack(anchor="w", padx=10)
        tk.Label(card, textvariable=sub_var, bg=CARD, fg=MUTED, font=FONT_SMALL).pack(
            anchor="w", padx=10, pady=(0, 6)
        )

    def _log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {text}\n"

        def append() -> None:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line)
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        self.after(0, append)

    def _set_conn_status(self, text: str, color: str) -> None:
        self.after(0, lambda: (self.conn_var.set(text), self.conn_dot.configure(fg=color)))

    def _run_bg(self, fn, label: str) -> None:
        def task() -> None:
            try:
                fn()
            except Exception as exc:
                self._log(f"{label} 失败: {exc}")
                self._set_conn_status("通信异常", RED)

        threading.Thread(target=task, daemon=True).start()

    def _init_connection(self) -> None:
        try:
            ver = self.ec.connect()
            self.after(0, lambda: self.subtitle_var.set(f"原生 ACPI-WMI (MSI_ACPI) · 零驱动 · EC {ver}"))
            self._set_conn_status("已连接", GREEN)
            self._log(f"成功连接 MSI_ACPI，EC 固件: {ver}")
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st, sync_curves=True))
            self._curves_loaded_once = True
            if self.cfg.get("apply_on_start"):
                self._log("启动时自动应用已保存配置...")
                st2 = self.ec.apply_profile(self.cfg)
                self.after(0, lambda: self._update_ui_from_status(st2, sync_curves=True))
        except Exception as exc:
            self._set_conn_status("连接失败", RED)
            self._log(f"连接 MSI_ACPI 失败: {exc}")

    def _schedule_poll(self) -> None:
        if self._closing:
            return
        if self.admin_ok and not self._poll_busy:
            self._poll_busy = True
            threading.Thread(target=self._poll_once, daemon=True).start()
        self.after(1500, self._schedule_poll)

    def _poll_once(self) -> None:
        try:
            st = self.ec.get_status()
            sync = not self._curves_loaded_once
            self._curves_loaded_once = True
            self.after(0, lambda: self._update_ui_from_status(st, sync_curves=sync))
            self._set_conn_status("已连接", GREEN)
        except Exception as exc:
            self._set_conn_status("重连中...", AMBER)
            try:
                self.ec.reconnect()
                st = self.ec.get_status()
                self.after(0, lambda: self._update_ui_from_status(st))
                self._set_conn_status("已恢复", GREEN)
                self._log("WMI 连接已自动重连。")
            except Exception:
                self._log(f"读取遥测失败: {exc}")
        finally:
            self._poll_busy = False

    def _update_ui_from_status(self, st: EcStatus, sync_curves: bool = False) -> None:
        self.cpu_temp_var.set(f"{st.cpu_temp} °C")
        self.cpu_rpm_var.set(f"{st.cpu_rpm} RPM" if st.cpu_rpm > 0 else "0 RPM (停转)")
        self.gpu_temp_var.set(f"{st.gpu_temp} °C")
        self.gpu_rpm_var.set(f"{st.gpu_rpm} RPM" if st.gpu_rpm > 0 else "0 RPM (停转)")
        self.duty_var.set(f"{st.cpu_duty} %")
        self.step_var.set(f"当前风扇档位 #{st.fan_step}")
        self.bat_var.set(f"{st.battery_limit} %")
        state_str = "充电中" if st.charge_state == 3 else "保持/待机"
        self.charge_var.set(f"{st.charge_ma} mA · {state_str}")
        self.raw_reg_var.set(
            f"D2={st.d2:02X} D3={st.d3:02X} D4={st.d4:02X} D6={st.d6:02X} 34={st.r34:02X} 98={st.r98:02X}"
        )

        # Highlight scenario button
        for key, btn in self._scenario_buttons.items():
            if key == st.scenario:
                btn.configure(bg=ACCENT, fg="#ffffff")
            else:
                btn.configure(bg=CARD_ALT, fg=FG)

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
            if pct == st.battery_limit:
                btn.configure(bg="#7a56d6", fg="#ffffff")
            else:
                btn.configure(bg=CARD_ALT, fg=FG)

        if sync_curves:
            self.cpu_curve_card.set_curve(st.cpu_curve, st.cpu_temps)
            self.gpu_curve_card.set_curve(st.gpu_curve, st.gpu_temps)

        self._last_status = st

    def _apply_scenario(self, mode: str) -> None:
        self.cfg["scenario"] = mode
        if mode == "silent":
            self.cfg["advanced_fan"] = False
        save_config(self.cfg)

        def work() -> None:
            self.ec.set_scenario(mode)
            time.sleep(0.15)
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st))
            self._log(f"已切换场景: {SCENARIOS[mode]['label']} (D2={st.d2:02X} D3={st.d3:02X} D4={st.d4:02X} D6={st.d6:02X})")

        self._run_bg(work, "切换场景")

    def _toggle_boost(self) -> None:
        cur = getattr(self, "_last_status", None)
        target = not (cur.cooler_boost if cur else bool(self.cfg.get("cooler_boost", False)))
        self.cfg["cooler_boost"] = target
        save_config(self.cfg)

        def work() -> None:
            self.ec.set_cooler_boost(target)
            time.sleep(0.15)
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st))
            self._log(f"Cooler Boost 强冷已{'开启' if target else '关闭'} (0x98={st.r98:02X})")

        self._run_bg(work, "切换强冷")

    def _toggle_advanced_fan(self) -> None:
        cur = getattr(self, "_last_status", None)
        target = not (cur.advanced_fan if cur else bool(self.cfg.get("advanced_fan", False)))
        self.cfg["advanced_fan"] = target
        save_config(self.cfg)

        def work() -> None:
            if target:
                self.ec.set_fan_curves(self.cpu_curve_card.get_curve(), self.gpu_curve_card.get_curve())
            self.ec.set_fan_mode(target)
            time.sleep(0.15)
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st, sync_curves=True))
            self._log(f"风扇模式已切换为: {'高级自定义曲线' if target else '自动'} (D4={st.d4:02X} 34={st.r34:02X})")

        self._run_bg(work, "切换风扇模式")

    def _apply_curves(self) -> None:
        cpu_c = self.cpu_curve_card.get_curve()
        gpu_c = self.gpu_curve_card.get_curve()
        self.cfg["cpu_curve"] = cpu_c
        self.cfg["gpu_curve"] = gpu_c
        self.cfg["advanced_fan"] = True
        save_config(self.cfg)

        def work() -> None:
            self.ec.set_fan_curves(cpu_c, gpu_c)
            self.ec.set_fan_mode(True)
            time.sleep(0.2)
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st, sync_curves=True))
            self._log(f"已应用风扇曲线: CPU={cpu_c} GPU={gpu_c}")

        self._run_bg(work, "应用风扇曲线")

    def _read_curves_from_hw(self) -> None:
        def work() -> None:
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st, sync_curves=True))
            self._log(f"已从硬件读取曲线: CPU={st.cpu_curve} GPU={st.gpu_curve}")

        self._run_bg(work, "读取风扇曲线")

    def _reset_default_curves(self) -> None:
        self.cpu_curve_card.set_curve(DEFAULT_CPU_CURVE, DEFAULT_CPU_TEMPS)
        self.gpu_curve_card.set_curve(DEFAULT_GPU_CURVE, DEFAULT_GPU_TEMPS)
        self.cfg["cpu_curve"] = list(DEFAULT_CPU_CURVE)
        self.cfg["gpu_curve"] = list(DEFAULT_GPU_CURVE)
        save_config(self.cfg)
        self._log("界面曲线已恢复为出厂默认值（点击「应用自定义曲线」写入硬件）。")

    def _apply_battery_limit(self, pct: int) -> None:
        self.cfg["battery_limit"] = pct
        save_config(self.cfg)

        def work() -> None:
            self.ec.set_battery_limit(pct)
            time.sleep(0.15)
            st = self.ec.get_status()
            self.after(0, lambda: self._update_ui_from_status(st))
            self._log(f"已设置电池充电上限: {pct}% (读回 {st.battery_limit}%)")

        self._run_bg(work, "设置电池上限")

    def _save_wake_cfg(self) -> None:
        self.cfg["auto_reapply_on_wake"] = bool(self.auto_wake_var.get())
        try:
            self.cfg["wake_delay_sec"] = max(1, min(15, int(self.wake_delay_var.get())))
        except Exception:
            self.cfg["wake_delay_sec"] = 3
        save_config(self.cfg)

    def _reapply_saved_profile(self, reason: str = "手动重应用") -> None:
        def work() -> None:
            self._log(f"{reason}: 正在重连 MSI_ACPI 并重新下发目标配置...")
            self.ec.reconnect()
            st = self.ec.apply_profile(self.cfg)
            self.after(0, lambda: self._update_ui_from_status(st, sync_curves=True))
            self._log(
                f"{reason} 完成并校验: 场景={st.scenario} 高级风扇={st.advanced_fan} "
                f"强冷={st.cooler_boost} 电池上限={st.battery_limit}%"
            )

        self._run_bg(work, reason)

    def _on_system_resume(self, wparam: int) -> None:
        kind = "自动唤醒" if wparam == PBT_APMRESUMEAUTOMATIC else "人工唤醒"
        if not self.auto_wake_var.get():
            self._log(f"检测到系统{kind}，但已关闭自动重应用。")
            return
        delay = max(1, min(15, int(self.cfg.get("wake_delay_sec", 3))))
        self._log(f"检测到系统{kind}，将在 {delay} 秒后重新下发并校验 EC 状态...")

        def delayed() -> None:
            time.sleep(delay)
            if not self._closing:
                self._reapply_saved_profile(reason=f"睡眠{kind}自动恢复")

        threading.Thread(target=delayed, daemon=True).start()

    def _on_close(self) -> None:
        self._closing = True
        try:
            self.power_watcher.stop()
        except Exception:
            pass
        try:
            self.ec.close()
        except Exception:
            pass
        self.destroy()


def main() -> None:
    enable_dpi_awareness()
    app = Alpha17App()
    app.mainloop()


if __name__ == "__main__":
    main()

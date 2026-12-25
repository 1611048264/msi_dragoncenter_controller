"""4-tier adaptive thermal protection engine for MSI Alpha 17 C7VF.

Prevents 100°C+ PROCHOT / unrecoverable thermal throttling with surgical per-chip control:
  Tier 1: Fine-grained continuous CPU & GPU independent fan curve modulation + dT/dt lead
          with hardware fail-safe floor (never leaves EC with a flat low curve).
  Tier 2: Predictive & dual-source (EC + ACPI ThermalZone) automatic Cooler Boost.
  Tier 3A: Independent per-chip fine-grained frequency stepping ("whoever is hot gets trimmed"):
          - CPU hot -> step down Windows PROCFREQMAX (4600->4200->3800->3400->3000 MHz), GPU untouched.
          - GPU hot -> step down NVIDIA locked clock cap (2200->2000->1800->1600->1400->1200 MHz), CPU untouched.
  Tier 3B: Progressive EC Shift downshift (extreme -> high -> balanced -> low -> eco) when both
          chips overheat, emergency threshold hits, or fine stepping alone cannot arrest heat,
          plus reversible PROCTHROTTLEMAX=99% last-resort clamp and hysteresis-guarded recovery.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

from hw_tuning import CpuPowerController
from msi_ec import DEFAULT_CPU_TEMPS, DEFAULT_GPU_TEMPS, SCENARIOS, EcStatus

# Ordered from highest to lowest power dissipation
SHIFT_LADDER: Tuple[str, ...] = ("extreme", "high", "balanced", "low", "eco")

# Default fine-grained independent frequency step ladders (0 = unlimited)
DEFAULT_CPU_FREQ_LADDER: Tuple[int, ...] = (0, 4600, 4200, 3800, 3400, 3000)
DEFAULT_GPU_CLOCK_LADDER: Tuple[int, ...] = (0, 2200, 2000, 1800, 1600, 1400, 1200)

# Fail-safe hardware curve floor for nodes above the active temperature bracket.
CPU_SAFETY_FLOOR: Tuple[int, ...] = (0, 45, 55, 72, 95, 130)
GPU_SAFETY_FLOOR: Tuple[int, ...] = (0, 50, 62, 78, 100, 135)

GUARD_PRESETS: Dict[str, Dict[str, Any]] = {
    "balanced": {
        "label": "平衡防过热（推荐）",
        "dynamic_fan": True,
        "use_acpi_temp": True,
        "independent_cpu_freq": True,
        "independent_gpu_clock": True,
        "boost_cpu_temp": 88,
        "boost_gpu_temp": 82,
        "boost_acpi_temp": 95,
        "stepdown_cpu_temp": 91,
        "stepdown_gpu_temp": 85,
        "stepdown_acpi_temp": 97,
        "emergency_cpu_temp": 94,
        "emergency_acpi_temp": 99,
        "stepdown_hold_sec": 6,
        "recover_hold_sec": 20,
        "emergency_turbo_clamp": True,
    },
    "aggressive": {
        "label": "严苛防死锁（提前介入）",
        "dynamic_fan": True,
        "use_acpi_temp": True,
        "independent_cpu_freq": True,
        "independent_gpu_clock": True,
        "boost_cpu_temp": 84,
        "boost_gpu_temp": 78,
        "boost_acpi_temp": 92,
        "stepdown_cpu_temp": 88,
        "stepdown_gpu_temp": 82,
        "stepdown_acpi_temp": 95,
        "emergency_cpu_temp": 91,
        "emergency_acpi_temp": 97,
        "stepdown_hold_sec": 4,
        "recover_hold_sec": 25,
        "emergency_turbo_clamp": True,
    },
    "performance": {
        "label": "性能优先（仅高温兜底）",
        "dynamic_fan": True,
        "use_acpi_temp": True,
        "independent_cpu_freq": True,
        "independent_gpu_clock": True,
        "boost_cpu_temp": 90,
        "boost_gpu_temp": 84,
        "boost_acpi_temp": 97,
        "stepdown_cpu_temp": 93,
        "stepdown_gpu_temp": 87,
        "stepdown_acpi_temp": 99,
        "emergency_cpu_temp": 95,
        "emergency_acpi_temp": 101,
        "stepdown_hold_sec": 8,
        "recover_hold_sec": 15,
        "emergency_turbo_clamp": False,
    },
}


@dataclass
class GuardSettings:
    enabled: bool = False
    dynamic_fan: bool = True
    use_acpi_temp: bool = True
    independent_cpu_freq: bool = True
    independent_gpu_clock: bool = True
    boost_cpu_temp: int = 88
    boost_gpu_temp: int = 82
    boost_acpi_temp: int = 95
    stepdown_cpu_temp: int = 91
    stepdown_gpu_temp: int = 85
    stepdown_acpi_temp: int = 97
    emergency_cpu_temp: int = 94
    emergency_acpi_temp: int = 99
    stepdown_hold_sec: int = 6
    recover_hold_sec: int = 20
    emergency_turbo_clamp: bool = True
    slope_trigger_c_per_s: float = 4.0
    lookahead_sec: float = 2.5
    cpu_freq_ladder: Tuple[int, ...] = DEFAULT_CPU_FREQ_LADDER
    gpu_clock_ladder: Tuple[int, ...] = DEFAULT_GPU_CLOCK_LADDER

    @classmethod
    def from_config(cls, cfg: Dict[str, Any]) -> "GuardSettings":
        def ci(key: str, lo: int, hi: int, default: int) -> int:
            try:
                return max(lo, min(hi, int(cfg.get(key, default))))
            except Exception:
                return default

        boost_cpu = ci("guard_boost_cpu_temp", 70, 96, 88)
        step_cpu = max(boost_cpu + 1, ci("guard_stepdown_cpu_temp", 75, 98, 91))
        emerg_cpu = max(step_cpu + 1, ci("guard_emergency_cpu_temp", 80, 100, 94))

        boost_gpu = ci("guard_boost_gpu_temp", 65, 90, 82)
        step_gpu = max(boost_gpu + 1, ci("guard_stepdown_gpu_temp", 70, 93, 85))

        boost_acpi = ci("guard_boost_acpi_temp", 80, 102, 95)
        step_acpi = max(boost_acpi + 1, ci("guard_stepdown_acpi_temp", 84, 104, 97))
        emerg_acpi = max(step_acpi + 1, ci("guard_emergency_acpi_temp", 86, 106, 99))

        return cls(
            enabled=bool(cfg.get("thermal_guard_enabled", False)),
            dynamic_fan=bool(cfg.get("guard_dynamic_fan", True)),
            use_acpi_temp=bool(cfg.get("guard_use_acpi_temp", True)),
            independent_cpu_freq=bool(cfg.get("guard_independent_cpu_freq", True)),
            independent_gpu_clock=bool(cfg.get("guard_independent_gpu_clock", True)),
            boost_cpu_temp=boost_cpu,
            boost_gpu_temp=boost_gpu,
            boost_acpi_temp=boost_acpi,
            stepdown_cpu_temp=step_cpu,
            stepdown_gpu_temp=step_gpu,
            stepdown_acpi_temp=step_acpi,
            emergency_cpu_temp=emerg_cpu,
            emergency_acpi_temp=emerg_acpi,
            stepdown_hold_sec=ci("guard_stepdown_hold_sec", 2, 30, 6),
            recover_hold_sec=ci("guard_recover_hold_sec", 8, 120, 20),
            emergency_turbo_clamp=bool(cfg.get("guard_emergency_turbo_clamp", True)),
        )


@dataclass
class ThermalDecision:
    state: str = "idle"  # off | idle | dynamic | boost | stepping | downshifted | emergency
    summary: str = "护盾未开启"
    cpu_slope: float = 0.0
    gpu_slope: float = 0.0
    fast_poll: bool = False
    set_cooler_boost: Optional[bool] = None
    set_scenario: Optional[str] = None
    set_curves: Optional[Tuple[List[int], List[int]]] = None
    enable_advanced_fan: bool = False
    restore_user_curves: bool = False
    set_cpu_freq_mhz: Optional[int] = None
    set_gpu_clock_mhz: Optional[int] = None
    set_turbo_clamp: Optional[bool] = None
    logs: List[str] = field(default_factory=list)


def interpolate_speed(temp: float, temps: List[int], base_curve: List[int]) -> int:
    """Piecewise-linear fan speed interpolation with smooth high-temp ramp up to 150%."""
    if len(temps) != 6 or len(base_curve) != 6:
        return 50
    if temp <= temps[0]:
        return max(0, min(150, int(base_curve[0])))
    for i in range(5):
        t0, t1 = temps[i], temps[i + 1]
        if temp <= t1:
            span = max(1.0, float(t1 - t0))
            frac = (temp - t0) / span
            spd = base_curve[i] + frac * (base_curve[i + 1] - base_curve[i])
            return max(0, min(150, int(round(spd))))
    over = temp - temps[5]
    top_base = max(base_curve[5], 75)
    extra = over * 8.0
    return max(0, min(150, int(round(top_base + extra))))


def build_safe_floor_curve(
    temp: int,
    effective_temp: float,
    temps: List[int],
    base_curve: List[int],
    safety_floor: Tuple[int, ...],
) -> List[int]:
    """Build a 6-point hardware curve giving fine-grained target speed with fail-safe high-temp floor."""
    target = interpolate_speed(effective_temp, temps, base_curve)
    active_idx = 0
    for i, t in enumerate(temps):
        if temp >= t:
            active_idx = i

    out = [max(0, min(150, int(x))) for x in base_curve[:6]]
    out[active_idx] = max(out[active_idx], target)
    if active_idx > 0 and (temp - temps[active_idx]) <= 3:
        out[active_idx - 1] = max(out[active_idx - 1], target)
    running = out[active_idx]
    for i in range(active_idx + 1, 6):
        running = max(running, out[i], safety_floor[i])
        out[i] = min(150, running)
    return out


def next_lower_mhz(current: int, user_cap: int, ladder: Tuple[int, ...], steps: int = 1) -> Optional[int]:
    """Return next lower MHz cap along ladder (0 means unlimited)."""
    effective = current if current > 0 else user_cap
    positives = sorted({int(x) for x in ladder if int(x) > 0}, reverse=True)
    if effective > 0:
        candidates = [x for x in positives if x < effective]
    else:
        candidates = positives
    if not candidates:
        return None
    return candidates[min(len(candidates) - 1, max(1, steps) - 1)]


def next_higher_mhz(current: int, user_cap: int, ladder: Tuple[int, ...]) -> Optional[int]:
    """Return next higher MHz cap stepping back up toward user_cap (0 = unlimited)."""
    if current == user_cap:
        return None
    if current <= 0:
        return None
    positives = sorted({int(x) for x in ladder if int(x) > 0})
    if user_cap == 0:
        candidates = [x for x in positives if x > current] + [0]
    else:
        candidates = [x for x in positives if current < x < user_cap] + [user_cap]
    return candidates[0] if candidates else user_cap


class ThermalGuard:
    """Deterministic 4-tier thermal controller with independent CPU & GPU fine stepping."""

    def __init__(self, settings: Optional[GuardSettings] = None) -> None:
        self.settings = settings or GuardSettings()
        self._samples: Deque[Tuple[float, int, int]] = deque(maxlen=12)

        # Scenario / boost / turbo ownership
        self.desired_scenario: Optional[str] = None
        self.downshifted: bool = False
        self.guard_forced_boost: bool = False
        self.turbo_clamped: bool = False
        self.dynamic_curve_active: bool = False
        self._last_written_curves: Optional[Tuple[List[int], List[int]]] = None
        self._last_curve_write_ts: float = 0.0

        # Independent CPU / GPU MHz stepping state
        self.user_cpu_freq_mhz: int = 0
        self.user_gpu_clock_mhz: int = 0
        self.active_cpu_freq_mhz: int = 0
        self.active_gpu_clock_mhz: int = 0
        self._cpu_steps_taken: int = 0
        self._gpu_steps_taken: int = 0

        # Timers
        self._cpu_hot_since: Optional[float] = None
        self._cpu_emerg_since: Optional[float] = None
        self._cpu_last_step_ts: float = 0.0
        self._cpu_cool_since: Optional[float] = None

        self._gpu_hot_since: Optional[float] = None
        self._gpu_emerg_since: Optional[float] = None
        self._gpu_last_step_ts: float = 0.0
        self._gpu_cool_since: Optional[float] = None

        self._overheat_since: Optional[float] = None
        self._emergency_since: Optional[float] = None
        self._last_stepdown_ts: float = 0.0
        self._boost_cool_since: Optional[float] = None
        self._recover_cool_since: Optional[float] = None

    @property
    def cpu_freq_stepped(self) -> bool:
        return self.active_cpu_freq_mhz != self.user_cpu_freq_mhz

    @property
    def gpu_clock_stepped(self) -> bool:
        return self.active_gpu_clock_mhz != self.user_gpu_clock_mhz

    def update_settings(self, settings: GuardSettings) -> None:
        self.settings = settings

    def notify_user_scenario(self, scenario: str) -> None:
        if scenario in SCENARIOS:
            self.desired_scenario = scenario
            self.downshifted = False
            self._overheat_since = None
            self._emergency_since = None
            self._recover_cool_since = None

    def notify_user_boost(self, enabled: bool) -> None:
        self.guard_forced_boost = False
        self._boost_cool_since = None

    def notify_user_cpu_freq(self, mhz: int) -> None:
        val = max(0, int(mhz))
        self.user_cpu_freq_mhz = val
        self.active_cpu_freq_mhz = val
        self._cpu_steps_taken = 0
        self._cpu_hot_since = None
        self._cpu_cool_since = None

    def notify_user_gpu_clock(self, mhz: int) -> None:
        val = max(0, int(mhz))
        self.user_gpu_clock_mhz = val
        self.active_gpu_clock_mhz = val
        self._gpu_steps_taken = 0
        self._gpu_hot_since = None
        self._gpu_cool_since = None

    def reset_for_disable(self) -> ThermalDecision:
        """Produce clean restore actions when Thermal Guard is turned off."""
        dec = ThermalDecision(state="off", summary="护盾已关闭")
        if self.turbo_clamped:
            dec.set_turbo_clamp = False
            self.turbo_clamped = False
            dec.logs.append("温控护盾关闭：已恢复 Windows 处理器最大性能状态。")
        if self.cpu_freq_stepped:
            dec.set_cpu_freq_mhz = self.user_cpu_freq_mhz
            self.active_cpu_freq_mhz = self.user_cpu_freq_mhz
            self._cpu_steps_taken = 0
            dec.logs.append(
                "温控护盾关闭：恢复 CPU 频率上限"
                + (f" ({self.user_cpu_freq_mhz} MHz)。" if self.user_cpu_freq_mhz else "（无限制）。")
            )
        if self.gpu_clock_stepped:
            dec.set_gpu_clock_mhz = self.user_gpu_clock_mhz
            self.active_gpu_clock_mhz = self.user_gpu_clock_mhz
            self._gpu_steps_taken = 0
            dec.logs.append(
                "温控护盾关闭：恢复 GPU 核心频率上限"
                + (f" ({self.user_gpu_clock_mhz} MHz)。" if self.user_gpu_clock_mhz else "（无限制）。")
            )
        if self.guard_forced_boost:
            dec.set_cooler_boost = False
            self.guard_forced_boost = False
            dec.logs.append("温控护盾关闭：已释放自动开启的 Cooler Boost。")
        if self.downshifted and self.desired_scenario:
            dec.set_scenario = self.desired_scenario
            dec.logs.append(f"温控护盾关闭：恢复原运行场景 ({SCENARIOS[self.desired_scenario]['label']})。")
        if self.dynamic_curve_active:
            dec.restore_user_curves = True
            dec.logs.append("温控护盾关闭：恢复用户保存的风扇曲线。")
        self.downshifted = False
        self.dynamic_curve_active = False
        self._last_written_curves = None
        self._cpu_hot_since = None
        self._cpu_emerg_since = None
        self._cpu_cool_since = None
        self._gpu_hot_since = None
        self._gpu_emerg_since = None
        self._gpu_cool_since = None
        self._overheat_since = None
        self._emergency_since = None
        self._boost_cool_since = None
        self._recover_cool_since = None
        return dec

    def _compute_slopes(self, now: float, cpu_temp: int, gpu_temp: int) -> Tuple[float, float]:
        self._samples.append((now, cpu_temp, gpu_temp))
        while len(self._samples) > 2 and (now - self._samples[0][0]) > 4.5:
            self._samples.popleft()
        if len(self._samples) < 2:
            return 0.0, 0.0
        t0, c0, g0 = self._samples[0]
        dt = now - t0
        if dt < 0.7:
            return 0.0, 0.0
        return (cpu_temp - c0) / dt, (gpu_temp - g0) / dt

    @staticmethod
    def _next_lower_scenario(current: str, steps: int = 1) -> Optional[str]:
        if current == "silent":
            idx = SHIFT_LADDER.index("balanced")
        elif current in SHIFT_LADDER:
            idx = SHIFT_LADDER.index(current)
        else:
            idx = SHIFT_LADDER.index("balanced")
        target_idx = min(len(SHIFT_LADDER) - 1, idx + max(1, steps))
        if target_idx == idx:
            return None
        return SHIFT_LADDER[target_idx]

    @staticmethod
    def _next_higher_scenario(current: str, desired: str) -> Optional[str]:
        if current == desired:
            return None
        if desired == "silent":
            if current in ("eco", "low"):
                idx = SHIFT_LADDER.index(current)
                return SHIFT_LADDER[idx - 1]
            return "silent"
        if current not in SHIFT_LADDER or desired not in SHIFT_LADDER:
            return desired
        cur_idx = SHIFT_LADDER.index(current)
        des_idx = SHIFT_LADDER.index(desired)
        if cur_idx <= des_idx:
            return None
        return SHIFT_LADDER[cur_idx - 1]

    def evaluate(
        self,
        st: EcStatus,
        *,
        base_cpu_curve: List[int],
        base_gpu_curve: List[int],
        acpi_temp: Optional[float] = None,
        gpu_control_available: bool = True,
        now: float = 0.0,
    ) -> ThermalDecision:
        s = self.settings
        cpu_slope, gpu_slope = self._compute_slopes(now, st.cpu_temp, st.gpu_temp)

        if not s.enabled:
            return ThermalDecision(state="off", summary="护盾未开启", cpu_slope=cpu_slope, gpu_slope=gpu_slope)

        if self.desired_scenario is None:
            self.desired_scenario = st.scenario

        eff_acpi = acpi_temp if (s.use_acpi_temp and acpi_temp is not None) else None
        dec = ThermalDecision(state="idle", cpu_slope=cpu_slope, gpu_slope=gpu_slope)

        elevated = (
            st.cpu_temp >= (s.boost_cpu_temp - 10)
            or st.gpu_temp >= (s.boost_gpu_temp - 8)
            or (eff_acpi is not None and eff_acpi >= (s.boost_acpi_temp - 10))
            or self.guard_forced_boost
            or self.downshifted
            or self.turbo_clamped
            or self.cpu_freq_stepped
            or self.gpu_clock_stepped
        )
        dec.fast_poll = elevated

        # --- Condition checks (per chip!) ---
        rapid_spike = (
            st.cpu_temp >= (s.boost_cpu_temp - 8) and cpu_slope >= s.slope_trigger_c_per_s
        )
        need_boost = (
            st.cpu_temp >= s.boost_cpu_temp
            or st.gpu_temp >= s.boost_gpu_temp
            or (eff_acpi is not None and eff_acpi >= s.boost_acpi_temp)
            or rapid_spike
        )
        boost_cool = (
            st.cpu_temp <= (s.boost_cpu_temp - 8)
            and st.gpu_temp <= (s.boost_gpu_temp - 8)
            and (eff_acpi is None or eff_acpi <= (s.boost_acpi_temp - 7))
            and cpu_slope < 1.5
        )

        cpu_overheat = (
            st.cpu_temp >= s.stepdown_cpu_temp
            or (eff_acpi is not None and eff_acpi >= s.stepdown_acpi_temp)
        )
        cpu_emergency = (
            st.cpu_temp >= s.emergency_cpu_temp
            or (eff_acpi is not None and eff_acpi >= s.emergency_acpi_temp)
        )
        gpu_overheat = st.gpu_temp >= s.stepdown_gpu_temp
        gpu_emergency = st.gpu_temp >= (s.stepdown_gpu_temp + 4)

        overheat = cpu_overheat or gpu_overheat
        emergency = cpu_emergency or gpu_emergency

        cpu_cool = (
            st.cpu_temp <= (s.stepdown_cpu_temp - 12)
            and (eff_acpi is None or eff_acpi <= (s.stepdown_acpi_temp - 12))
            and cpu_slope < 1.0
        )
        gpu_cool = st.gpu_temp <= (s.stepdown_gpu_temp - 12) and gpu_slope < 1.0
        recover_cool = cpu_cool and gpu_cool

        # --- Tier 2: Auto Cooler Boost ---
        if need_boost:
            self._boost_cool_since = None
            if not st.cooler_boost:
                dec.set_cooler_boost = True
                self.guard_forced_boost = True
                reason = (
                    f"CPU 骤升 +{cpu_slope:.1f}°C/s ({st.cpu_temp}°C)"
                    if rapid_spike and st.cpu_temp < s.boost_cpu_temp
                    else f"CPU {st.cpu_temp}°C / GPU {st.gpu_temp}°C"
                    + (f" / 热区 {eff_acpi:.1f}°C" if eff_acpi is not None else "")
                )
                dec.logs.append(f"温控护盾 [Tier 2]: {reason}，自动开启 Cooler Boost 强冷！")
        elif (
            self.guard_forced_boost
            and boost_cool
            and not self.downshifted
            and not self.turbo_clamped
            and not self.cpu_freq_stepped
            and not self.gpu_clock_stepped
        ):
            if self._boost_cool_since is None:
                self._boost_cool_since = now
            elif (now - self._boost_cool_since) >= 10.0:
                dec.set_cooler_boost = False
                self.guard_forced_boost = False
                self._boost_cool_since = None
                dec.logs.append(
                    f"温控护盾: 温度已回落稳定 (CPU {st.cpu_temp}°C / GPU {st.gpu_temp}°C)，自动关闭强冷。"
                )
        else:
            self._boost_cool_since = None

        boost_active = st.cooler_boost or (dec.set_cooler_boost is True)
        step_cooldown = max(5.0, float(s.stepdown_hold_sec))

        # --- Tier 3A: Independent Per-Chip Fine-Grained Frequency Stepping ("谁热降谁") ---
        cpu_fine_handled = False
        gpu_fine_handled = False

        # 3A-1: CPU independent MHz stepping
        if s.independent_cpu_freq and cpu_overheat and boost_active:
            self._cpu_cool_since = None
            if self._cpu_hot_since is None:
                self._cpu_hot_since = now
            if cpu_emergency:
                if self._cpu_emerg_since is None:
                    self._cpu_emerg_since = now
            else:
                self._cpu_emerg_since = None

            next_cpu = next_lower_mhz(
                self.active_cpu_freq_mhz,
                self.user_cpu_freq_mhz,
                s.cpu_freq_ladder,
                steps=2 if cpu_emergency else 1,
            )
            if next_cpu is not None:
                not_cooling = cpu_emergency or (cpu_slope > -1.0)
                since_cpu = now - self._cpu_last_step_ts
                trigger_cpu = (
                    (cpu_emergency and self._cpu_emerg_since is not None and (now - self._cpu_emerg_since) >= 2.0 and since_cpu >= 3.0)
                    or (not_cooling and (now - self._cpu_hot_since) >= s.stepdown_hold_sec and since_cpu >= step_cooldown)
                )
                if trigger_cpu:
                    prev_lbl = f"{self.active_cpu_freq_mhz}MHz" if self.active_cpu_freq_mhz else "不限"
                    self.active_cpu_freq_mhz = next_cpu
                    self._cpu_steps_taken += 1
                    self._cpu_last_step_ts = now
                    self._cpu_hot_since = now
                    dec.set_cpu_freq_mhz = next_cpu
                    dec.logs.append(
                        f"温控护盾 [CPU独立细调]: CPU {st.cpu_temp}°C"
                        + (f" / 热区 {eff_acpi:.1f}°C" if eff_acpi is not None else "")
                        + f"，单降 CPU 频限 {prev_lbl} → {next_cpu} MHz（GPU 保持满血）！"
                    )
                # Under non-emergency single-chip CPU heat, try 2 fine CPU steps before touching global EC Shift
                if not cpu_emergency and not gpu_overheat and self._cpu_steps_taken < 3:
                    cpu_fine_handled = True
        else:
            self._cpu_hot_since = None
            self._cpu_emerg_since = None
            if self.cpu_freq_stepped and cpu_cool and not self.downshifted and not self.turbo_clamped:
                if self._cpu_cool_since is None:
                    self._cpu_cool_since = now
                elif (now - self._cpu_cool_since) >= s.recover_hold_sec:
                    self._cpu_cool_since = now
                    up_cpu = next_higher_mhz(self.active_cpu_freq_mhz, self.user_cpu_freq_mhz, s.cpu_freq_ladder)
                    if up_cpu is not None:
                        self.active_cpu_freq_mhz = up_cpu
                        dec.set_cpu_freq_mhz = up_cpu
                        if up_cpu == self.user_cpu_freq_mhz:
                            self._cpu_steps_taken = 0
                            dec.logs.append(
                                f"温控护盾 [CPU独立恢复]: CPU 持续低温 ({st.cpu_temp}°C)，已恢复 CPU 频率上限"
                                + (f" ({up_cpu} MHz)。" if up_cpu else "（无限制）。")
                            )
                        else:
                            dec.logs.append(
                                f"温控护盾 [CPU独立恢复]: CPU 降温稳定，逐级放宽 CPU 频限至 {up_cpu} MHz。"
                            )
            else:
                self._cpu_cool_since = None

        # 3A-2: GPU independent MHz stepping
        if s.independent_gpu_clock and gpu_control_available and gpu_overheat and boost_active:
            self._gpu_cool_since = None
            if self._gpu_hot_since is None:
                self._gpu_hot_since = now
            if gpu_emergency:
                if self._gpu_emerg_since is None:
                    self._gpu_emerg_since = now
            else:
                self._gpu_emerg_since = None

            next_gpu = next_lower_mhz(
                self.active_gpu_clock_mhz,
                self.user_gpu_clock_mhz,
                s.gpu_clock_ladder,
                steps=2 if gpu_emergency else 1,
            )
            if next_gpu is not None:
                not_cooling = gpu_emergency or (gpu_slope > -1.0)
                since_gpu = now - self._gpu_last_step_ts
                trigger_gpu = (
                    (gpu_emergency and self._gpu_emerg_since is not None and (now - self._gpu_emerg_since) >= 2.0 and since_gpu >= 3.0)
                    or (not_cooling and (now - self._gpu_hot_since) >= s.stepdown_hold_sec and since_gpu >= step_cooldown)
                )
                if trigger_gpu:
                    prev_lbl = f"{self.active_gpu_clock_mhz}MHz" if self.active_gpu_clock_mhz else "不限"
                    self.active_gpu_clock_mhz = next_gpu
                    self._gpu_steps_taken += 1
                    self._gpu_last_step_ts = now
                    self._gpu_hot_since = now
                    dec.set_gpu_clock_mhz = next_gpu
                    dec.logs.append(
                        f"温控护盾 [GPU独立细调]: GPU {st.gpu_temp}°C，"
                        f"单降 GPU 核心频限 {prev_lbl} → {next_gpu} MHz（CPU 保持满血）！"
                    )
                if not gpu_emergency and not cpu_overheat and self._gpu_steps_taken < 3:
                    gpu_fine_handled = True
        else:
            self._gpu_hot_since = None
            self._gpu_emerg_since = None
            if self.gpu_clock_stepped and gpu_cool and not self.downshifted:
                if self._gpu_cool_since is None:
                    self._gpu_cool_since = now
                elif (now - self._gpu_cool_since) >= s.recover_hold_sec:
                    self._gpu_cool_since = now
                    up_gpu = next_higher_mhz(self.active_gpu_clock_mhz, self.user_gpu_clock_mhz, s.gpu_clock_ladder)
                    if up_gpu is not None:
                        self.active_gpu_clock_mhz = up_gpu
                        dec.set_gpu_clock_mhz = up_gpu
                        if up_gpu == self.user_gpu_clock_mhz:
                            self._gpu_steps_taken = 0
                            dec.logs.append(
                                f"温控护盾 [GPU独立恢复]: GPU 持续低温 ({st.gpu_temp}°C)，已恢复 GPU 核心频限"
                                + (f" ({up_gpu} MHz)。" if up_gpu else "（无限制）。")
                            )
                        else:
                            dec.logs.append(
                                f"温控护盾 [GPU独立恢复]: GPU 降温稳定，逐级放宽 GPU 核心频限至 {up_gpu} MHz。"
                            )
            else:
                self._gpu_cool_since = None

        # --- Tier 3B: Progressive EC Shift Downshift (Global / Emergency / Escalation) ---
        handled_independently = (
            (cpu_overheat and not gpu_overheat and cpu_fine_handled)
            or (gpu_overheat and not cpu_overheat and gpu_fine_handled)
        )

        if overheat and boost_active and not handled_independently:
            self._recover_cool_since = None
            if self._overheat_since is None:
                self._overheat_since = now
            if emergency:
                if self._emergency_since is None:
                    self._emergency_since = now
            else:
                self._emergency_since = None

            not_cooling = emergency or (cpu_slope > -1.0)
            since_last = now - self._last_stepdown_ts
            should_step = False
            step_size = 1

            if emergency and self._emergency_since is not None:
                if (now - self._emergency_since) >= 2.0 and since_last >= 3.0:
                    should_step = True
                    step_size = 2 if st.scenario == "extreme" else 1
            elif not_cooling and (now - self._overheat_since) >= s.stepdown_hold_sec and since_last >= max(6.0, float(s.stepdown_hold_sec)):
                should_step = True

            if should_step:
                next_scen = self._next_lower_scenario(st.scenario, steps=step_size)
                if next_scen is not None:
                    if not self.downshifted:
                        self.desired_scenario = st.scenario
                        self.downshifted = True
                    dec.set_scenario = next_scen
                    self._last_stepdown_ts = now
                    self._overheat_since = now
                    tag = "紧急" if emergency else "持续高温"
                    acpi_s = f" / 热区 {eff_acpi:.1f}°C" if eff_acpi is not None else ""
                    dec.logs.append(
                        f"温控护盾 [Tier 3B · {tag}]: 风扇全开仍达 CPU {st.cpu_temp}°C / GPU {st.gpu_temp}°C{acpi_s}，"
                        f"自动降档 {SCENARIOS[st.scenario]['label']} → {SCENARIOS[next_scen]['label']}！"
                    )
                elif cpu_emergency and s.emergency_turbo_clamp and not self.turbo_clamped:
                    self.turbo_clamped = True
                    dec.set_turbo_clamp = True
                    self._last_stepdown_ts = now
                    acpi_s = f" / 热区 {eff_acpi:.1f}°C" if eff_acpi is not None else ""
                    dec.logs.append(
                        f"温控护盾 [极限防死锁]: 已降至节能档仍达 CPU {st.cpu_temp}°C{acpi_s}，"
                        "临时限制处理器最大状态为 99%（暂停睿频冲顶），降温后自动恢复！"
                    )
        else:
            if not overheat:
                self._overheat_since = None
                self._emergency_since = None

            if (self.turbo_clamped or self.downshifted) and recover_cool:
                if self._recover_cool_since is None:
                    self._recover_cool_since = now
                elif (now - self._recover_cool_since) >= s.recover_hold_sec:
                    self._recover_cool_since = now
                    if self.turbo_clamped:
                        self.turbo_clamped = False
                        dec.set_turbo_clamp = False
                        dec.logs.append(
                            f"温控护盾: 温度已安全回落 (CPU {st.cpu_temp}°C)，恢复 Windows 处理器睿频状态。"
                        )
                    elif self.downshifted and self.desired_scenario:
                        up_scen = self._next_higher_scenario(st.scenario, self.desired_scenario)
                        if up_scen is not None:
                            dec.set_scenario = up_scen
                            if up_scen == self.desired_scenario:
                                self.downshifted = False
                                dec.logs.append(
                                    f"温控护盾: 持续低温稳定，已完全恢复原场景「{SCENARIOS[up_scen]['label']}」。"
                                )
                            else:
                                dec.logs.append(
                                    f"温控护盾: 降温稳定，逐级回升场景 {SCENARIOS[st.scenario]['label']} → {SCENARIOS[up_scen]['label']}。"
                                )
                        else:
                            self.downshifted = False
            else:
                self._recover_cool_since = None

        # --- Tier 1: Fine-Grained Independent Dynamic Fan Modulation ---
        active_scenario = dec.set_scenario or st.scenario
        if s.dynamic_fan and not boost_active and active_scenario != "silent":
            lead_cpu = st.cpu_temp + min(12.0, max(0.0, cpu_slope) * s.lookahead_sec)
            lead_gpu = st.gpu_temp + min(10.0, max(0.0, gpu_slope) * s.lookahead_sec)
            if lead_cpu >= 55.0 or lead_gpu >= 55.0 or self.dynamic_curve_active:
                cpu_temps = st.cpu_temps if len(st.cpu_temps) == 6 else list(DEFAULT_CPU_TEMPS)
                gpu_temps = st.gpu_temps if len(st.gpu_temps) == 6 else list(DEFAULT_GPU_TEMPS)
                new_cpu = build_safe_floor_curve(st.cpu_temp, lead_cpu, cpu_temps, base_cpu_curve, CPU_SAFETY_FLOOR)
                new_gpu = build_safe_floor_curve(st.gpu_temp, lead_gpu, gpu_temps, base_gpu_curve, GPU_SAFETY_FLOOR)
                need_write = False
                if self._last_written_curves is None or not st.advanced_fan:
                    need_write = True
                elif (now - self._last_curve_write_ts) >= 2.0:
                    prev_cpu, prev_gpu = self._last_written_curves
                    max_diff = max(
                        max(abs(a - b) for a, b in zip(new_cpu, prev_cpu)),
                        max(abs(a - b) for a, b in zip(new_gpu, prev_gpu)),
                    )
                    if max_diff >= 3:
                        need_write = True
                if need_write:
                    dec.set_curves = (new_cpu, new_gpu)
                    dec.enable_advanced_fan = not st.advanced_fan
                    self._last_written_curves = (list(new_cpu), list(new_gpu))
                    self._last_curve_write_ts = now
                    self.dynamic_curve_active = True

        # --- State & concise human summary ---
        acpi_part = f" · 热区 {eff_acpi:.0f}°C" if eff_acpi is not None else ""
        slope_part = f" (+{cpu_slope:.1f}°C/s)" if cpu_slope >= 1.5 else ""
        step_tags: List[str] = []
        if self.cpu_freq_stepped and self.active_cpu_freq_mhz > 0:
            step_tags.append(f"CPU≤{self.active_cpu_freq_mhz}MHz")
        if self.gpu_clock_stepped and self.active_gpu_clock_mhz > 0:
            step_tags.append(f"GPU≤{self.active_gpu_clock_mhz}MHz")
        step_str = (" · " + " ".join(step_tags)) if step_tags else ""

        if self.turbo_clamped:
            dec.state = "emergency"
            dec.summary = f"极限保护: 已降档并暂停睿频{step_str}{acpi_part}"
        elif self.downshifted and self.desired_scenario:
            dec.state = "downshifted"
            cur_s = dec.set_scenario or st.scenario
            dec.summary = (
                f"已降档 {SCENARIOS[self.desired_scenario]['label']}→{SCENARIOS[cur_s]['label']}{step_str}{acpi_part}"
            )
        elif step_tags:
            dec.state = "stepping"
            dec.summary = f"独立细步限频: {' '.join(step_tags)}{acpi_part}"
        elif boost_active:
            dec.state = "boost"
            dec.summary = f"强冷介入中{slope_part}{acpi_part}"
        elif self.dynamic_curve_active:
            dec.state = "dynamic"
            dec.summary = f"动态细腻调速中{slope_part}{acpi_part}"
        else:
            dec.state = "idle"
            dec.summary = f"护盾守护中 (正常{acpi_part})"

        return dec


class WindowsCpuBoostLimiter:
    """Backwards-compatible wrapper over CpuPowerController.set_throttle_clamp."""

    def __init__(self, demo: bool = False) -> None:
        self._ctrl = CpuPowerController(demo=demo)

    @property
    def is_clamped(self) -> bool:
        return self._ctrl.is_throttle_clamped

    def set_clamped(self, clamped: bool, cap_percent: int = 99) -> bool:
        return self._ctrl.set_throttle_clamp(clamped, cap_percent=cap_percent)

    def restore_if_needed(self) -> None:
        self._ctrl.restore_guard_overrides()

"""Persistent atomic JSON config and fan curve presets for Alpha17Controller."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional

from msi_ec import DEFAULT_CPU_CURVE, DEFAULT_GPU_CURVE, SCENARIOS, EcStatus

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
_SAVE_LOCK = threading.Lock()

FAN_CURVE_PRESETS: Dict[str, Dict[str, Any]] = {
    "default": {
        "label": "出厂默认",
        "cpu": list(DEFAULT_CPU_CURVE),
        "gpu": list(DEFAULT_GPU_CURVE),
    },
    "quiet": {
        "label": "安静办公",
        "cpu": [0, 0, 32, 42, 55, 72],
        "gpu": [0, 0, 35, 48, 62, 78],
    },
    "gaming": {
        "label": "均衡游戏",
        "cpu": [0, 42, 55, 70, 88, 105],
        "gpu": [0, 48, 60, 75, 92, 110],
    },
    "cooling": {
        "label": "激进散热",
        "cpu": [30, 55, 75, 95, 115, 135],
        "gpu": [35, 60, 80, 100, 120, 140],
    },
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "scenario": "balanced",
    "advanced_fan": False,
    "cooler_boost": False,
    "battery_limit": 60,
    "cpu_curve": list(DEFAULT_CPU_CURVE),
    "gpu_curve": list(DEFAULT_GPU_CURVE),
    "auto_reapply_on_wake": True,
    "wake_delay_sec": 3,
    "apply_on_start": False,
    "minimize_to_tray": True,
    "monotonic_curve": True,
    "auto_switch_power": False,
    "ac_scenario": "balanced",
    "battery_scenario": "silent",
    "poll_interval_ms": 1500,
    "thermal_guard_enabled": False,
    "guard_dynamic_fan": True,
    "guard_use_acpi_temp": True,
    "guard_independent_cpu_freq": True,
    "guard_independent_gpu_clock": True,
    "guard_boost_cpu_temp": 88,
    "guard_boost_gpu_temp": 82,
    "guard_boost_acpi_temp": 95,
    "guard_stepdown_cpu_temp": 91,
    "guard_stepdown_gpu_temp": 85,
    "guard_stepdown_acpi_temp": 97,
    "guard_emergency_cpu_temp": 94,
    "guard_emergency_acpi_temp": 99,
    "guard_stepdown_hold_sec": 6,
    "guard_recover_hold_sec": 20,
    "guard_emergency_turbo_clamp": True,
    "cpu_freq_cap_mhz": 0,
    "cpu_boost_mode": 2,
    "gpu_clock_cap_mhz": 0,
}


def _clamp_int(value: Any, lo: int, hi: int, fallback: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except Exception:
        return fallback


def _normalize_curve(raw: Any, default: List[int]) -> List[int]:
    if not isinstance(raw, list) or len(raw) != 6:
        return list(default)
    result: List[int] = []
    for i, item in enumerate(raw):
        result.append(_clamp_int(item, 0, 150, default[i]))
    return result


def normalize_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        cfg.update(raw)

    if cfg.get("scenario") not in SCENARIOS:
        cfg["scenario"] = DEFAULT_CONFIG["scenario"]
    if cfg.get("ac_scenario") not in SCENARIOS:
        cfg["ac_scenario"] = DEFAULT_CONFIG["ac_scenario"]
    if cfg.get("battery_scenario") not in SCENARIOS:
        cfg["battery_scenario"] = DEFAULT_CONFIG["battery_scenario"]

    cfg["advanced_fan"] = bool(cfg.get("advanced_fan", False))
    cfg["cooler_boost"] = bool(cfg.get("cooler_boost", False))
    cfg["battery_limit"] = _clamp_int(cfg.get("battery_limit"), 60, 100, 60)
    cfg["cpu_curve"] = _normalize_curve(cfg.get("cpu_curve"), DEFAULT_CPU_CURVE)
    cfg["gpu_curve"] = _normalize_curve(cfg.get("gpu_curve"), DEFAULT_GPU_CURVE)
    cfg["auto_reapply_on_wake"] = bool(cfg.get("auto_reapply_on_wake", True))
    cfg["wake_delay_sec"] = _clamp_int(cfg.get("wake_delay_sec"), 1, 15, 3)
    cfg["apply_on_start"] = bool(cfg.get("apply_on_start", False))
    cfg["minimize_to_tray"] = bool(cfg.get("minimize_to_tray", True))
    cfg["monotonic_curve"] = bool(cfg.get("monotonic_curve", True))
    cfg["auto_switch_power"] = bool(cfg.get("auto_switch_power", False))
    cfg["poll_interval_ms"] = _clamp_int(cfg.get("poll_interval_ms"), 1000, 10000, 1500)
    cfg["thermal_guard_enabled"] = bool(cfg.get("thermal_guard_enabled", False))
    cfg["guard_dynamic_fan"] = bool(cfg.get("guard_dynamic_fan", True))
    cfg["guard_use_acpi_temp"] = bool(cfg.get("guard_use_acpi_temp", True))
    cfg["guard_independent_cpu_freq"] = bool(cfg.get("guard_independent_cpu_freq", True))
    cfg["guard_independent_gpu_clock"] = bool(cfg.get("guard_independent_gpu_clock", True))
    cfg["guard_boost_cpu_temp"] = _clamp_int(cfg.get("guard_boost_cpu_temp"), 70, 96, 88)
    cfg["guard_boost_gpu_temp"] = _clamp_int(cfg.get("guard_boost_gpu_temp"), 65, 90, 82)
    cfg["guard_boost_acpi_temp"] = _clamp_int(cfg.get("guard_boost_acpi_temp"), 80, 102, 95)
    cfg["guard_stepdown_cpu_temp"] = max(
        cfg["guard_boost_cpu_temp"] + 1, _clamp_int(cfg.get("guard_stepdown_cpu_temp"), 75, 98, 91)
    )
    cfg["guard_stepdown_gpu_temp"] = max(
        cfg["guard_boost_gpu_temp"] + 1, _clamp_int(cfg.get("guard_stepdown_gpu_temp"), 70, 93, 85)
    )
    cfg["guard_stepdown_acpi_temp"] = max(
        cfg["guard_boost_acpi_temp"] + 1, _clamp_int(cfg.get("guard_stepdown_acpi_temp"), 84, 104, 97)
    )
    cfg["guard_emergency_cpu_temp"] = max(
        cfg["guard_stepdown_cpu_temp"] + 1, _clamp_int(cfg.get("guard_emergency_cpu_temp"), 80, 100, 94)
    )
    cfg["guard_emergency_acpi_temp"] = max(
        cfg["guard_stepdown_acpi_temp"] + 1, _clamp_int(cfg.get("guard_emergency_acpi_temp"), 86, 106, 99)
    )
    cfg["guard_stepdown_hold_sec"] = _clamp_int(cfg.get("guard_stepdown_hold_sec"), 2, 30, 6)
    cfg["guard_recover_hold_sec"] = _clamp_int(cfg.get("guard_recover_hold_sec"), 8, 120, 20)
    cfg["guard_emergency_turbo_clamp"] = bool(cfg.get("guard_emergency_turbo_clamp", True))
    raw_cpu_mhz = _clamp_int(cfg.get("cpu_freq_cap_mhz"), 0, 6000, 0)
    cfg["cpu_freq_cap_mhz"] = 0 if raw_cpu_mhz == 0 else max(1500, raw_cpu_mhz)
    cfg["cpu_boost_mode"] = _clamp_int(cfg.get("cpu_boost_mode"), 0, 5, 2)
    raw_gpu_mhz = _clamp_int(cfg.get("gpu_clock_cap_mhz"), 0, 3200, 0)
    cfg["gpu_clock_cap_mhz"] = 0 if raw_gpu_mhz == 0 else max(900, raw_gpu_mhz)
    return cfg


def config_exists(path: Optional[Path] = None) -> bool:
    target = CONFIG_PATH if path is None else path
    return target.exists()


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    target = CONFIG_PATH if path is None else path
    loaded: Dict[str, Any] = {}
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                loaded = data
        except Exception:
            # Backup corrupted config instead of crashing
            try:
                backup = target.with_suffix(".json.bak")
                if not backup.exists():
                    target.replace(backup)
            except Exception:
                pass
    return normalize_config(loaded)


def save_config(cfg: Dict[str, Any], path: Optional[Path] = None) -> None:
    target = CONFIG_PATH if path is None else path
    normalized = normalize_config(cfg)
    payload = json.dumps(normalized, indent=2, ensure_ascii=False)
    tmp_path = target.with_suffix(f".json.tmp.{os.getpid()}")
    with _SAVE_LOCK:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, target)


def sync_config_from_status(cfg: Dict[str, Any], st: EcStatus) -> Dict[str, Any]:
    """Update profile fields in cfg from live hardware status (used on first launch)."""
    if st.scenario in SCENARIOS:
        cfg["scenario"] = st.scenario
    cfg["advanced_fan"] = bool(st.advanced_fan)
    cfg["cooler_boost"] = bool(st.cooler_boost)
    cfg["battery_limit"] = _clamp_int(st.battery_limit, 60, 100, 60)
    if len(st.cpu_curve) == 6:
        cfg["cpu_curve"] = _normalize_curve(st.cpu_curve, DEFAULT_CPU_CURVE)
    if len(st.gpu_curve) == 6:
        cfg["gpu_curve"] = _normalize_curve(st.gpu_curve, DEFAULT_GPU_CURVE)
    return cfg

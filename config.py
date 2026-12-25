"""Persistent JSON config for Alpha17Controller."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from msi_ec import DEFAULT_CPU_CURVE, DEFAULT_GPU_CURVE

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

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
}


def load_config() -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    # Normalize curves
    if not isinstance(cfg.get("cpu_curve"), list) or len(cfg["cpu_curve"]) != 6:
        cfg["cpu_curve"] = list(DEFAULT_CPU_CURVE)
    if not isinstance(cfg.get("gpu_curve"), list) or len(cfg["gpu_curve"]) != 6:
        cfg["gpu_curve"] = list(DEFAULT_GPU_CURVE)
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")

"""Unit and integration tests for MSI Alpha 17 C7VF Native WMI Controller."""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import hw_tuning
import msi_ec
import power_watch
import thermal_guard
import win_utils


class TestMsiEcLogic(unittest.TestCase):
    def test_raw_to_rpm_and_signed_ma(self) -> None:
        self.assertEqual(msi_ec.raw_to_rpm(0, 0), 0)
        self.assertEqual(msi_ec.raw_to_rpm(0x00, 0xA0), round(478000.0 / 0xA0))
        self.assertEqual(msi_ec.decode_signed_ma(0xE8, 0x03), 1000)
        self.assertEqual(msi_ec.decode_signed_ma(0x00, 0x00), 0)
        # Signed negative current (e.g. -1536 mA = 0xFA00 little endian -> lo=0x00, hi=0xFA)
        self.assertEqual(msi_ec.decode_signed_ma(0x00, 0xFA), -1536)

    def test_write_allowlist_blocks_readonly_and_unknown_regs(self) -> None:
        valid = msi_ec.validate_write_pairs([(msi_ec.REG_BATTERY_LIMIT, 0xD0), (msi_ec.REG_SHIFT_MODE, 0xC1)])
        self.assertEqual(valid, [(0xD7, 0xD0), (0xD2, 0xC1)])

        for forbidden in (msi_ec.REG_FAN_STEP, msi_ec.REG_CPU_TEMP, 0xF4, 0x00, 0xFF):
            with self.assertRaises(ValueError):
                msi_ec.validate_write_pairs([(forbidden, 0x01)])

        with self.assertRaises(ValueError):
            msi_ec.validate_write_pairs([(msi_ec.REG_SHIFT_MODE, 256)])

    def test_unverified_ec_blocks_writes_until_unlocked(self) -> None:
        client = msi_ec.MsiEcClient()
        client.ec_version = "16Q4EMS1.102"  # Different MSI laptop EC
        self.assertFalse(client.is_ec_verified)
        with self.assertRaises(PermissionError):
            client.write_many([(msi_ec.REG_BATTERY_LIMIT, 0xD0)])

        self.assertTrue(msi_ec.is_verified_ec("17KKIMS1.114"))

    def test_decode_status_scenarios_and_fan_mismatch(self) -> None:
        base = {
            msi_ec.REG_SHIFT_MODE: 0xC1,
            msi_ec.REG_ECO_FLAG: 0x03,
            msi_ec.REG_FAN_MODE: 0x0D,
            msi_ec.REG_HIGH_POWER: 0x05,
            msi_ec.REG_ADV_FAN_FLAG: 0x01,
            msi_ec.REG_COOLER_BOOST: 0x06,
            msi_ec.REG_BATTERY_LIMIT: 0x80 + 80,
            msi_ec.REG_CPU_TEMP: 65,
            msi_ec.REG_GPU_TEMP: 55,
        }
        st = msi_ec.decode_status_from_regs(base)
        self.assertEqual(st.scenario, "balanced")
        self.assertFalse(st.advanced_fan)
        self.assertFalse(st.fan_mode_mismatch)
        self.assertEqual(st.battery_limit, 80)

        # D4 bit6 (0x40) is authoritative for advanced_fan even if EC updates 0x34 independently
        d4_only_regs = {**base, msi_ec.REG_FAN_MODE: 0x4D, msi_ec.REG_ADV_FAN_FLAG: 0x01}
        st_m = msi_ec.decode_status_from_regs(d4_only_regs)
        self.assertTrue(st_m.advanced_fan)
        self.assertFalse(st_m.fan_mode_mismatch)

        # Proper advanced fan: D4 bit6 set AND 0x34 == 0x00
        adv_regs = {**base, msi_ec.REG_FAN_MODE: 0x4D, msi_ec.REG_ADV_FAN_FLAG: 0x00}
        st_a = msi_ec.decode_status_from_regs(adv_regs)
        self.assertTrue(st_a.advanced_fan)
        self.assertFalse(st_a.fan_mode_mismatch)

        # Silent mode
        silent_regs = {**base, msi_ec.REG_FAN_MODE: 0x1D}
        self.assertEqual(msi_ec.decode_status_from_regs(silent_regs).scenario, "silent")

        # Eco vs low
        eco_regs = {**base, msi_ec.REG_SHIFT_MODE: 0xC2, msi_ec.REG_ECO_FLAG: 0x00}
        self.assertEqual(msi_ec.decode_status_from_regs(eco_regs).scenario, "eco")
        low_regs = {**base, msi_ec.REG_SHIFT_MODE: 0xC2, msi_ec.REG_ECO_FLAG: 0x03}
        self.assertEqual(msi_ec.decode_status_from_regs(low_regs).scenario, "low")

    def test_mock_ec_profile_apply_and_verify(self) -> None:
        mock = msi_ec.MockEcClient()
        self.assertIn("17KKIMS", mock.connect())
        target = {
            "scenario": "extreme",
            "advanced_fan": True,
            "cooler_boost": True,
            "battery_limit": 85,
            "cpu_curve": [10, 45, 60, 80, 100, 120],
            "gpu_curve": [15, 50, 65, 85, 105, 125],
        }
        st = mock.apply_profile(target)
        self.assertEqual(msi_ec.verify_profile(st, target), [])
        self.assertEqual(st.scenario, "extreme")
        self.assertTrue(st.advanced_fan)
        self.assertTrue(st.cooler_boost)
        self.assertEqual(st.battery_limit, 85)
        self.assertEqual(st.cpu_curve, target["cpu_curve"])
        self.assertEqual(st.gpu_curve, target["gpu_curve"])

        # Fast poll without curves preserves values
        fast_st = mock.get_status(include_curves=False)
        self.assertEqual(fast_st.cpu_curve, target["cpu_curve"])

    def test_cli_demo_json(self) -> None:
        res = subprocess.run(
            [sys.executable, str(ROOT / "msi_ec.py"), "--demo", "--json", "battery", "75"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["battery_limit"], 75)
        self.assertIn("17KKIMS", data["ec_version"])


class TestMsiEcWorkerIpc(unittest.TestCase):
    """Test MsiEcClient IPC resilience: UTF-8 errors, stray stdout lines, and I/O timeout recovery."""

    def _spawn_fake_worker(self, script: str, timeout: float = 1.0) -> msi_ec.MsiEcClient:
        client = msi_ec.MsiEcClient(io_timeout=timeout)
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out_q: queue.Queue = queue.Queue()

        def r_out() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                out_q.put(line)
            out_q.put(None)

        threading.Thread(target=r_out, daemon=True).start()
        client._proc = proc
        client._stdout_q = out_q
        return client

    def test_stray_stdout_and_utf8_chinese_error(self) -> None:
        script = r"""
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "ping":
        print("WARNING: stray PowerShell noise")
        print("@@MSI_EC_JSON@@" + json.dumps({"ok": True, "ec": "17KKIMS1.114", "wmi": "2.8"}))
    else:
        print("@@MSI_EC_JSON@@" + json.dumps({"ok": False, "error": "拒绝访问：需要管理员权限"}, ensure_ascii=False))
"""
        client = self._spawn_fake_worker(script, timeout=2.0)
        try:
            ver = client.connect()
            self.assertEqual(ver, "17KKIMS1.114")
            self.assertEqual(client.wmi_version, "2.8")
            with self.assertRaises(RuntimeError) as ctx:
                client.read_many([0x68])
            self.assertIn("拒绝访问", str(ctx.exception))
        finally:
            client.close()

    def test_hung_worker_triggers_timeout_and_kills_proc(self) -> None:
        script = "import time, sys\nsys.stdin.readline()\ntime.sleep(30)\n"
        client = self._spawn_fake_worker(script, timeout=0.4)
        try:
            with self.assertRaises(TimeoutError):
                client.read_many([0x68])
            self.assertIsNone(client._proc)
        finally:
            client.close()


class TestConfigPersistence(unittest.TestCase):
    def test_atomic_save_load_and_corruption_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            self.assertFalse(config.config_exists(path))
            cfg = config.load_config(path)
            cfg["scenario"] = "extreme"
            cfg["battery_limit"] = 999  # should clamp to 100
            cfg["wake_delay_sec"] = -5  # should clamp to 1
            cfg["cpu_curve"] = [-10, 50, 60, 70, 80, 200]
            config.save_config(cfg, path)
            self.assertTrue(config.config_exists(path))

            reloaded = config.load_config(path)
            self.assertEqual(reloaded["scenario"], "extreme")
            self.assertEqual(reloaded["battery_limit"], 100)
            self.assertEqual(reloaded["wake_delay_sec"], 1)
            self.assertEqual(reloaded["cpu_curve"], [0, 50, 60, 70, 80, 150])

            # Corrupt JSON recovers cleanly and writes .bak
            path.write_text("{broken json!!!", encoding="utf-8")
            recovered = config.load_config(path)
            self.assertEqual(recovered["scenario"], "balanced")
            self.assertTrue(path.with_suffix(".json.bak").exists())

    def test_sync_config_from_status(self) -> None:
        cfg = config.normalize_config({})
        st = msi_ec.EcStatus(
            scenario="high",
            advanced_fan=True,
            cooler_boost=True,
            battery_limit=80,
            cpu_curve=[10, 30, 50, 70, 90, 110],
            gpu_curve=[20, 40, 60, 80, 100, 120],
        )
        config.sync_config_from_status(cfg, st)
        self.assertEqual(cfg["scenario"], "high")
        self.assertTrue(cfg["advanced_fan"])
        self.assertTrue(cfg["cooler_boost"])
        self.assertEqual(cfg["battery_limit"], 80)
        self.assertEqual(cfg["cpu_curve"], [10, 30, 50, 70, 90, 110])


class TestWin32PowerAndTray(unittest.TestCase):
    def test_power_watcher_resume_debounce_64bit_safe(self) -> None:
        events = []
        ev_flag = threading.Event()

        def on_resume(wp: int) -> None:
            events.append(wp)
            ev_flag.set()

        watcher = power_watch.PowerResumeWatcher(on_resume, debounce_sec=2.0)
        watcher.start()
        try:
            self.assertIsNotNone(watcher.hwnd)
            # Simulate PBT_APMRESUMEAUTOMATIC + PBT_APMRESUMESUSPEND arriving together
            power_watch._USER32.PostMessageW(
                watcher.hwnd, power_watch.WM_POWERBROADCAST, power_watch.PBT_APMRESUMEAUTOMATIC, 0
            )
            power_watch._USER32.PostMessageW(
                watcher.hwnd, power_watch.WM_POWERBROADCAST, power_watch.PBT_APMRESUMESUSPEND, 0
            )
            self.assertTrue(ev_flag.wait(timeout=2.0))
            time.sleep(0.15)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0], power_watch.PBT_APMRESUMEAUTOMATIC)
        finally:
            watcher.stop()
        self.assertIsNone(watcher.hwnd)

    def test_tray_icon_ipc_show_and_single_instance(self) -> None:
        shown = threading.Event()
        cls_name = f"Alpha17TestTray_{int(time.time() * 1000)}"
        tray = win_utils.SystemTrayIcon(
            on_show=shown.set,
            on_exit=lambda: None,
            on_scenario=lambda _s: None,
            on_toggle_boost=lambda: None,
            on_toggle_adv_fan=lambda: None,
            on_battery_limit=lambda _p: None,
            on_reapply=lambda: None,
            window_class=cls_name,
        )
        tray.start()
        try:
            self.assertIsNotNone(tray._hwnd)
            self.assertTrue(tray._added)
            self.assertTrue(win_utils.notify_existing_instance(cls_name))
            self.assertTrue(shown.wait(timeout=2.0))
        finally:
            tray.stop()

        mutex_name = f"Local\\Alpha17TestMutex_{int(time.time() * 1000)}"
        lock1 = win_utils.SingleInstanceLock(mutex_name)
        lock2 = win_utils.SingleInstanceLock(mutex_name)
        self.assertTrue(lock1.acquire())
        self.assertFalse(lock2.acquire())
        lock1.release()
        self.assertTrue(lock2.acquire())
        lock2.release()


class TestAppDemoIntegration(unittest.TestCase):
    def test_app_demo_ui_curves_presets_and_shutdown(self) -> None:
        import app as app_mod

        app = app_mod.Alpha17App(demo=True, start_minimized=True)
        try:
            # Drain startup events
            deadline = time.monotonic() + 2.0
            while app._last_status is None and time.monotonic() < deadline:
                app.update()
                time.sleep(0.03)
            self.assertIsNotNone(app._last_status)

            # Test monotonic slider behavior
            app.monotonic_var.set(True)
            app.cpu_curve_card.set_curve([10, 20, 30, 40, 50, 60])
            app.cpu_curve_card._on_slider_move(2, 55)
            self.assertEqual(app.cpu_curve_card.get_curve(), [10, 20, 55, 55, 55, 60])

            # Test preset loading marks curve dirty
            app._load_curve_preset("cooling")
            self.assertEqual(app.cpu_curve_card.get_curve(), config.FAN_CURVE_PRESETS["cooling"]["cpu"])
            self.assertIn("未应用", app.dirty_lbl.cget("text"))

            # Apply scenario and wait for background worker
            app._apply_scenario("extreme")
            deadline = time.monotonic() + 2.0
            while app._last_status.scenario != "extreme" and time.monotonic() < deadline:
                app.update()
                time.sleep(0.05)
            self.assertEqual(app._last_status.scenario, "extreme")

            # Toggle Thermal Guard on and off cleanly
            app.guard_enabled_var.set(True)
            app._on_toggle_guard()
            self.assertTrue(app.thermal_guard.settings.enabled)
            app.guard_enabled_var.set(False)
            app._on_toggle_guard()
            self.assertFalse(app.thermal_guard.settings.enabled)

            # Test independent CPU / GPU fine controls
            app._apply_cpu_freq_cap(4200)
            app._on_cpu_boost_mode(hw_tuning.CPU_BOOST_MODES[4])
            app._apply_gpu_clock_cap(1950)
            deadline = time.monotonic() + 2.0
            while (
                app.cpu_ctrl.current_freq_cap_mhz != 4200
                or app.cpu_ctrl.current_boost_mode != 4
                or app.gpu_ctrl.locked_max_mhz != 1950
            ) and time.monotonic() < deadline:
                app.update()
                time.sleep(0.03)
            self.assertEqual(app.cpu_ctrl.current_freq_cap_mhz, 4200)
            self.assertEqual(app.cpu_ctrl.current_boost_mode, 4)
            self.assertEqual(app.gpu_ctrl.locked_max_mhz, 1950)
        finally:
            app._shutdown()


class TestHwTuning(unittest.TestCase):
    def test_cpu_controller_demo_and_guard_restore(self) -> None:
        cpu = hw_tuning.CpuPowerController(demo=True)
        self.assertTrue(cpu.set_freq_cap(4400, by_guard=False))
        self.assertEqual(cpu.current_freq_cap_mhz, 4400)
        # Guard temporarily lowers further to 3400 and clamps throttle
        self.assertTrue(cpu.set_freq_cap(3400, by_guard=True))
        self.assertTrue(cpu.set_throttle_clamp(True, cap_percent=99))
        self.assertEqual(cpu.current_freq_cap_mhz, 3400)
        self.assertTrue(cpu.is_throttle_clamped)
        # Restoring guard overrides returns cleanly to user's 4400 MHz and 100%
        cpu.restore_guard_overrides()
        self.assertEqual(cpu.current_freq_cap_mhz, 4400)
        self.assertFalse(cpu.is_throttle_clamped)

    def test_cpu_controller_native_powrprof_readonly(self) -> None:
        cpu = hw_tuning.CpuPowerController(demo=False)
        self.assertTrue(cpu.available)
        st = cpu.read_state()
        self.assertGreaterEqual(st.throttle_max_pct, 1)
        self.assertLessEqual(st.throttle_max_pct, 100)
        self.assertGreaterEqual(st.freq_cap_mhz, 0)

    def test_gpu_controller_demo_optimus_safe_and_restore(self) -> None:
        gpu = hw_tuning.GpuClockController(demo=True)
        self.assertTrue(gpu.available)
        # Optimus-safe: ec_gpu_temp == 0 returns None without waking dGPU
        self.assertIsNone(gpu.get_telemetry(ec_gpu_temp=0))
        tele = gpu.get_telemetry(ec_gpu_temp=72)
        self.assertIsNotNone(tele)
        assert tele is not None
        self.assertGreater(tele.power_w, 0.0)

        ok, _ = gpu.set_clock_cap(2100, by_guard=False)
        self.assertTrue(ok)
        self.assertEqual(gpu.locked_max_mhz, 2100)
        ok, _ = gpu.set_clock_cap(1600, by_guard=True)
        self.assertTrue(ok)
        self.assertEqual(gpu.locked_max_mhz, 1600)
        gpu.restore_guard_overrides()
        self.assertEqual(gpu.locked_max_mhz, 2100)
        gpu.close()


class TestThermalGuard(unittest.TestCase):
    def _st(
        self,
        *,
        cpu: int = 60,
        gpu: int = 50,
        scenario: str = "extreme",
        boost: bool = False,
        adv: bool = False,
    ) -> msi_ec.EcStatus:
        return msi_ec.EcStatus(
            cpu_temp=cpu,
            gpu_temp=gpu,
            scenario=scenario,
            cooler_boost=boost,
            advanced_fan=adv,
        )

    def test_safe_floor_continuous_interpolation(self) -> None:
        # Midpoint between 71°C (50%) and 78°C (57%) -> ~54%
        spd = thermal_guard.interpolate_speed(74.5, msi_ec.DEFAULT_CPU_TEMPS, msi_ec.DEFAULT_CPU_CURVE)
        self.assertIn(spd, (53, 54))
        # Above 85°C ramps steeply toward 150%
        hi_spd = thermal_guard.interpolate_speed(93.0, msi_ec.DEFAULT_CPU_TEMPS, msi_ec.DEFAULT_CPU_CURVE)
        self.assertGreaterEqual(hi_spd, 130)

        curve = thermal_guard.build_safe_floor_curve(
            74, 77.0, msi_ec.DEFAULT_CPU_TEMPS, msi_ec.DEFAULT_CPU_CURVE, thermal_guard.CPU_SAFETY_FLOOR
        )
        # Higher brackets must always preserve fail-safe floor (>= 95, >= 130)
        self.assertGreaterEqual(curve[4], 95)
        self.assertGreaterEqual(curve[5], 130)
        # Monotonic from active bracket upward
        self.assertLessEqual(curve[3], curve[4])
        self.assertLessEqual(curve[4], curve[5])

    def test_rapid_spike_triggers_predictive_boost(self) -> None:
        guard = thermal_guard.ThermalGuard(thermal_guard.GuardSettings(enabled=True, boost_cpu_temp=88))
        d1 = guard.evaluate(
            self._st(cpu=72),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=10.0,
        )
        self.assertIsNone(d1.set_cooler_boost)

        # +10°C in 2.0s (+5°C/s) at 82°C (< 88°C static threshold) -> predictive Cooler Boost!
        d2 = guard.evaluate(
            self._st(cpu=82),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=12.0,
        )
        self.assertIs(d2.set_cooler_boost, True)
        self.assertTrue(guard.guard_forced_boost)
        self.assertTrue(d2.fast_poll)

    def test_acpi_emergency_fast_two_step_downshift(self) -> None:
        # Even when EC[0x68] lags at 89°C, ACPI ThermalZone hitting 99.5°C triggers fast emergency downshift!
        guard = thermal_guard.ThermalGuard(
            thermal_guard.GuardSettings(enabled=True, use_acpi_temp=True, emergency_acpi_temp=99)
        )
        # t=0: fires boost
        d0 = guard.evaluate(
            self._st(cpu=89, scenario="extreme", boost=False),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            acpi_temp=99.5,
            now=100.0,
        )
        self.assertIs(d0.set_cooler_boost, True)
        self.assertIsNone(d0.set_scenario)

        # t=2.2s with boost already on and ACPI still 99.5°C -> jumps 2 tiers extreme -> balanced AND trims CPU MHz!
        d1 = guard.evaluate(
            self._st(cpu=89, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            acpi_temp=99.5,
            now=102.2,
        )
        self.assertEqual(d1.set_scenario, "balanced")
        self.assertEqual(d1.set_cpu_freq_mhz, 4200)
        self.assertTrue(guard.downshifted)
        self.assertEqual(guard.desired_scenario, "extreme")

    def test_independent_cpu_only_stepping_leaves_gpu_and_shift_untouched(self) -> None:
        settings = thermal_guard.GuardSettings(
            enabled=True,
            independent_cpu_freq=True,
            independent_gpu_clock=True,
            boost_cpu_temp=88,
            stepdown_cpu_temp=91,
            emergency_cpu_temp=95,
            stepdown_hold_sec=5,
            recover_hold_sec=12,
        )
        guard = thermal_guard.ThermalGuard(settings)
        guard.notify_user_cpu_freq(0)

        # CPU 92°C (sustained), GPU cool at 60°C
        d0 = guard.evaluate(
            self._st(cpu=92, gpu=60, scenario="extreme", boost=False),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=10.0,
        )
        self.assertIs(d0.set_cooler_boost, True)

        # Step 1: only CPU MHz steps down to 4600; GPU and EC Shift stay untouched!
        d1 = guard.evaluate(
            self._st(cpu=92, gpu=60, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=15.5,
        )
        self.assertEqual(d1.set_cpu_freq_mhz, 4600)
        self.assertIsNone(d1.set_gpu_clock_mhz)
        self.assertIsNone(d1.set_scenario)
        self.assertEqual(d1.state, "stepping")

        # Step 2: CPU steps down to 4200; still no GPU/Shift disturbance!
        d2 = guard.evaluate(
            self._st(cpu=92, gpu=60, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=21.0,
        )
        self.assertEqual(d2.set_cpu_freq_mhz, 4200)
        self.assertIsNone(d2.set_scenario)

        # CPU cools to 75°C -> recovers 4200 -> 4600 -> 0 (unlimited)
        guard.evaluate(
            self._st(cpu=75, gpu=55, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=25.0,
        )
        d_rec1 = guard.evaluate(
            self._st(cpu=75, gpu=55, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=38.0,
        )
        self.assertEqual(d_rec1.set_cpu_freq_mhz, 4600)
        d_rec2 = guard.evaluate(
            self._st(cpu=75, gpu=55, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=51.0,
        )
        self.assertEqual(d_rec2.set_cpu_freq_mhz, 0)
        self.assertFalse(guard.cpu_freq_stepped)

    def test_independent_gpu_only_stepping_leaves_cpu_and_shift_untouched(self) -> None:
        settings = thermal_guard.GuardSettings(
            enabled=True,
            independent_cpu_freq=True,
            independent_gpu_clock=True,
            boost_gpu_temp=82,
            stepdown_gpu_temp=85,
            stepdown_hold_sec=5,
            recover_hold_sec=12,
        )
        guard = thermal_guard.ThermalGuard(settings)
        guard.notify_user_gpu_clock(2100)  # user already manually capped at 2100 MHz

        guard.evaluate(
            self._st(cpu=64, gpu=86, scenario="extreme", boost=False),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=10.0,
        )
        d1 = guard.evaluate(
            self._st(cpu=64, gpu=86, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=15.5,
        )
        # Next lower step strictly below user's 2100 MHz is 2000 MHz; CPU & Shift untouched
        self.assertEqual(d1.set_gpu_clock_mhz, 2000)
        self.assertIsNone(d1.set_cpu_freq_mhz)
        self.assertIsNone(d1.set_scenario)

        # Cools down -> recovers back to user's 2100 MHz (not 0!)
        guard.evaluate(
            self._st(cpu=58, gpu=70, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=20.0,
        )
        d_rec = guard.evaluate(
            self._st(cpu=58, gpu=70, scenario="extreme", boost=True),
            base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
            base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
            now=33.0,
        )
        self.assertEqual(d_rec.set_gpu_clock_mhz, 2100)
        self.assertFalse(guard.gpu_clock_stepped)

    def test_full_progressive_downshift_turbo_clamp_and_recovery(self) -> None:
        settings = thermal_guard.GuardSettings(
            enabled=True,
            independent_cpu_freq=False,
            independent_gpu_clock=False,
            boost_cpu_temp=88,
            stepdown_cpu_temp=91,
            emergency_cpu_temp=94,
            stepdown_hold_sec=6,
            recover_hold_sec=15,
            emergency_turbo_clamp=True,
        )
        guard = thermal_guard.ThermalGuard(settings)
        cur_scen = "extreme"
        cur_boost = False

        def step(t: float, cpu: int) -> thermal_guard.ThermalDecision:
            nonlocal cur_scen, cur_boost
            d = guard.evaluate(
                self._st(cpu=cpu, gpu=60, scenario=cur_scen, boost=cur_boost),
                base_cpu_curve=msi_ec.DEFAULT_CPU_CURVE,
                base_gpu_curve=msi_ec.DEFAULT_GPU_CURVE,
                now=t,
            )
            if d.set_cooler_boost is not None:
                cur_boost = d.set_cooler_boost
            if d.set_scenario is not None:
                cur_scen = d.set_scenario
            return d

        # Sustained 92°C (normal overheat): boost -> high -> balanced -> low -> eco
        step(10.0, 92)
        self.assertTrue(cur_boost)
        self.assertEqual(cur_scen, "extreme")

        step(16.5, 92)
        self.assertEqual(cur_scen, "high")
        step(23.0, 92)
        self.assertEqual(cur_scen, "balanced")
        step(29.5, 92)
        self.assertEqual(cur_scen, "low")
        step(36.0, 92)
        self.assertEqual(cur_scen, "eco")

        # Still hits emergency 95°C even in eco -> fires last-resort CPU turbo clamp!
        step(38.0, 95)
        d_clamp = step(40.5, 95)
        self.assertIs(d_clamp.set_turbo_clamp, True)
        self.assertTrue(guard.turbo_clamped)

        # Cools down to 74°C -> gradually recovers turbo clamp, then eco->low->balanced->high->extreme, then boost off
        step(45.0, 74)
        d_unclamp = step(61.0, 74)
        self.assertIs(d_unclamp.set_turbo_clamp, False)
        self.assertFalse(guard.turbo_clamped)

        for t_next, expected in ((77.0, "low"), (93.0, "balanced"), (109.0, "high"), (125.0, "extreme")):
            step(t_next, 74)
            self.assertEqual(cur_scen, expected)
        self.assertFalse(guard.downshifted)

        # Boost stays on until cool for 10s after full recovery
        step(126.0, 74)
        self.assertTrue(cur_boost)
        step(137.0, 74)
        self.assertFalse(cur_boost)

    def test_disable_guard_restores_all_overrides(self) -> None:
        guard = thermal_guard.ThermalGuard(thermal_guard.GuardSettings(enabled=True))
        guard.desired_scenario = "extreme"
        guard.downshifted = True
        guard.guard_forced_boost = True
        guard.turbo_clamped = True
        guard.dynamic_curve_active = True
        guard.user_cpu_freq_mhz = 4400
        guard.active_cpu_freq_mhz = 3400
        guard.user_gpu_clock_mhz = 0
        guard.active_gpu_clock_mhz = 1800

        dec = guard.reset_for_disable()
        self.assertEqual(dec.set_scenario, "extreme")
        self.assertIs(dec.set_cooler_boost, False)
        self.assertIs(dec.set_turbo_clamp, False)
        self.assertEqual(dec.set_cpu_freq_mhz, 4400)
        self.assertEqual(dec.set_gpu_clock_mhz, 0)
        self.assertTrue(dec.restore_user_curves)
        self.assertFalse(guard.downshifted)
        self.assertFalse(guard.turbo_clamped)
        self.assertFalse(guard.cpu_freq_stepped)
        self.assertFalse(guard.gpu_clock_stepped)


if __name__ == "__main__":
    unittest.main()

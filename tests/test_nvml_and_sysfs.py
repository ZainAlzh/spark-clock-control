"""CPU-only Linux & macOS unit tests for ctypes NVML wrapper, sysfs discovery, and CSV telemetry."""
from __future__ import annotations

import ctypes
import json
import pathlib
from typing import Any

import pytest

from spark_clock_control.governor import (
    GPU_MIN_LOCK_MHZ,
    NVML_REASON_HW_THERMAL,
    NVML_REASON_SW_POWER_CAP,
    NvmlHandle,
    ThermalCsvLogger,
    apply_acpi_fans,
    apply_cpu,
    atomic,
    discover_acpi_fans,
    discover_fans,
    discover_zones,
    read_all,
    read_cpu_max_khz,
    read_dmi_product_name,
    read_meminfo_kb,
    resolve_boost_mhz,
    resolve_ceiling_mhz,
    resolve_cpu_turbo,
)


class _FakeFunc:
    def __init__(self, impl: Any) -> None:
        self._impl = impl
        self.argtypes: Any = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> int:
        return int(self._impl(*args))


class _FakeNvmlLib:
    def __init__(self, *, temp: int = 71, sm_mhz: int = 2400, power_mw: int = 44500, reasons: int = 0) -> None:
        self.temp = temp
        self.sm_mhz = sm_mhz
        self.power_mw = power_mw
        self.reasons = reasons
        self.locked_calls: list[tuple[int, int]] = []
        self.reset_calls = 0
        self.shutdown_calls = 0
        self.fail_query = False

        self.nvmlInit_v2 = _FakeFunc(lambda: 0)
        self.nvmlShutdown = _FakeFunc(self._shutdown)
        self.nvmlDeviceGetHandleByIndex_v2 = _FakeFunc(self._get_handle)
        self.nvmlDeviceGetTemperature = _FakeFunc(self._get_temp)
        self.nvmlDeviceGetClockInfo = _FakeFunc(self._get_clock)
        self.nvmlDeviceGetPowerUsage = _FakeFunc(self._get_power)
        self.nvmlDeviceGetCurrentClocksThrottleReasons = _FakeFunc(self._get_reasons)
        self.nvmlDeviceSetGpuLockedClocks = _FakeFunc(self._set_locked)
        self.nvmlDeviceResetGpuLockedClocks = _FakeFunc(self._reset_locked)

    def _shutdown(self) -> int:
        self.shutdown_calls += 1
        return 0

    def _get_handle(self, idx: int, out_ptr: Any) -> int:
        assert idx == 0
        out_ptr._obj.value = 0x1234
        return 0

    def _get_temp(self, _dev: Any, _sensor: int, out_ptr: Any) -> int:
        if self.fail_query:
            return 999
        out_ptr._obj.value = self.temp
        return 0

    def _get_clock(self, _dev: Any, _clock_type: int, out_ptr: Any) -> int:
        out_ptr._obj.value = self.sm_mhz
        return 0

    def _get_power(self, _dev: Any, out_ptr: Any) -> int:
        out_ptr._obj.value = self.power_mw
        return 0

    def _get_reasons(self, _dev: Any, out_ptr: Any) -> int:
        out_ptr._obj.value = self.reasons
        return 0

    def _set_locked(self, _dev: Any, min_mhz: ctypes.c_uint, max_mhz: ctypes.c_uint) -> int:
        self.locked_calls.append((int(min_mhz.value), int(max_mhz.value)))
        return 0

    def _reset_locked(self, _dev: Any) -> int:
        self.reset_calls += 1
        return 0


def test_nvml_handle_signatures_query_and_lock() -> None:
    fake = _FakeNvmlLib(temp=74, sm_mhz=2520, power_mw=43210, reasons=NVML_REASON_SW_POWER_CAP)
    handle = NvmlHandle(gpu_index=0, lib_loader=lambda: fake)
    assert fake.nvmlDeviceGetTemperature.restype is ctypes.c_int
    assert fake.nvmlDeviceSetGpuLockedClocks.argtypes == [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]

    temp, sm, pwr, reasons = handle.query()
    assert (temp, sm, pwr, reasons) == (74.0, 2520, 43.21, NVML_REASON_SW_POWER_CAP)

    handle.set_gpu_cap(2200)
    assert fake.locked_calls == [(GPU_MIN_LOCK_MHZ, 2200)]
    handle.set_gpu_cap(None)
    assert fake.reset_calls == 1

    fake.fail_query = True
    with pytest.raises(RuntimeError, match="nvml query rc"):
        handle.query()
    assert handle.lib is None and fake.shutdown_calls == 1


def test_sysfs_discovery_tsoc_exclusion_and_csv_logger(tmp_path: pathlib.Path) -> None:
    sysfs = tmp_path / "sys"
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text("MemAvailable:   65536000 kB\nSwapFree:        4096000 kB\n", encoding="utf-8")

    # Thermal zones: TGPU (88 C), TS0P (76 C), TSOC (95 C aggregate — must NOT pollute CPU!)
    zones_spec = [
        ("thermal_zone0", "gpu-thermal", "\\_SB_.TGPU", "88000"),
        ("thermal_zone1", "cpu-thermal", "\\_SB_.TS0P", "76000"),
        ("thermal_zone2", "soc-max", "\\_SB_.TSOC", "95000"),
    ]
    for zname, ztype, acpi, temp_mc in zones_spec:
        zd = sysfs / "class/thermal" / zname
        (zd / "device").mkdir(parents=True)
        (zd / "type").write_text(ztype + "\n", encoding="utf-8")
        (zd / "device/path").write_text(acpi + "\n", encoding="utf-8")
        (zd / "temp").write_text(temp_mc + "\n", encoding="utf-8")

    # ACPI Fan + hwmon fan + cpufreq + DMI
    cd = sysfs / "class/thermal/cooling_device0"
    cd.mkdir(parents=True)
    (cd / "type").write_text("Fan\n", encoding="utf-8")
    (cd / "cur_state").write_text("0\n", encoding="utf-8")
    (cd / "max_state").write_text("100\n", encoding="utf-8")

    hwmon = sysfs / "class/hwmon/hwmon0"
    hwmon.mkdir(parents=True)
    (hwmon / "fan1_input").write_text("3200\n", encoding="utf-8")

    p0 = sysfs / "devices/system/cpu/cpufreq/policy0"
    p0.mkdir(parents=True)
    (p0 / "cpuinfo_max_freq").write_text("3900000\n", encoding="utf-8")
    (p0 / "scaling_max_freq").write_text("3900000\n", encoding="utf-8")
    (p0 / "scaling_cur_freq").write_text("3600000\n", encoding="utf-8")

    dmi = sysfs / "class/dmi/id"
    dmi.mkdir(parents=True)
    (dmi / "product_name").write_text("NVIDIA_DGX_Spark\n", encoding="utf-8")

    assert read_dmi_product_name(sysfs_root=sysfs) == "NVIDIA_DGX_Spark"
    assert read_meminfo_kb(proc) == (65536000, 4096000)

    zdefs = discover_zones(sysfs)
    fans = discover_fans(sysfs)
    acpi_fans = discover_acpi_fans(sysfs)
    assert len(zdefs) == 3 and len(fans) == 1 and len(acpi_fans) == 1

    fake = _FakeNvmlLib(temp=75, sm_mhz=2200, power_mw=68000, reasons=NVML_REASON_HW_THERMAL)
    nvml = NvmlHandle(lib_loader=lambda: fake)
    temp, gpu_z, cpu_z, all_max, sw_th, hw_th, extra = read_all(nvml, zdefs, fans)
    assert temp == 75.0
    assert gpu_z == 88.0
    assert cpu_z == 76.0  # TSOC=95 C excluded from CPU trigger!
    assert all_max == 95.0
    assert sw_th is False and hw_th is True
    assert extra["fan_rpm"] == [3200]

    assert apply_acpi_fans(acpi_fans, 100) == 100
    assert (cd / "cur_state").read_text(encoding="utf-8").strip() == "100"

    apply_cpu("stock", cpu_turbo=False, cpufreq_dir=sysfs / "devices/system/cpu/cpufreq")
    assert read_cpu_max_khz(sysfs / "devices/system/cpu/cpufreq") == [3600000]
    apply_cpu("caps", cpu_turbo=False, cpufreq_dir=sysfs / "devices/system/cpu/cpufreq")
    assert read_cpu_max_khz(sysfs / "devices/system/cpu/cpufreq") == [2600000]

    # CSV logger works cleanly on both Linux and macOS (fdatasync fallback)
    tdir = tmp_path / "thermal"
    logger = ThermalCsvLogger(zdefs, thermal_dir=tdir, fsync_secs=60.0, cpufreq_dir=sysfs / "devices/system/cpu/cpufreq", proc_root=proc)
    logger.maybe_write(1735300000.0, temp, extra)
    logger.close()
    csv_files = list(tdir.glob("thermal-*.csv"))
    assert len(csv_files) == 1
    lines = csv_files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "zone_gpu-thermal,zone_cpu-thermal,zone_soc-max" in lines[0]
    assert ",75,68.00,2200,NotActive,Active," in lines[1]

    # Atomic JSON write works even for files without suffix
    dst = tmp_path / "status"
    atomic(dst, {"gpu": "warm"}, do_fsync=True)
    assert json.loads(dst.read_text(encoding="utf-8")) == {"gpu": "warm"}


def test_config_file_resolvers(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPARK_GPU_CEILING_MHZ", raising=False)
    monkeypatch.delenv("SPARK_GPU_BOOST_MHZ", raising=False)
    monkeypatch.delenv("SPARK_CPU_TURBO", raising=False)
    cfile = tmp_path / "ceiling"
    bfile = tmp_path / "boost"
    tfile = tmp_path / "turbo"
    cfile.write_text("2300\n", encoding="utf-8")
    bfile.write_text("2500\n", encoding="utf-8")
    tfile.write_text("true\n", encoding="utf-8")
    assert resolve_ceiling_mhz(None, ceiling_file=cfile) == 2300
    assert resolve_boost_mhz(None, 2300, boost_file=bfile) == 2500
    assert resolve_cpu_turbo(False, turbo_file=tfile) is True

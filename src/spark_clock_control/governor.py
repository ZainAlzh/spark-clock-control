"""spark-clock-control: Zero-spawn ctypes NVML thermal & dI/dt power-transient governor
for NVIDIA GB10 / DGX Spark clusters (Founders Edition and partner boards).

Core design (tuned on >4.1M 1 Hz NVML samples and FE transient forensics):
  - Zero subprocess forks in steady state: polls NVML directly via ctypes at 2 Hz (500 ms).
  - Decoupled CPU and GPU ladders: hot CPU zones (TS0*/TS1*) never throttle the GPU, and
    aggregate TSOC (= max(CPU, TGPU)) is excluded from CPU triggers.
  - Active-band GPU boost (2520 MHz default, opt-out via --boost-mhz): enters only after 1.0 s
    (2 ticks) of steady active decode (22..56 W, |dP| <= 15 W, GPU <= 75 C, TGPU <= 83 C, no
    thermal flags) and drops in 1 tick (0.0 s) back to stock (2400 MHz) when idle (< 20 W,
    re-arming the FE idle->prefill dI/dt shield) or when heavy prefill starts (>= 60 W).
  - Proactive heavy-prefill knee (stock -> warm 2200 MHz after 1.0 s at >= 68 W & GPU >= 79 C
    or TGPU >= 87.5 C) sheds ~18-20 W before FE units hit hw_thermal.
  - 0.5 s transient 85.5-87.9 C emerg shield (stock -> warm on tick 1; tick 2 or >= 88 C /
    >= 96 C TGPU / hw_thermal still instant emerg).
  - Un-traps caps (2000 MHz) -> warm (2200 MHz) recovery at < 58 W, <= 79 C GPU, <= 89 C TGPU
    (3.0 s, hw_th=0) and fast decode recovery warm -> stock (3.0 s at < 54 W, <= 75 C / 83 C).
  - DMI auto-detection of Founders Edition (`NVIDIA_DGX_Spark`) vs non-FE partner boards
    (e.g. ASUS Ascent GX10, Acer Veriton GN100), keeping >= 2200 MHz floor on non-FE units
    unless NVML hw_thermal is actually active.
  - 4-state feedforward ACPI fan floor (0% / 50% / 80% / 100%, 45 s max hold) and 1 Hz CSV
    telemetry with 60 s fdatasync cadence (eliminating 1 Hz NVMe flush storms).
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Sequence

_FDATASYNC = getattr(os, "fdatasync", os.fsync)

R = pathlib.Path(os.environ.get("SPARK_STATE_DIR", "/var/lib/spark-clock-guard"))
THERMAL_DIR = pathlib.Path(os.environ.get("SPARK_THERMAL_DIR", "/var/log/spark-thermal"))
THERMAL_KEEP_DAYS = int(os.environ.get("SPARK_THERMAL_KEEP_DAYS", "14"))
THERMAL_FSYNC_SECS = float(os.environ.get("SPARK_THERMAL_FSYNC_SECS", "60.0"))
SYSFS_ROOT = pathlib.Path(os.environ.get("SPARK_SYSFS_ROOT", "/sys"))
PROC_ROOT = pathlib.Path(os.environ.get("SPARK_PROC_ROOT", "/proc"))
CPUFREQ = SYSFS_ROOT / "devices/system/cpu/cpufreq"
CEILING_FILE = pathlib.Path(os.environ.get("SPARK_CEILING_FILE", "/etc/spark-clock-ceiling-mhz"))
BOOST_FILE = pathlib.Path(os.environ.get("SPARK_BOOST_FILE", "/etc/spark-clock-boost-mhz"))
CPU_TURBO_FILE = pathlib.Path(os.environ.get("SPARK_CPU_TURBO_FILE", "/etc/spark-cpu-turbo"))

CPU_ORDER = ["stock", "caps", "hot", "emerg"]
GPU_ORDER = ["boost", "stock", "warm", "caps", "hot", "emerg"]

CPU_KHZ = {"stock": None, "caps": 2600000, "hot": 2000000, "emerg": 1500000}

CPU_TRIG = {"caps": 90.0, "hot": 93.0, "emerg": 96.0}
GPU_TRIG = {"warm": 80.0, "caps": 82.0, "hot": 84.0, "emerg": 85.5}
GPU_ZONE_TRIG = {"warm": 88.0, "caps": 91.0, "hot": 93.5, "emerg": 95.5}

GPU_MIN_LOCK_MHZ = 300
RECOVER_MARGIN_GPU = {"warm": 4.0, "caps": 4.5, "hot": 5.0, "emerg": 5.5}
RECOVER_SECS_GPU = {"warm": 4.0, "caps": 4.0, "hot": 5.0, "emerg": 10.0}
RECOVER_MARGIN_CPU = 5.0
RECOVER_SECS_CPU = 8.0
FAST_RECOVER_SECS = 5.0
FAST_RECOVER_GPU_C = 72.0
FAST_RECOVER_ZONE_C = 82.0
WARM_DECODE_RECOVER_SECS = 3.0
WARM_DECODE_RECOVER_MAX_W = 54.0
WARM_DECODE_RECOVER_GPU_C = 75.0
WARM_DECODE_RECOVER_ZONE_C = 83.0
CAPS_RECOVER_SECS = 3.0
CAPS_RECOVER_MAX_W = 58.0
CAPS_RECOVER_GPU_C = 79.0
CAPS_RECOVER_ZONE_C = 89.0
EMERG_HARD_GPU_C = 88.0
EMERG_HARD_ZONE_C = 96.0
EMERG_STEPUP_SECS = 5.0
EMERG_STEPUP_GPU_C = 76.0
EMERG_STEPUP_ZONE_C = 84.0
BOOST_ENTER_TICKS = 2
BOOST_MIN_POWER_W = 22.0
BOOST_MAX_POWER_W = 56.0
BOOST_MAX_DP_W = 15.0
BOOST_ENTER_GPU_C = 75.0
BOOST_ENTER_ZONE_C = 83.0
BOOST_EXIT_IDLE_W = 20.0
BOOST_EXIT_PREFILL_W = 60.0
BOOST_EXIT_GPU_C = 78.0
BOOST_EXIT_ZONE_C = 86.0
PROACTIVE_PREFILL_W = 68.0
PROACTIVE_PREFILL_GPU_C = 79.0
PROACTIVE_PREFILL_ZONE_C = 87.5
PROACTIVE_PREFILL_TICKS = 2
POLL_SECS = 0.5
DOWN_DEBOUNCE_TICKS_GPU = {"stock": 1, "warm": 4, "caps": 4, "hot": 2, "emerg": 2}
DOWN_DEBOUNCE_TICKS_CPU = {"caps": 4, "hot": 2, "emerg": 1}
HW_TH_DEBOUNCE_TICKS = 2
FAN_HOLD_SECS = 30.0
FAN_MAX_HOLD_SECS = 45.0
FAN_STATE_IDLE = 0
FAN_STATE_WARM = 50
FAN_STATE_BURST = 80
FAN_STATE_MAX = 100

NVML_REASON_SW_POWER_CAP = 0x04
NVML_REASON_HW_SLOWDOWN = 0x08
NVML_REASON_SW_THERMAL = 0x20
NVML_REASON_HW_THERMAL = 0x40


def make_gpu_ladder(ceiling_mhz: int, boost_mhz: int = 2520) -> dict[str, int]:
    """Build monotonic GB10 GPU frequency ladder anchored on 2,400 MHz stock + 2,200 MHz V^2*f knee."""
    c = max(1800, min(2500, int(ceiling_mhz)))
    b = max(c, min(2600, int(boost_mhz)))
    if c >= 2350:
        return {"boost": b, "stock": c, "warm": 2200, "caps": 2000, "hot": 1750, "emerg": 1350}
    if c >= 2250:
        return {"boost": b, "stock": c, "warm": 2150, "caps": 1975, "hot": 1725, "emerg": 1350}
    return {"boost": b, "stock": c, "warm": min(c - 100, 2100), "caps": 1950, "hot": 1700, "emerg": 1350}


def resolve_boost_mhz(
    cli_boost: int | None,
    ceiling_mhz: int,
    boost_file: pathlib.Path = BOOST_FILE,
) -> int:
    if cli_boost is not None:
        return max(ceiling_mhz, min(2600, int(cli_boost)))
    env_v = os.environ.get("SPARK_GPU_BOOST_MHZ", "").strip()
    if env_v:
        try:
            return max(ceiling_mhz, min(2600, int(env_v)))
        except ValueError:
            pass
    try:
        if boost_file.is_file():
            return max(ceiling_mhz, min(2600, int(boost_file.read_text(encoding="utf-8").strip())))
    except OSError:
        pass
    except ValueError:
        pass
    return max(ceiling_mhz, 2520)


def resolve_ceiling_mhz(
    cli_ceiling: int | None,
    ceiling_file: pathlib.Path = CEILING_FILE,
) -> int:
    if cli_ceiling is not None:
        return max(1800, min(2500, int(cli_ceiling)))
    env_v = os.environ.get("SPARK_GPU_CEILING_MHZ", "").strip()
    if env_v:
        try:
            return max(1800, min(2500, int(env_v)))
        except ValueError:
            pass
    try:
        if ceiling_file.is_file():
            return max(1800, min(2500, int(ceiling_file.read_text(encoding="utf-8").strip())))
    except (OSError, ValueError):
        pass
    return 2400


GPU_MHZ = make_gpu_ladder(2400)


def set_process_comm(name: str) -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        libc.prctl.restype = ctypes.c_int
        libc.prctl(15, name.encode("ascii")[:15], 0, 0, 0)
    except Exception:
        pass


def _configure_nvml_signatures(lib: Any) -> None:
    """Explicitly declare ctypes argtypes/restype for ABI safety on ARM64 and x86_64."""
    lib.nvmlInit_v2.argtypes = []
    lib.nvmlInit_v2.restype = ctypes.c_int
    if hasattr(lib, "nvmlShutdown"):
        lib.nvmlShutdown.argtypes = []
        lib.nvmlShutdown.restype = ctypes.c_int
    lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
    lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
    lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
    lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
    lib.nvmlDeviceGetClockInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
    lib.nvmlDeviceGetClockInfo.restype = ctypes.c_int
    lib.nvmlDeviceGetPowerUsage.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
    lib.nvmlDeviceGetPowerUsage.restype = ctypes.c_int
    lib.nvmlDeviceGetCurrentClocksThrottleReasons.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulonglong),
    ]
    lib.nvmlDeviceGetCurrentClocksThrottleReasons.restype = ctypes.c_int
    lib.nvmlDeviceSetGpuLockedClocks.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    lib.nvmlDeviceSetGpuLockedClocks.restype = ctypes.c_int
    lib.nvmlDeviceResetGpuLockedClocks.argtypes = [ctypes.c_void_p]
    lib.nvmlDeviceResetGpuLockedClocks.restype = ctypes.c_int


class NvmlHandle:
    """Zero-spawn ctypes NVML client with explicit ABI signatures and nvidia-smi fallback."""

    def __init__(
        self,
        gpu_index: int = 0,
        *,
        lib_loader: Any = None,
        dry_run: bool = False,
    ) -> None:
        self.gpu_index = int(gpu_index)
        self._lib_loader = lib_loader or (lambda: ctypes.CDLL("libnvidia-ml.so.1"))
        self.dry_run = dry_run
        self.lib: Any = None
        self.dev = ctypes.c_void_p()
        self._init()

    def _init(self) -> None:
        lib = self._lib_loader()
        _configure_nvml_signatures(lib)
        rc = lib.nvmlInit_v2()
        if rc != 0:
            raise RuntimeError(f"nvmlInit_v2 rc={rc}")
        dev = ctypes.c_void_p()
        rc = lib.nvmlDeviceGetHandleByIndex_v2(self.gpu_index, ctypes.byref(dev))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetHandleByIndex_v2(index={self.gpu_index}) rc={rc}")
        self.lib = lib
        self.dev = dev

    def close(self) -> None:
        if self.lib is not None:
            try:
                if hasattr(self.lib, "nvmlShutdown"):
                    self.lib.nvmlShutdown()
            except Exception:
                pass
            self.lib = None

    def query(self) -> tuple[float, int, float, int]:
        if self.lib is None:
            self._init()
        temp = ctypes.c_uint()
        sm = ctypes.c_uint()
        pwr = ctypes.c_uint()
        reasons = ctypes.c_ulonglong()
        rc1 = self.lib.nvmlDeviceGetTemperature(self.dev, 0, ctypes.byref(temp))
        rc2 = self.lib.nvmlDeviceGetClockInfo(self.dev, 1, ctypes.byref(sm))
        rc3 = self.lib.nvmlDeviceGetPowerUsage(self.dev, ctypes.byref(pwr))
        rc4 = self.lib.nvmlDeviceGetCurrentClocksThrottleReasons(self.dev, ctypes.byref(reasons))
        if rc1 != 0 or rc2 != 0 or rc3 != 0 or rc4 != 0:
            self.close()
            raise RuntimeError(f"nvml query rc={(rc1, rc2, rc3, rc4)}")
        return float(temp.value), int(sm.value), round(pwr.value / 1000.0, 2), int(reasons.value)

    def set_gpu_cap(self, mhz: int | None) -> None:
        if self.dry_run:
            return
        if self.lib is not None:
            if mhz is None:
                rc = self.lib.nvmlDeviceResetGpuLockedClocks(self.dev)
            else:
                rc = self.lib.nvmlDeviceSetGpuLockedClocks(
                    self.dev,
                    ctypes.c_uint(GPU_MIN_LOCK_MHZ),
                    ctypes.c_uint(mhz),
                )
            if rc == 0:
                return
        cmd = (
            ["nvidia-smi", "-i", str(self.gpu_index), "-rgc"]
            if mhz is None
            else ["nvidia-smi", "-i", str(self.gpu_index), "-lgc", f"{GPU_MIN_LOCK_MHZ},{mhz}"]
        )
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=5)


def cpu_need(r: tuple[float, float, float, bool, bool, bool]) -> str:
    _gpu, _gpu_z, cpu_z, _sw_th, _hw_th, error = r
    if error:
        return "caps"
    if cpu_z >= CPU_TRIG["emerg"]:
        return "emerg"
    if cpu_z >= CPU_TRIG["hot"]:
        return "hot"
    if cpu_z >= CPU_TRIG["caps"]:
        return "caps"
    return "stock"


def resolve_cpu_turbo(
    cli_turbo: bool,
    turbo_file: pathlib.Path = CPU_TURBO_FILE,
) -> bool:
    if cli_turbo:
        return True
    env_v = os.environ.get("SPARK_CPU_TURBO", "").strip().lower()
    if env_v in ("1", "true", "yes", "on"):
        return True
    try:
        if turbo_file.is_file() and turbo_file.read_text(encoding="utf-8").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            return True
    except OSError:
        pass
    return False


def gpu_need(r: tuple[float, float, float, bool, bool, bool], non_fe: bool = False) -> str:
    gpu, gpu_z, _cpu_z, _sw_th, hw_th, error = r
    if error:
        return "caps"
    if non_fe:
        # Non-FE partner boards (e.g. ASUS GX10 / Acer Veriton GN100): keep >= 2200 MHz ('warm')
        # floor unless NVML hw_thermal is actually active (prevents 86 C -> 1350 MHz prefill slams).
        if hw_th:
            if gpu >= 90.0 or gpu_z >= 96.5:
                return "emerg"
            return "hot"
        if gpu >= GPU_TRIG["warm"] or gpu_z >= GPU_ZONE_TRIG["warm"]:
            return "warm"
        return "stock"
    if gpu >= GPU_TRIG["emerg"] or gpu_z >= GPU_ZONE_TRIG["emerg"]:
        return "emerg"
    if gpu >= GPU_TRIG["hot"] or gpu_z >= GPU_ZONE_TRIG["hot"] or hw_th:
        return "hot"
    if gpu >= GPU_TRIG["caps"] or gpu_z >= GPU_ZONE_TRIG["caps"]:
        return "caps"
    if gpu >= GPU_TRIG["warm"] or gpu_z >= GPU_ZONE_TRIG["warm"]:
        return "warm"
    return "stock"


def cpu_cool(level: str, r: tuple[float, float, float, bool, bool, bool]) -> bool:
    return not r[5] and r[2] <= CPU_TRIG[level] - RECOVER_MARGIN_CPU


def cpu_fast_cool(r: tuple[float, float, float, bool, bool, bool]) -> bool:
    return not r[5] and r[2] <= FAST_RECOVER_ZONE_C


def gpu_cool(level: str, r: tuple[float, float, float, bool, bool, bool]) -> bool:
    gpu, gpu_z, _cpu_z, _sw_th, hw_th, error = r
    if error or hw_th:
        return False
    m = RECOVER_MARGIN_GPU[level]
    return gpu <= GPU_TRIG[level] - m and gpu_z <= GPU_ZONE_TRIG[level] - m


def gpu_fast_cool(r: tuple[float, float, float, bool, bool, bool]) -> bool:
    gpu, gpu_z, _cpu_z, _sw_th, hw_th, error = r
    return not error and not hw_th and gpu <= FAST_RECOVER_GPU_C and gpu_z <= FAST_RECOVER_ZONE_C


def step(
    order: list[str],
    level: str,
    need: str,
    cool: bool,
    cool_since: float | None,
    now: float,
    recover_secs: float,
    fast_cool: bool = False,
    fast_since: float | None = None,
    down_streak: int = 0,
    down_debounce_map: dict[str, int] | None = None,
) -> tuple[str, float | None, float | None, int]:
    cur_idx = order.index(level)
    need_idx = order.index(need)
    if need_idx > cur_idx:
        # Step down one ladder rung at a time (e.g. stock -> warm 2200 MHz before caps 2000 MHz)
        # unless 'emerg' is triggered, preventing 3x warm + 1x caps from skipping warm straight to caps.
        target = need if need == "emerg" else order[cur_idx + 1]
        req = (down_debounce_map or {}).get(target, 1)
        new_streak = down_streak + 1
        if new_streak >= req:
            return target, None, None, 0
        return level, None, None, new_streak
    down_streak = 0
    if level == "stock":
        return level, None, None, 0
    if need == "stock" and fast_cool:
        if fast_since is None:
            fast_since = now
        elif now - fast_since >= FAST_RECOVER_SECS:
            return "stock", None, None, 0
    else:
        fast_since = None
    if not cool:
        return level, None, fast_since, 0
    if cool_since is None:
        return level, now, fast_since, 0
    if now - cool_since >= recover_secs:
        return order[order.index(level) - 1], None, None, 0
    return level, cool_since, fast_since, 0


def gpu_boost_enter_ok(
    r: tuple[float, float, float, bool, bool, bool],
    power_w: float,
    prev_power_w: float | None,
    boost_enabled: bool,
) -> bool:
    if not boost_enabled or prev_power_w is None:
        return False
    gpu, gpu_z, _cpu_z, sw_th, hw_th, error = r
    if error or sw_th or hw_th:
        return False
    return (
        BOOST_MIN_POWER_W <= power_w <= BOOST_MAX_POWER_W
        and abs(power_w - prev_power_w) <= BOOST_MAX_DP_W
        and gpu <= BOOST_ENTER_GPU_C
        and gpu_z <= BOOST_ENTER_ZONE_C
    )


def gpu_boost_must_exit(
    r: tuple[float, float, float, bool, bool, bool],
    need: str,
    power_w: float,
) -> bool:
    gpu, gpu_z, _cpu_z, sw_th, hw_th, error = r
    return (
        error
        or sw_th
        or hw_th
        or need != "stock"
        or power_w < BOOST_EXIT_IDLE_W
        or power_w >= BOOST_EXIT_PREFILL_W
        or gpu >= BOOST_EXIT_GPU_C
        or gpu_z >= BOOST_EXIT_ZONE_C
    )


def gpu_step_v11(
    level: str,
    r: tuple[float, float, float, bool, bool, bool],
    power_w: float,
    prev_power_w: float | None,
    cool_since: float | None,
    fast_since: float | None,
    now: float,
    down_streak: int,
    boost_streak: int,
    prefill_streak: int,
    boost_enabled: bool,
    non_fe: bool = False,
) -> tuple[str, float | None, float | None, int, int, int]:
    """GPU state machine: active-band boost + proactive prefill knee + 0.5 s transient emerg shield + fast warm/caps/emerg recovery + non-FE 2200 MHz floor."""
    gpu, gpu_z, _cpu_z, _sw_th, hw_th, error = r
    need = gpu_need(r, non_fe=non_fe)

    # 1. Active-band boost exit is always 1-tick instant (re-arms idle dI/dt shield or yields to prefill).
    hard_emerg = need == "emerg" and (gpu >= EMERG_HARD_GPU_C or gpu_z >= EMERG_HARD_ZONE_C or hw_th)
    if level == "boost":
        if gpu_boost_must_exit(r, need, power_w):
            nxt = "emerg" if hard_emerg else ("warm" if need == "emerg" else "stock")
            return nxt, None, None, (1 if (need == "emerg" and not hard_emerg) else 0), 0, 0
        return "boost", None, None, 0, 0, 0

    # 1b. Hard emerg (>= 88 C GPU, >= 96 C TGPU, or hw_th while in emerg) is always 1-tick instant.
    # A single 0.5 s 85.5-87.9 C transient spike from stock steps immediately to 'warm' (2200 MHz,
    # shedding ~18 W) with down_streak=1 so a second consecutive >= 85.5 C tick still triggers 'emerg'.
    if hard_emerg:
        return "emerg", None, None, 0, 0, 0
    if level == "stock" and need == "emerg":
        return "warm", None, None, 1, 0, 0

    # 2. From stock: check proactive heavy-prefill knee (even if need jumped straight to caps/hot)
    # and active-band boost entry.
    if level == "stock":
        if need != "emerg":
            proactive_hit = (
                not error
                and power_w >= PROACTIVE_PREFILL_W
                and (gpu >= PROACTIVE_PREFILL_GPU_C or gpu_z >= PROACTIVE_PREFILL_ZONE_C)
            )
            if proactive_hit:
                new_pf = prefill_streak + 1
                new_ds = (down_streak + 1) if need != "stock" else 0
                if new_pf >= PROACTIVE_PREFILL_TICKS or new_ds >= DOWN_DEBOUNCE_TICKS_GPU["warm"]:
                    return "warm", None, None, 0, 0, 0
                return "stock", None, None, new_ds, 0, new_pf
            prefill_streak = 0
        if need == "stock":
            if gpu_boost_enter_ok(r, power_w, prev_power_w, boost_enabled):
                new_bs = boost_streak + 1
                if new_bs >= BOOST_ENTER_TICKS:
                    return "boost", None, None, 0, 0, 0
                return "stock", None, None, 0, new_bs, 0
            return "stock", None, None, 0, 0, 0
        boost_streak = 0

    # 3. Fast decode-transition recovery (warm -> stock in 3.0 s at < 54 W & <= 75/83 C),
    # emerg -> hot step-up (5.0 s at <= 76/84 C), and caps -> warm un-trap (3.0 s at < 58 W & <= 79/89 C).
    if level == "warm" and need == "stock" and not error and not hw_th:
        if power_w < WARM_DECODE_RECOVER_MAX_W and gpu <= WARM_DECODE_RECOVER_GPU_C and gpu_z <= WARM_DECODE_RECOVER_ZONE_C:
            if cool_since is None:
                cool_since = now
            elif now - cool_since >= WARM_DECODE_RECOVER_SECS:
                return "stock", None, None, 0, 0, 0
            return "warm", cool_since, None, 0, 0, 0

    if level == "emerg" and need != "emerg" and not error and not hw_th:
        if gpu <= EMERG_STEPUP_GPU_C and gpu_z <= EMERG_STEPUP_ZONE_C:
            if fast_since is None:
                fast_since = now
            elif now - fast_since >= EMERG_STEPUP_SECS:
                return "hot", None, None, 0, 0, 0
            return "emerg", cool_since, fast_since, 0, 0, 0

    if level == "caps" and need in ("stock", "warm") and not error and not hw_th:
        if power_w < CAPS_RECOVER_MAX_W and gpu <= CAPS_RECOVER_GPU_C and gpu_z <= CAPS_RECOVER_ZONE_C:
            if cool_since is None:
                cool_since = now
            elif now - cool_since >= CAPS_RECOVER_SECS:
                return "warm", None, None, 0, 0, 0
            return "caps", cool_since, None, 0, 0, 0

    # 4. Standard graduated step-down / recovery across stock..emerg.
    cool = level != "stock" and gpu_cool(level, r)
    fcool = level != "stock" and gpu_fast_cool(r)
    rec_s = RECOVER_SECS_GPU.get(level, 8.0)
    nxt, cs, fs, ds = step(
        GPU_ORDER,
        level,
        need,
        cool,
        cool_since,
        now,
        rec_s,
        fcool,
        fast_since,
        down_streak,
        DOWN_DEBOUNCE_TICKS_GPU,
    )
    return nxt, cs, fs, ds, 0, 0


def cpu_stock_khz(hw: int, cpu_turbo: bool = False) -> int:
    """Grace GB10 stock CPU cap: 3.60 GHz X925 / 2.60 GHz A725 (opt-in turbo: 3.90 / 2.81 GHz)."""
    if cpu_turbo:
        if hw >= 3500000:
            return min(hw, 3900000)
        if hw >= 2700000:
            return min(hw, 2808000)
        return hw
    if hw >= 3500000:
        return min(hw, 3600000)
    if hw >= 2700000:
        return min(hw, 2600000)
    return hw


def apply_cpu(
    level: str,
    cpu_turbo: bool = False,
    *,
    cpufreq_dir: pathlib.Path = CPUFREQ,
    dry_run: bool = False,
) -> None:
    if dry_run or not cpufreq_dir.exists():
        return
    for d in sorted(cpufreq_dir.glob("policy*")):
        hw = int((d / "cpuinfo_max_freq").read_text(encoding="utf-8"))
        k = CPU_KHZ[level]
        target = cpu_stock_khz(hw, cpu_turbo=cpu_turbo) if k is None else min(hw, k)
        (d / "scaling_max_freq").write_text(f"{target}\n", encoding="utf-8")


def read_cpu_max_khz(cpufreq_dir: pathlib.Path = CPUFREQ) -> list[int]:
    vals: set[int] = set()
    try:
        for p in cpufreq_dir.glob("policy*/scaling_max_freq"):
            try:
                vals.add(int(p.read_text(encoding="utf-8").strip()))
            except (OSError, ValueError):
                pass
    except OSError:
        pass
    return sorted(vals)


def atomic(p: pathlib.Path, x: dict[str, Any], do_fsync: bool = False) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    t = p.with_name(p.name + ".tmp")
    with t.open("w", encoding="utf-8") as h:
        h.write(json.dumps(x))
        h.flush()
        if do_fsync:
            os.fsync(h.fileno())
    t.replace(p)


def discover_zones(
    sysfs_root: pathlib.Path = SYSFS_ROOT,
) -> list[tuple[str, str, str, pathlib.Path]]:
    """Return (zone_name, ztype, acpi_tag, temp_path) sorted by zone name."""
    out: list[tuple[str, str, str, pathlib.Path]] = []
    thermal_root = sysfs_root / "class/thermal"
    if not thermal_root.exists():
        return out
    for z in sorted(thermal_root.glob("thermal_zone*")):
        tp = z / "temp"
        if not tp.exists():
            continue
        try:
            ztype = (z / "type").read_text(encoding="utf-8").strip()
        except OSError:
            ztype = z.name
        try:
            acpi = (z / "device/path").read_text(encoding="utf-8").strip().rsplit(".", 1)[-1]
        except OSError:
            acpi = z.name
        out.append((z.name, ztype, acpi, tp))
    return out


def discover_acpi_fans(sysfs_root: pathlib.Path = SYSFS_ROOT) -> list[tuple[pathlib.Path, int]]:
    out: list[tuple[pathlib.Path, int]] = []
    thermal_root = sysfs_root / "class/thermal"
    if not thermal_root.exists():
        return out
    for d in sorted(thermal_root.glob("cooling_device*")):
        tp, cur, mx = d / "type", d / "cur_state", d / "max_state"
        if not (tp.is_file() and cur.is_file() and mx.is_file()):
            continue
        try:
            if tp.read_text(encoding="utf-8").strip() == "Fan":
                out.append((cur, int(mx.read_text(encoding="utf-8").strip())))
        except (OSError, ValueError):
            pass
    return out


def compute_fan_target(
    power_w: float,
    gpu_c: float,
    gpu_z_c: float,
    cur_state: int,
    hold_until: float,
    now: float,
) -> tuple[int, float]:
    """Feedforward acpi_fan floor: pre-spins on power/heat before die hotspots climb."""
    if power_w >= 58.0 or gpu_c >= 76.0 or gpu_z_c >= 85.0:
        return FAN_STATE_MAX, now + FAN_MAX_HOLD_SECS
    if power_w >= 45.0 or gpu_c >= 72.0 or gpu_z_c >= 80.0:
        if cur_state >= FAN_STATE_MAX and now < hold_until:
            return FAN_STATE_MAX, hold_until
        return FAN_STATE_BURST, max(hold_until, now + FAN_HOLD_SECS)
    if power_w >= 18.0 or gpu_c >= 60.0 or gpu_z_c >= 70.0:
        if cur_state >= FAN_STATE_BURST and now < hold_until:
            return cur_state, hold_until
        return FAN_STATE_WARM, max(hold_until, now + FAN_HOLD_SECS)
    if cur_state > FAN_STATE_IDLE and now < hold_until:
        return cur_state, hold_until
    return FAN_STATE_IDLE, 0.0


def apply_acpi_fans(
    acpi_fans: Sequence[tuple[pathlib.Path, int]],
    target: int,
    *,
    dry_run: bool = False,
) -> int:
    applied = 0
    for cur_path, max_st in acpi_fans:
        val = max(0, min(max_st, int(target)))
        if dry_run:
            applied = val
            continue
        try:
            cur_path.write_text(f"{val}\n", encoding="utf-8")
            applied = val
        except OSError:
            pass
    return applied


def discover_fans(sysfs_root: pathlib.Path = SYSFS_ROOT) -> list[pathlib.Path]:
    hwmon_root = sysfs_root / "class/hwmon"
    if not hwmon_root.exists():
        return []
    return [f for f in sorted(hwmon_root.glob("hwmon*/fan*_input")) if f.is_file()]


def read_fans(fan_paths: Sequence[pathlib.Path]) -> list[int]:
    vals: list[int] = []
    for p in fan_paths:
        try:
            vals.append(int(p.read_text(encoding="utf-8").strip()))
        except (OSError, ValueError):
            pass
    return vals


def read_meminfo_kb(proc_root: pathlib.Path = PROC_ROOT) -> tuple[int, int]:
    avail = swap_free = 0
    try:
        with (proc_root / "meminfo").open(encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    avail = int(line.split()[1])
                elif line.startswith("SwapFree:"):
                    swap_free = int(line.split()[1])
    except (OSError, ValueError):
        pass
    return avail, swap_free


def read_all(
    nvml: NvmlHandle,
    zone_defs: Sequence[tuple[str, str, str, pathlib.Path]],
    fan_paths: Sequence[pathlib.Path],
) -> tuple[float, float, float, float, bool, bool, dict[str, Any]]:
    zones: dict[str, float] = {}
    gpu_zone_vals: list[float] = []
    cpu_zone_vals: list[float] = []
    zone_vals_int: list[int | None] = []
    for zname, _ztype, acpi, zpath in zone_defs:
        try:
            raw = int(zpath.read_text(encoding="utf-8").strip())
            c = raw / 1000.0
            zones[zname] = c
            zone_vals_int.append(raw // 1000)
            if acpi in ("TGPU", "TUNC"):
                gpu_zone_vals.append(c)
            elif acpi in ("TS0E", "TS0P", "TS1E", "TS1P"):
                cpu_zone_vals.append(c)
            elif acpi != "TSOC":
                # Fallback for boards lacking TS* tags; never bucket aggregate TSOC (= max(CPU, TGPU)) into CPU.
                cpu_zone_vals.append(c)
        except (OSError, ValueError):
            zone_vals_int.append(None)
    if not zones:
        raise RuntimeError("no host thermal sensors")
    all_max = max(zones.values())
    gpu_z = max(gpu_zone_vals) if gpu_zone_vals else all_max
    cpu_z = max(cpu_zone_vals) if cpu_zone_vals else all_max
    temp, sm_mhz, power_w, reasons = nvml.query()
    sw_th = bool(reasons & NVML_REASON_SW_THERMAL)
    hw_th = bool(reasons & NVML_REASON_HW_THERMAL)
    sw_pwr = bool(reasons & NVML_REASON_SW_POWER_CAP)
    hw_slow = bool(reasons & NVML_REASON_HW_SLOWDOWN)
    extra: dict[str, Any] = dict(
        sm_mhz=sm_mhz,
        power_w=power_w,
        zones=zones,
        gpu_zone_max_c=round(gpu_z, 1),
        cpu_zone_max_c=round(cpu_z, 1),
        fan_rpm=read_fans(fan_paths),
        sw_thermal="Active" if sw_th else "Not Active",
        hw_thermal="Active" if hw_th else "Not Active",
        sw_power_cap="Active" if sw_pwr else "Not Active",
        hw_slowdown="Active" if hw_slow else "Not Active",
        _zone_ints=zone_vals_int,
    )
    return temp, gpu_z, cpu_z, all_max, sw_th, hw_th, extra


class ThermalCsvLogger:
    """1 Hz CSV thermal telemetry logger with 60 s fdatasync cadence (avoids 1 Hz NVMe flush storms)."""

    def __init__(
        self,
        zone_defs: Sequence[tuple[str, str, str, pathlib.Path]],
        *,
        thermal_dir: pathlib.Path = THERMAL_DIR,
        keep_days: int = THERMAL_KEEP_DAYS,
        fsync_secs: float = THERMAL_FSYNC_SECS,
        cpufreq_dir: pathlib.Path = CPUFREQ,
        proc_root: pathlib.Path = PROC_ROOT,
    ) -> None:
        self.host = socket.gethostname()
        self.zone_names = [zt for _, zt, _, _ in zone_defs]
        self.thermal_dir = thermal_dir
        self.keep_days = keep_days
        self.fsync_secs = fsync_secs
        self.cpufreq_dir = cpufreq_dir
        self.proc_root = proc_root
        self.day = ""
        self.fh: Any = None
        self.last_write = 0.0
        self.last_fsync = 0.0
        try:
            self.thermal_dir.mkdir(parents=True, exist_ok=True)
            self.enabled = True
        except OSError:
            self.enabled = False

    def close(self) -> None:
        if self.fh is not None:
            try:
                self.fh.flush()
                _FDATASYNC(self.fh.fileno())
            except OSError:
                pass
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None

    def _rotate_if_needed(self, now: float) -> None:
        today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%d")
        if today == self.day and self.fh is not None:
            return
        self.close()
        self.day = today
        out = self.thermal_dir / f"thermal-{self.host}-{today}.csv"
        need_hdr = not out.exists() or out.stat().st_size == 0
        self.fh = out.open("a", buffering=1, encoding="utf-8")
        if need_hdr:
            hdr = (
                "ts,gpu_temp_c,gpu_power_w,gpu_sm_mhz,sw_thermal,hw_thermal,"
                "sw_power_cap,hw_slowdown,cpu0_khz,mem_avail_kb,swap_free_kb"
            )
            for n in self.zone_names:
                hdr += f",zone_{n}"
            self.fh.write(hdr + "\n")
            self.fh.flush()
            _FDATASYNC(self.fh.fileno())
        cutoff = now - self.keep_days * 86400
        for p in self.thermal_dir.glob("thermal-*.csv"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass

    def maybe_write(self, now: float, temp: float | None, extra: dict[str, Any] | None) -> None:
        if not self.enabled or now - self.last_write < 0.95:
            return
        self.last_write = now
        try:
            self._rotate_if_needed(now)
            ts = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                cpu0 = (self.cpufreq_dir / "policy0/scaling_cur_freq").read_text(encoding="utf-8").strip()
            except OSError:
                cpu0 = ""
            mem_avail, swap_free = read_meminfo_kb(self.proc_root)
            if temp is not None and extra is not None:
                sw_t = extra["sw_thermal"].replace(" ", "")
                hw_t = extra["hw_thermal"].replace(" ", "")
                sw_p = extra["sw_power_cap"].replace(" ", "")
                hw_s = extra["hw_slowdown"].replace(" ", "")
                gpu_part = f"{int(round(temp))},{extra['power_w']:.2f},{extra['sm_mhz']},{sw_t},{hw_t},{sw_p},{hw_s}"
                zpart = "".join(f",{'' if v is None else v}" for v in extra.get("_zone_ints", []))
            else:
                gpu_part = ",,,,,,"
                zpart = "," * len(self.zone_names)
            self.fh.write(f"{ts},{gpu_part},{cpu0},{mem_avail},{swap_free}{zpart}\n")
            self.fh.flush()
            if now - self.last_fsync >= self.fsync_secs:
                _FDATASYNC(self.fh.fileno())
                self.last_fsync = now
        except OSError:
            pass


def read_dmi_product_name(
    path: pathlib.Path | None = None,
    *,
    sysfs_root: pathlib.Path = SYSFS_ROOT,
) -> str:
    target = path if path is not None else (sysfs_root / "class/dmi/id/product_name")
    try:
        return target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def detect_non_fe(
    acpi_fans: Sequence[Any],
    dmi_product: str | None = None,
    *,
    sysfs_root: pathlib.Path = SYSFS_ROOT,
) -> bool:
    """Detect non-FE GB10 partner boards (ASUS GX10 / Acer Veriton GN100) via DMI product_name.

    NVIDIA Founders Edition reports `NVIDIA_DGX_Spark` (contains `DGX_Spark`) and keeps
    strict VRM/thermal protection (`non_fe=False`). Falls back to `len(acpi_fans) == 0` only
    if DMI is unavailable.
    """
    prod = read_dmi_product_name(sysfs_root=sysfs_root) if dmi_product is None else dmi_product.strip()
    if prod:
        return "DGX_Spark" not in prod
    return len(acpi_fans) == 0


def run_self_test() -> int:
    """Run all built-in CPU-only state machine, boost, knee, fan, and DMI invariants."""
    ok = lambda g, gz, cz=75.0, sw=False, hw=False: (g, gz, cz, sw, hw, False)  # noqa: E731
    err = (0.0, 0.0, 0.0, False, False, True)
    # Decoupled: hot CPU (90 C TS0P) must not throttle GPU when GPU=74 C & TGPU=82 C.
    assert (cpu_need(ok(74, 82.0, 90.0)), gpu_need(ok(74, 82.0, 90.0))) == ("caps", "stock")
    # Hot TGPU (88 C) steps GPU to warm while cool CPU stays stock.
    assert (cpu_need(ok(74, 88.0, 78.0)), gpu_need(ok(74, 88.0, 78.0))) == ("stock", "warm")
    assert gpu_need(ok(79.9, 87.9, 87.9)) == "stock"
    assert gpu_need(ok(80.0, 80.0)) == "warm"
    assert gpu_need(ok(82.0, 80.0)) == "caps"
    assert gpu_need(ok(84.0, 80.0)) == "hot"
    assert gpu_need(ok(85.5, 80.0)) == "emerg"
    assert gpu_need(ok(70.0, 91.0)) == "caps"
    assert gpu_need(ok(70.0, 93.5)) == "hot"
    assert gpu_need(ok(70.0, 95.5)) == "emerg"
    assert cpu_need(ok(60.0, 60.0, 89.9)) == "stock"
    assert cpu_need(ok(60.0, 60.0, 90.0)) == "caps"
    assert cpu_need(ok(60.0, 60.0, 93.0)) == "hot"
    assert cpu_need(ok(60.0, 60.0, 96.0)) == "emerg"
    # sw_th alone does not force a caps lock (NVML PID handles sw_th).
    assert gpu_need(ok(60, 70, 70, sw=True)) == "stock"
    assert gpu_need(ok(60, 70, 70, hw=True)) == "hot"
    assert (cpu_need(err), gpu_need(err)) == ("caps", "caps")
    l22 = make_gpu_ladder(2200, 2200)
    l24 = make_gpu_ladder(2400, 2520)
    assert l22["stock"] == 2200 and l22["stock"] > l22["warm"] > l22["caps"] > l22["hot"] > l22["emerg"]
    assert l24["boost"] == 2520 and l24["stock"] == 2400 and l24["warm"] == 2200 and l24["warm"] > l24["caps"] > l24["hot"] > l24["emerg"]
    # Graduated 1-step-at-a-time down-ladder (3x warm + 1x caps -> warm, not caps).
    lvl, cs, fs, ds = "stock", None, None, 0
    for _ in range(3):
        lvl, cs, fs, ds = step(GPU_ORDER, lvl, "warm", False, cs, 0.0, 8.0, False, fs, ds, DOWN_DEBOUNCE_TICKS_GPU)
        assert lvl == "stock"
    lvl, cs, fs, ds = step(GPU_ORDER, lvl, "caps", False, cs, 0.0, 8.0, False, fs, ds, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl == "warm" and ds == 0
    # Sustained caps from warm takes 4 ticks -> caps.
    for _ in range(3):
        lvl, cs, fs, ds = step(GPU_ORDER, lvl, "caps", False, cs, 0.0, 8.0, False, fs, ds, DOWN_DEBOUNCE_TICKS_GPU)
        assert lvl == "warm"
    lvl, cs, fs, ds = step(GPU_ORDER, lvl, "caps", False, cs, 0.0, 8.0, False, fs, ds, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl == "caps" and ds == 0
    # Hot from caps requires 2 ticks; emerg debounces at 2 ticks in generic step().
    lvl_h1, _, _, ds_h1 = step(GPU_ORDER, "caps", "hot", False, None, 0.0, 10.0, False, None, 0, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl_h1 == "caps" and ds_h1 == 1
    lvl_h2, _, _, ds_h2 = step(GPU_ORDER, "caps", "hot", False, None, 0.0, 10.0, False, None, ds_h1, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl_h2 == "hot" and ds_h2 == 0
    lvl_e1, _, _, ds_e1 = step(GPU_ORDER, "stock", "emerg", False, None, 0.0, 15.0, False, None, 0, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl_e1 == "stock" and ds_e1 == 1
    lvl_e2, _, _, ds_e2 = step(GPU_ORDER, "stock", "emerg", False, None, 0.0, 15.0, False, None, ds_e1, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl_e2 == "emerg" and ds_e2 == 0
    # Active-band boost never arms at idle (< 22 W), arms after 2 steady decode ticks (22..56 W),
    # and drops in 1 tick on idle (< 20 W) or prefill (>= 60 W).
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = "stock", None, None, 0, 0, 0
    for _ in range(5):
        g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11(g_lvl, ok(55, 60), 14.0, 14.0, g_cs, g_fs, 1.0, g_ds, g_bs, g_pf, True)
        assert g_lvl == "stock" and g_bs == 0
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("stock", ok(68, 74), 42.0, 40.0, None, None, 2.0, 0, 0, 0, True)
    assert g_lvl == "stock" and g_bs == 1
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11(g_lvl, ok(69, 75), 43.0, 42.0, g_cs, g_fs, 2.5, g_ds, g_bs, g_pf, True)
    assert g_lvl == "boost"
    g_lvl2, *_ = gpu_step_v11("boost", ok(62, 66), 15.0, 43.0, None, None, 3.0, 0, 0, 0, True)
    assert g_lvl2 == "stock"
    g_lvl3, *_ = gpu_step_v11("boost", ok(70, 76), 65.0, 43.0, None, None, 3.0, 0, 0, 0, True)
    assert g_lvl3 == "stock"
    # Proactive heavy-prefill knee (>= 68 W & GPU >= 79 C) -> warm in 2 ticks.
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("stock", ok(79.0, 86.0), 75.0, 72.0, None, None, 4.0, 0, 0, 0, True)
    assert g_lvl == "stock" and g_pf == 1
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11(g_lvl, ok(79.5, 87.0), 76.0, 75.0, g_cs, g_fs, 4.5, g_ds, g_bs, g_pf, True)
    assert g_lvl == "warm"
    # Fast decode-transition recovery (warm -> stock in 3.0 s at < 54 W & <= 75/83 C).
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("warm", ok(74.0, 81.0), 42.0, 44.0, None, None, 10.0, 0, 0, 0, True)
    assert g_lvl == "warm" and g_cs == 10.0
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("warm", ok(74.0, 81.0), 42.0, 42.0, g_cs, g_fs, 13.0, 0, 0, 0, True)
    assert g_lvl == "stock"
    # Fast emerg -> hot step-up (5.0 s at <= 76 C / 84 C).
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("emerg", ok(74.0, 80.0), 38.0, 38.0, None, None, 20.0, 0, 0, 0, True)
    assert g_lvl == "emerg" and g_fs == 20.0
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("emerg", ok(74.0, 80.0), 38.0, 38.0, g_cs, g_fs, 25.0, 0, 0, 0, True)
    assert g_lvl == "hot"
    # Feedforward acpi_fan pre-spin & hold.
    st, hu = compute_fan_target(55.0, 62.0, 70.0, 0, 0.0, 10.0)
    assert st == FAN_STATE_BURST and hu == 40.0
    st2, _ = compute_fan_target(12.0, 55.0, 60.0, st, hu, 20.0)
    assert st2 == FAN_STATE_BURST
    st3, _ = compute_fan_target(12.0, 55.0, 60.0, st, hu, 41.0)
    assert st3 == FAN_STATE_IDLE
    assert step(GPU_ORDER, "warm", "stock", gpu_cool("warm", ok(76, 84)), None, 0, RECOVER_SECS_GPU["warm"], False, None, 0, DOWN_DEBOUNCE_TICKS_GPU) == ("warm", 0, None, 0)
    assert step(GPU_ORDER, "warm", "stock", gpu_cool("warm", ok(76, 84)), 0, 6.0, RECOVER_SECS_GPU["warm"], False, None, 0, DOWN_DEBOUNCE_TICKS_GPU) == ("stock", None, None, 0)
    cool_r = ok(71, 80, 80)
    assert gpu_fast_cool(cool_r) and cpu_fast_cool(cool_r)
    lvl, cs, fs, ds = step(GPU_ORDER, "hot", "stock", gpu_cool("hot", cool_r), None, 0.0, RECOVER_SECS_GPU["hot"], True, None, 0, DOWN_DEBOUNCE_TICKS_GPU)
    assert lvl == "hot"
    lvl, cs, fs, ds = step(GPU_ORDER, "hot", "stock", gpu_cool("hot", cool_r), cs, 5.0, RECOVER_SECS_GPU["hot"], True, fs, ds, DOWN_DEBOUNCE_TICKS_GPU)
    assert (lvl, cs, fs, ds) == ("stock", None, None, 0)
    assert cpu_stock_khz(2808000) == 2600000 and cpu_stock_khz(3900000) == 3600000
    assert cpu_stock_khz(2808000, cpu_turbo=True) == 2808000 and cpu_stock_khz(3900000, cpu_turbo=True) == 3900000
    # Non-FE partner boards keep >= 2200 MHz ('warm') floor at 86 C unless hw_thermal active;
    # Founders Edition preserves strict 85.5 C -> 'emerg' protection.
    assert gpu_need(ok(86.0, 91.5), non_fe=True) == "warm"
    assert gpu_need(ok(86.0, 91.5), non_fe=False) == "emerg"
    assert gpu_need(ok(86.0, 91.5, hw=True), non_fe=True) == "hot"
    assert gpu_need(ok(90.5, 91.5, hw=True), non_fe=True) == "emerg"
    g_nfe, *_ = gpu_step_v11("warm", ok(86.0, 91.5), 65.0, 65.0, None, None, 10.0, 0, 0, 0, True, non_fe=True)
    assert g_nfe == "warm"
    assert THERMAL_FSYNC_SECS >= 30.0
    # DMI product_name non-FE check (FE 'NVIDIA_DGX_Spark' always protected).
    assert detect_non_fe([], dmi_product="NVIDIA_DGX_Spark") is False
    assert detect_non_fe([], dmi_product="GX10") is True
    assert detect_non_fe([], dmi_product="Acer Veriton GN100") is True
    assert detect_non_fe([], dmi_product="") is True
    assert detect_non_fe([(pathlib.Path("/fake"), 100)], dmi_product="") is False
    # Proactive knee fires even when need == 'caps', while short bursts stay stock below 79 C / 87.5 C.
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("stock", ok(79.0, 91.5), 70.0, 62.0, None, None, 30.0, 0, 0, 0, True, non_fe=False)
    assert g_lvl == "stock" and g_pf == 1
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11(g_lvl, ok(79.5, 92.0), 70.0, 70.0, g_cs, g_fs, 30.5, g_ds, g_bs, g_pf, True, non_fe=False)
    assert g_lvl == "warm"
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("stock", ok(75.0, 82.0), 66.0, 66.0, None, None, 31.0, 0, 0, 0, True, non_fe=True)
    assert g_lvl == "stock" and g_pf == 0
    # caps -> warm un-trap at < 58 W, <= 79 C GPU, <= 89 C TGPU after 3.0 s (hw_th=False).
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("caps", ok(79.0, 89.0), 51.0, 51.0, None, None, 40.0, 0, 0, 0, True, non_fe=False)
    assert g_lvl == "caps" and g_cs == 40.0
    g_lvl, g_cs, g_fs, g_ds, g_bs, g_pf = gpu_step_v11("caps", ok(79.0, 89.0), 51.0, 51.0, g_cs, g_fs, 43.0, g_ds, g_bs, g_pf, True, non_fe=False)
    assert g_lvl == "warm"
    g_no, _g_no_cs, *_ = gpu_step_v11("caps", ok(79.0, 89.0, hw=True), 51.0, 51.0, 40.0, None, 43.0, 0, 0, 0, True, non_fe=False)
    assert g_no == "caps"
    g_no2, g_no2_cs, *_ = gpu_step_v11("caps", ok(79.0, 90.0), 51.0, 51.0, 40.0, None, 43.0, 0, 0, 0, True, non_fe=False)
    assert g_no2 == "caps" and g_no2_cs is None
    # 100% fan burst at >= 58 W / >= 76 C GPU / >= 85 C TGPU with 45 s hold.
    stm, hum = compute_fan_target(62.0, 74.0, 82.0, 0, 0.0, 100.0)
    assert stm == FAN_STATE_MAX and hum == 145.0
    stm2, _ = compute_fan_target(48.0, 73.0, 81.0, stm, hum, 120.0)
    assert stm2 == FAN_STATE_MAX
    # Fast decode-transition recovery (warm -> stock in 3.0 s at < 54 W & <= 75/83 C).
    g_w1, g_wcs, *_ = gpu_step_v11("warm", ok(74.0, 82.0), 32.0, 44.0, None, None, 50.0, 0, 0, 0, True, non_fe=False)
    assert g_w1 == "warm" and g_wcs == 50.0
    g_w2, *_ = gpu_step_v11("warm", ok(74.0, 82.0), 32.0, 32.0, g_wcs, None, 53.0, 0, 0, 0, True, non_fe=False)
    assert g_w2 == "stock"
    # Single 0.5 s 86 C/89 C transient spike from stock -> immediate warm (ds=1);
    # second consecutive 86 C tick OR single >= 88 C/96 C/hw_th tick -> instant emerg.
    g_t1, _, _, g_tds, _, _ = gpu_step_v11("stock", ok(86.0, 89.4), 56.0, 49.0, None, None, 60.0, 0, 0, 0, True, non_fe=False)
    assert g_t1 == "warm" and g_tds == 1
    g_t2, _, _, g_tds2, _, _ = gpu_step_v11(g_t1, ok(86.0, 91.0), 60.0, 56.0, None, None, 60.5, g_tds, 0, 0, True, non_fe=False)
    assert g_t2 == "emerg" and g_tds2 == 0
    g_thard, *_ = gpu_step_v11("stock", ok(88.0, 92.0), 65.0, 50.0, None, None, 61.0, 0, 0, 0, True, non_fe=False)
    assert g_thard == "emerg"
    # Oscillating power around PROACTIVE_PREFILL_W under hot/hw_th must never reset down_streak.
    osc_lvl, osc_cs, osc_fs, osc_ds, osc_bs, osc_pf = "stock", None, None, 0, 0, 0
    for tick, pw in enumerate((69.0, 66.0, 69.0, 66.0)):
        osc_lvl, osc_cs, osc_fs, osc_ds, osc_bs, osc_pf = gpu_step_v11(
            osc_lvl,
            ok(84.5, 94.0, hw=True),
            pw,
            67.0,
            osc_cs,
            osc_fs,
            70.0 + 0.5 * tick,
            osc_ds,
            osc_bs,
            osc_pf,
            True,
            non_fe=False,
        )
    assert osc_lvl == "warm", f"oscillating power trapped FE at {osc_lvl}"
    print("74 decoupled CPU/GPU, active-band boost, FE knee/100%-fan/untrap/oscillation, non-FE DMI/2200MHz floor, and CSV fsync invariants passed")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="spark-clock-control",
        description="Zero-spawn ctypes NVML thermal & dI/dt power-transient clock governor for GB10 / DGX Spark.",
    )
    ap.add_argument("--self-test", action="store_true", help="Run built-in CPU-only state-machine self-tests and exit")
    ap.add_argument("--ceiling", type=int, default=None, help="GPU stock ceiling MHz (1800..2500; default 2400)")
    ap.add_argument("--boost-mhz", type=int, default=None, help="Active-band steady decode boost MHz (ceiling..2600; default 2520, set =ceiling to disable)")
    ap.add_argument("--cpu-turbo", action="store_true", help="Opt-in Grace CPU turbo lift (X925 3.90 GHz / A725 2.81 GHz)")
    ap.add_argument("--gpu-index", type=int, default=0, help="NVML GPU device index (default 0)")
    ap.add_argument("--state-dir", type=pathlib.Path, default=None, help="Override JSONL/status state directory")
    ap.add_argument("--thermal-dir", type=pathlib.Path, default=None, help="Override 1 Hz CSV telemetry directory")
    ap.add_argument("--dry-run", action="store_true", help="Observe telemetry and state transitions without writing clocks/fans")
    ap.add_argument("--once", action="store_true", help="Run a single poll iteration and exit cleanly")
    ap.add_argument("--reset-clocks-on-exit", action="store_true", help="Reset GPU locked clocks on graceful SIGTERM/SIGINT shutdown")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    a = build_arg_parser().parse_args(argv)
    if a.self_test:
        return run_self_test()

    state_dir = a.state_dir or R
    thermal_dir = a.thermal_dir or THERMAL_DIR
    ceiling_mhz = resolve_ceiling_mhz(a.ceiling)
    boost_mhz = resolve_boost_mhz(a.boost_mhz, ceiling_mhz)
    boost_enabled = boost_mhz > ceiling_mhz
    cpu_turbo = resolve_cpu_turbo(a.cpu_turbo)
    gpu_ladder = make_gpu_ladder(ceiling_mhz, boost_mhz)

    set_process_comm("spark-clock")
    state_dir.mkdir(parents=True, exist_ok=True)
    zone_defs = discover_zones(SYSFS_ROOT)
    fan_paths = discover_fans(SYSFS_ROOT)
    acpi_fans = discover_acpi_fans(SYSFS_ROOT)
    dmi_product = read_dmi_product_name(sysfs_root=SYSFS_ROOT)
    non_fe = detect_non_fe(acpi_fans, dmi_product=dmi_product, sysfs_root=SYSFS_ROOT)
    nvml = NvmlHandle(gpu_index=a.gpu_index, dry_run=a.dry_run)
    csv_log = ThermalCsvLogger(zone_defs, thermal_dir=thermal_dir, cpufreq_dir=CPUFREQ, proc_root=PROC_ROOT)

    stop_requested = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    now = time.monotonic()
    try:
        g0, gz0, cz0, _am0, sw0, hw0, _ = read_all(nvml, zone_defs, fan_paths)
        init_r = (g0, gz0, cz0, sw0, hw0, False)
        cpu = "stock" if cpu_need(init_r) == "stock" and cz0 < 85.0 else max(cpu_need(init_r), "caps", key=CPU_ORDER.index)
        gpu = "stock" if gpu_need(init_r, non_fe=non_fe) == "stock" and g0 < 76.0 and gz0 < 84.0 else max(gpu_need(init_r, non_fe=non_fe), "caps", key=GPU_ORDER.index)
    except Exception:
        cpu, gpu = "caps", "caps"
    cpu_since = now if cpu != "stock" else None
    gpu_since = now if gpu != "stock" else None
    cpu_fast_since = None
    gpu_fast_since = None
    cpu_down_streak = 0
    gpu_down_streak = 0
    gpu_boost_streak = 0
    gpu_prefill_streak = 0
    prev_power_w: float | None = None
    hw_th_streak = 0
    acpi_fan_state = 0
    acpi_fan_hold_until = 0.0
    seq = 0

    try:
        apply_cpu(cpu, cpu_turbo=cpu_turbo, cpufreq_dir=CPUFREQ, dry_run=a.dry_run)
    except Exception as exc:
        print(f"warn: startup apply_cpu failed: {exc!r}", file=sys.stderr, flush=True)
    try:
        nvml.set_gpu_cap(gpu_ladder[gpu])
    except Exception as exc:
        print(f"warn: startup set_gpu_cap failed: {exc!r}", file=sys.stderr, flush=True)

    print(
        f'spark-clock-control (NVML active-band boost={boost_mhz if boost_enabled else "off"} '
        f'dmi="{dmi_product or "unknown"}" non_fe={non_fe} cpu_turbo={cpu_turbo} '
        f'dry_run={a.dry_run} csv_fsync={THERMAL_FSYNC_SECS:.0f}s) start: '
        f"cpu={cpu} gpu={gpu} ({gpu_ladder[gpu]} MHz, ceiling={ceiling_mhz}) "
        f"fans={len(fan_paths)} acpi_fans={len(acpi_fans)} poll={POLL_SECS}s",
        flush=True,
    )

    log = (state_dir / "clock-control-v3.jsonl").open("a", buffering=1, encoding="utf-8")
    last_log_fsync = now
    try:
        while not stop_requested:
            start = time.monotonic()
            wall = time.time()
            x: dict[str, Any] = {"time": wall, "seq": seq}
            seq += 1
            g_val = None
            extra_raw = None
            cur_power_w = 0.0
            try:
                g, gz, cz, am, sw_th, hw_th, extra = read_all(nvml, zone_defs, fan_paths)
                g_val = g
                extra_raw = extra
                cur_power_w = float(extra.get("power_w", 0.0))
                hw_th_streak = (hw_th_streak + 1) if hw_th else 0
                eff_hw_th = hw_th_streak >= HW_TH_DEBOUNCE_TICKS
                r = (g, gz, cz, sw_th, eff_hw_th, False)
                extra_pub = {k: v for k, v in extra.items() if not k.startswith("_")}
                x.update(temp=g, zone_max_c=round(am, 1), thermal=(sw_th or hw_th), **extra_pub)
                if acpi_fans:
                    tgt_fan, acpi_fan_hold_until = compute_fan_target(
                        cur_power_w, g, gz, acpi_fan_state, acpi_fan_hold_until, start
                    )
                    if tgt_fan != acpi_fan_state:
                        acpi_fan_state = apply_acpi_fans(acpi_fans, tgt_fan, dry_run=a.dry_run)
                x["acpi_fan_state"] = acpi_fan_state
            except Exception as e:
                hw_th_streak = 0
                r = (0.0, 0.0, 0.0, False, False, True)
                x["error"] = repr(e)

            changed = False
            for side in ("cpu", "gpu"):
                if side == "cpu":
                    cur, since, fsince, dstreak, order = cpu, cpu_since, cpu_fast_since, cpu_down_streak, CPU_ORDER
                    need = cpu_need(r)
                    cool = cur != "stock" and cpu_cool(cur, r)
                    fcool = cur != "stock" and cpu_fast_cool(r)
                    rec_s = RECOVER_SECS_CPU
                    dmap = DOWN_DEBOUNCE_TICKS_CPU
                    new, since, fsince, dstreak = step(order, cur, need, cool, since, start, rec_s, fcool, fsince, dstreak, dmap)
                else:
                    cur = gpu
                    new, since, fsince, dstreak, gpu_boost_streak, gpu_prefill_streak = gpu_step_v11(
                        gpu,
                        r,
                        cur_power_w,
                        prev_power_w,
                        gpu_since,
                        gpu_fast_since,
                        start,
                        gpu_down_streak,
                        gpu_boost_streak,
                        gpu_prefill_streak,
                        boost_enabled,
                        non_fe=non_fe,
                    )
                if new != cur:
                    try:
                        if side == "cpu":
                            apply_cpu(new, cpu_turbo=cpu_turbo, cpufreq_dir=CPUFREQ, dry_run=a.dry_run)
                        else:
                            nvml.set_gpu_cap(gpu_ladder[new])
                        print(
                            f'{side} {cur} -> {new}: gpu {x.get("temp")} C '
                            f'gpu_z {x.get("gpu_zone_max_c")} C cpu_z {x.get("cpu_zone_max_c")} C '
                            f'pwr {cur_power_w:.1f} W error {x.get("error")}',
                            flush=True,
                        )
                        x[f"{side}_change"] = f"{cur}->{new}"
                        cur = new
                        changed = True
                        atomic(state_dir / "last-change.json", x, do_fsync=True)
                    except Exception as e:
                        x[f"{side}_apply_error"] = repr(e)
                if side == "cpu":
                    cpu, cpu_since, cpu_fast_since, cpu_down_streak = cur, since, fsince, dstreak
                else:
                    gpu, gpu_since, gpu_fast_since, gpu_down_streak = cur, since, fsince, dstreak
            prev_power_w = None if r[5] else cur_power_w

            x["cpu_level"], x["gpu_level"] = cpu, gpu
            x["gpu_cap_mhz"] = gpu_ladder[gpu]
            x["cap_mhz"] = gpu_ladder[gpu]
            x["ceiling_mhz"] = ceiling_mhz
            x["boost_mhz"] = boost_mhz if boost_enabled else ceiling_mhz
            x["non_fe"] = non_fe
            x["cpu_turbo"] = cpu_turbo
            x["cpu_max_khz"] = read_cpu_max_khz(CPUFREQ)
            atomic(state_dir / "clock-status.json", x, do_fsync=False)
            log.write(json.dumps(x) + "\n")
            if changed or (start - last_log_fsync >= THERMAL_FSYNC_SECS):
                log.flush()
                os.fsync(log.fileno())
                last_log_fsync = start
            csv_log.maybe_write(wall, g_val, extra_raw)

            if log.tell() > 16 * 1024 * 1024:
                log.close()
                for i in range(3, 0, -1):
                    src = state_dir / ("clock-control-v3.jsonl" + (f".{i - 1}" if i > 1 else ""))
                    if src.exists():
                        src.replace(state_dir / f"clock-control-v3.jsonl.{i}")
                log = (state_dir / "clock-control-v3.jsonl").open("a", buffering=1, encoding="utf-8")

            if a.once or stop_requested:
                break
            time.sleep(max(0.05, POLL_SECS - (time.monotonic() - start)))
    finally:
        try:
            log.flush()
            os.fsync(log.fileno())
        except OSError:
            pass
        try:
            log.close()
        except OSError:
            pass
        csv_log.close()
        if a.reset_clocks_on_exit and not a.dry_run:
            try:
                nvml.set_gpu_cap(None)
            except Exception:
                pass
        nvml.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

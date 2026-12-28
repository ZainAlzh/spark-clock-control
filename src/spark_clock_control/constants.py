"""Thermal thresholds, clock ladders, NVML throttle masks, and config resolvers."""
from __future__ import annotations

import os
import pathlib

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


GPU_MHZ = make_gpu_ladder(2400)

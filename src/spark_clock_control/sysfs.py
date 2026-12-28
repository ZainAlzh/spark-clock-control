"""Sysfs / procfs sensor discovery, cpufreq, ACPI fan control, DMI detection, and atomic JSON writes."""
from __future__ import annotations

import json
import os
import pathlib
from typing import Any, Sequence

from .constants import (
    CPU_KHZ,
    CPUFREQ,
    NVML_REASON_HW_SLOWDOWN,
    NVML_REASON_HW_THERMAL,
    NVML_REASON_SW_POWER_CAP,
    NVML_REASON_SW_THERMAL,
    PROC_ROOT,
    SYSFS_ROOT,
)
from .nvml import NvmlHandle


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

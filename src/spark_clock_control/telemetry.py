"""Daily-rotating 1 Hz CSV thermal telemetry logger with batched fdatasync cadence."""
from __future__ import annotations

import datetime
import pathlib
import socket
from typing import Any, Sequence

from .constants import (
    _FDATASYNC,
    CPUFREQ,
    PROC_ROOT,
    THERMAL_DIR,
    THERMAL_FSYNC_SECS,
    THERMAL_KEEP_DAYS,
)
from .sysfs import read_meminfo_kb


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

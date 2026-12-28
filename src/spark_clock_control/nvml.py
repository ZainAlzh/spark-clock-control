"""Zero-spawn ctypes NVML client with explicit ABI signatures and Linux process comm helper."""
from __future__ import annotations

import ctypes
import subprocess
import sys
from typing import Any

from .constants import GPU_MIN_LOCK_MHZ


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

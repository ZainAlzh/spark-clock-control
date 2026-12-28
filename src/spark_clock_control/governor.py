"""spark-clock-control: Zero-spawn ctypes NVML thermal & dI/dt power-transient governor.

Public facade & CLI loop re-exporting all primitives from focused submodules
(`constants`, `nvml`, `sysfs`, `policy`, `telemetry`, `selftest`).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import signal
import sys
import time
from typing import Any, Sequence

from .constants import (
    _FDATASYNC,
    BOOST_ENTER_GPU_C,
    BOOST_ENTER_TICKS,
    BOOST_ENTER_ZONE_C,
    BOOST_EXIT_GPU_C,
    BOOST_EXIT_IDLE_W,
    BOOST_EXIT_PREFILL_W,
    BOOST_EXIT_ZONE_C,
    BOOST_FILE,
    BOOST_MAX_DP_W,
    BOOST_MAX_POWER_W,
    BOOST_MIN_POWER_W,
    CAPS_RECOVER_GPU_C,
    CAPS_RECOVER_MAX_W,
    CAPS_RECOVER_SECS,
    CAPS_RECOVER_ZONE_C,
    CEILING_FILE,
    CPU_KHZ,
    CPU_ORDER,
    CPU_TRIG,
    CPU_TURBO_FILE,
    CPUFREQ,
    DOWN_DEBOUNCE_TICKS_CPU,
    DOWN_DEBOUNCE_TICKS_GPU,
    EMERG_HARD_GPU_C,
    EMERG_HARD_ZONE_C,
    EMERG_STEPUP_GPU_C,
    EMERG_STEPUP_SECS,
    EMERG_STEPUP_ZONE_C,
    FAN_HOLD_SECS,
    FAN_MAX_HOLD_SECS,
    FAN_STATE_BURST,
    FAN_STATE_IDLE,
    FAN_STATE_MAX,
    FAN_STATE_WARM,
    FAST_RECOVER_GPU_C,
    FAST_RECOVER_SECS,
    FAST_RECOVER_ZONE_C,
    GPU_MHZ,
    GPU_MIN_LOCK_MHZ,
    GPU_ORDER,
    GPU_TRIG,
    GPU_ZONE_TRIG,
    HW_TH_DEBOUNCE_TICKS,
    NVML_REASON_HW_SLOWDOWN,
    NVML_REASON_HW_THERMAL,
    NVML_REASON_SW_POWER_CAP,
    NVML_REASON_SW_THERMAL,
    POLL_SECS,
    PROACTIVE_PREFILL_GPU_C,
    PROACTIVE_PREFILL_TICKS,
    PROACTIVE_PREFILL_W,
    PROACTIVE_PREFILL_ZONE_C,
    PROC_ROOT,
    R,
    RECOVER_MARGIN_CPU,
    RECOVER_MARGIN_GPU,
    RECOVER_SECS_CPU,
    RECOVER_SECS_GPU,
    SYSFS_ROOT,
    THERMAL_DIR,
    THERMAL_FSYNC_SECS,
    THERMAL_KEEP_DAYS,
    WARM_DECODE_RECOVER_GPU_C,
    WARM_DECODE_RECOVER_MAX_W,
    WARM_DECODE_RECOVER_SECS,
    WARM_DECODE_RECOVER_ZONE_C,
    make_gpu_ladder,
    resolve_boost_mhz,
    resolve_ceiling_mhz,
    resolve_cpu_turbo,
)
from .nvml import NvmlHandle, _configure_nvml_signatures, set_process_comm
from .policy import (
    compute_fan_target,
    cpu_cool,
    cpu_fast_cool,
    cpu_need,
    gpu_boost_enter_ok,
    gpu_boost_must_exit,
    gpu_cool,
    gpu_fast_cool,
    gpu_need,
    gpu_step_v11,
    step,
)
from .selftest import run_self_test
from .sysfs import (
    apply_acpi_fans,
    apply_cpu,
    atomic,
    cpu_stock_khz,
    detect_non_fe,
    discover_acpi_fans,
    discover_fans,
    discover_zones,
    read_all,
    read_cpu_max_khz,
    read_dmi_product_name,
    read_fans,
    read_meminfo_kb,
)
from .telemetry import ThermalCsvLogger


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

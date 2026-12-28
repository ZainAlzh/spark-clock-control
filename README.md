# spark-clock-control

A zero-dependency, zero-spawn `ctypes` NVML thermal and `dI/dt` power-transient clock governor for heterogeneous NVIDIA GB10 / DGX Spark clusters (Founders Edition and partner boards), paired with a stock-sysfs Grace ARMv9 X925 cpuidle and IRQ isolation helper. Companion to [`Cohorra/cohorra-ds41-fast`](https://github.com/Cohorra/cohorra-ds41-fast) and [`Cohorra/dgx-spark-networking`](https://github.com/Cohorra/dgx-spark-networking) ([github.com/ZainAlzh](https://github.com/ZainAlzh)).

[![CI](https://github.com/ZainAlzh/spark-clock-control/actions/workflows/ci.yml/badge.svg)](https://github.com/ZainAlzh/spark-clock-control/actions/workflows/ci.yml)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/clock-governor-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="assets/clock-governor-light.png">
  <img alt="Decoupled 6-rung GPU and 4-rung CPU thermal clock governor plus Grace X925 IRQ isolation architecture" src="assets/clock-governor-dark.png" width="100%">
</picture>

## Why I built this

Running sustained 24/7 TP=4 LLM inference across a desk-side cluster of NVIDIA GB10 units (both Founders Edition DGX Sparks and partner boxes like ASUS Ascent GX10 and Acer Veriton GN100) exposes two opposing failure modes:

1. **Idle-to-prefill `dI/dt` transients and thermal slams on Founders Edition units:** Leaving a GPU unlocked or boosting at idle amplifies the instant current step when a long-context prefill arrives, while naive reactive throttling waits until `hw_thermal` hits and slams clocks down to emergency floors for 15+ seconds.
2. **Unnecessary clock penalties on partner boards and polling jitter on Grace X925 cores:** Partner boards without ACPI fan exposure do not need aggressive 1350 MHz emergency clamps unless NVML `hw_thermal` actually fires, and ConnectX-7 / NVIDIA interrupts landing on the 10 Grace X925 cores (plus 42 us cpuidle LPI-1 wakes) add microsecond tail latency to RoCEv2 collectives.

`spark-clock-control` replaces `nvidia-smi` polling scripts with direct `ctypes` calls into `libnvidia-ml.so.1` at 2 Hz (`0` subprocess forks in steady state), separates CPU and GPU thermal ladders completely, and ships a boot-time stock-sysfs X925 isolation script requiring zero kernel or driver patches.

## Architecture

- **Decoupled CPU and GPU ladders (`src/spark_clock_control/governor.py`):**
  - **6-rung GPU ladder:** `boost` (`2520 MHz`, opt-out via `--boost-mhz`) -> `stock` (`2400 MHz`) -> `warm` (`2200 MHz` `V^2*f` knee) -> `caps` (`2000 MHz`) -> `hot` (`1750 MHz`) -> `emerg` (`1350 MHz`).
  - **Active-band steady-decode boost:** Enters `boost` only after 2 consecutive steady ticks (`22..56 W`, `|dP| <= 15 W`, GPU `<= 75 C`, TGPU `<= 83 C`, no thermal flags) and exits in 1 tick (`0.0 s`) back to `stock` when idle (`< 20 W`, re-arming the FE `dI/dt` shield) or when heavy prefill starts (`>= 60 W`).
  - **Proactive prefill knee & 0.5 s transient shield:** Steps `stock -> warm` (`2200 MHz`, shedding ~18-20 W) after 1.0 s of sustained heavy prefill (`>= 68 W` and GPU `>= 79 C` or TGPU `>= 87.5 C`), and shields single-tick 85.5-87.9 C spikes into `warm` while keeping `>= 88 C` / `>= 96 C` TGPU / `hw_thermal` instant `emerg`.
  - **Fast recovery & un-trapping:** Un-traps `caps -> warm` in 3.0 s (`< 58 W`, `<= 79 C` / `89 C`), recovers `warm -> stock` in 3.0 s (`< 54 W`, `<= 75 C` / `83 C`), and steps `emerg -> hot` in 5.0 s (`<= 76 C` / `84 C`).
  - **4-rung decoupled CPU ladder:** `stock` (`3.60 GHz` X925 / `2.60 GHz` A725; opt-in `--cpu-turbo` lifts to `3.90 / 2.81 GHz`), `caps` (`2.60 GHz` at `90 C`), `hot` (`2.00 GHz` at `93 C`), `emerg` (`1.50 GHz` at `96 C`), explicitly excluding aggregate `TSOC` (`max(CPU, TGPU)`) from CPU triggers.
  - **DMI board auto-detection:** Recognizes Founders Edition (`NVIDIA_DGX_Spark`) vs non-FE partner boards (`GX10`, `Acer Veriton GN100`), keeping a `>= 2200 MHz` floor on partner boards unless NVML `hw_thermal` is actually active.
  - **Feedforward ACPI fan floor & 60 s CSV `fdatasync`:** Pre-spins ACPI fans (`0% -> 50% -> 80% -> 100%`, 45 s max hold) on power spikes before die hotspots climb, and logs 1 Hz CSV telemetry (14-day retention) with a 60 s `fdatasync` cadence to eliminate 1 Hz NVMe flush storms.
- **Grace ARMv9 X925 isolation (`scripts/spark-x925-isolate.sh`):** Disables cpuidle LPI-1 (`state1`) on the 10 X925 cores (`5-9, 15-19`), spreads `mlx5_comp*`/`mlx5_async*` ConnectX-7 IRQs and any X925-overlapping `nvidia` IRQs onto the 10 A725 cores (`0-4, 10-14`), restores writable `nvme0q*` IRQs to 1:1 queues, and supports `--dry-run`, `--status`, and `--revert`.

## Quickstart

Install and run the CPU-only test suite on Linux or macOS (zero GPU or NVML library required):

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
spark-clock-control --self-test
pytest -v
```

Run on a GB10 / DGX Spark host (use `--dry-run --once` first to inspect live telemetry safely):

```sh
sudo spark-clock-control --dry-run --once
sudo scripts/spark-x925-isolate.sh --dry-run
```

Systemd unit templates are provided in `systemd/spark-clock-control.service` and `systemd/spark-x925-isolate.service`.

## License

Dual-licensed under [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.

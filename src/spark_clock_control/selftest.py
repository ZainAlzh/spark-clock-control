"""Built-in CPU-only self-test verifying all 74 thermal, boost, knee, fan, and DMI invariants."""
from __future__ import annotations

import pathlib

from .constants import (
    DOWN_DEBOUNCE_TICKS_GPU,
    FAN_STATE_BURST,
    FAN_STATE_IDLE,
    FAN_STATE_MAX,
    GPU_ORDER,
    RECOVER_SECS_GPU,
    THERMAL_FSYNC_SECS,
    make_gpu_ladder,
)
from .policy import (
    compute_fan_target,
    cpu_fast_cool,
    cpu_need,
    gpu_cool,
    gpu_fast_cool,
    gpu_need,
    gpu_step_v11,
    step,
)
from .sysfs import cpu_stock_khz, detect_non_fe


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

"""Port of all 74 built-in state-machine, boost, knee, fan, and DMI invariants."""
from __future__ import annotations

from spark_clock_control.governor import (
    CPU_ORDER,
    DOWN_DEBOUNCE_TICKS_CPU,
    GPU_ORDER,
    compute_fan_target,
    cpu_need,
    gpu_need,
    gpu_step_v11,
    make_gpu_ladder,
    run_self_test,
    step,
)


def test_builtin_self_test_suite_passes() -> None:
    assert run_self_test() == 0


def test_gpu_ladder_clamps_bounds() -> None:
    low = make_gpu_ladder(1200, 1200)
    assert low["stock"] == 1800 and low["boost"] == 1800
    high = make_gpu_ladder(3000, 3200)
    assert high["stock"] == 2500 and high["boost"] == 2600


def test_cpu_ladder_debounce_and_decoupling() -> None:
    hot_cpu = (65.0, 72.0, 91.0, False, False, False)
    assert cpu_need(hot_cpu) == "caps"
    assert gpu_need(hot_cpu) == "stock"

    lvl, cs, fs, ds = "stock", None, None, 0
    for _ in range(3):
        lvl, cs, fs, ds = step(CPU_ORDER, lvl, "caps", False, cs, 0.0, 8.0, False, fs, ds, DOWN_DEBOUNCE_TICKS_CPU)
        assert lvl == "stock"
    lvl, cs, fs, ds = step(CPU_ORDER, lvl, "caps", False, cs, 0.0, 8.0, False, fs, ds, DOWN_DEBOUNCE_TICKS_CPU)
    assert lvl == "caps" and ds == 0


def test_boost_disabled_when_boost_equals_ceiling() -> None:
    r = (68.0, 74.0, 70.0, False, False, False)
    lvl, cs, fs, ds, bs, pf = gpu_step_v11("stock", r, 42.0, 40.0, None, None, 1.0, 0, 0, 0, False)
    assert lvl == "stock" and bs == 0
    lvl2, *_ = gpu_step_v11(lvl, r, 42.0, 42.0, cs, fs, 1.5, ds, bs, pf, False)
    assert lvl2 == "stock"


def test_fan_state_transitions_monotonic() -> None:
    st, hu = compute_fan_target(25.0, 61.0, 68.0, 0, 0.0, 10.0)
    assert st == 50 and hu == 40.0
    st2, hu2 = compute_fan_target(62.0, 77.0, 86.0, st, hu, 15.0)
    assert st2 == 100 and hu2 == 60.0
    # Lower load during hold keeps max fan until hold expires.
    st3, _ = compute_fan_target(46.0, 72.0, 80.0, st2, hu2, 40.0)
    assert st3 == 100

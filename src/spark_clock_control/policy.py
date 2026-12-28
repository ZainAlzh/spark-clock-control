"""Decoupled CPU/GPU thermal ladder policy, active-band boost, prefill knee, and fan control."""
from __future__ import annotations

from .constants import (
    BOOST_ENTER_GPU_C,
    BOOST_ENTER_TICKS,
    BOOST_ENTER_ZONE_C,
    BOOST_EXIT_GPU_C,
    BOOST_EXIT_IDLE_W,
    BOOST_EXIT_PREFILL_W,
    BOOST_EXIT_ZONE_C,
    BOOST_MAX_DP_W,
    BOOST_MAX_POWER_W,
    BOOST_MIN_POWER_W,
    CAPS_RECOVER_GPU_C,
    CAPS_RECOVER_MAX_W,
    CAPS_RECOVER_SECS,
    CAPS_RECOVER_ZONE_C,
    CPU_TRIG,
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
    GPU_ORDER,
    GPU_TRIG,
    GPU_ZONE_TRIG,
    PROACTIVE_PREFILL_GPU_C,
    PROACTIVE_PREFILL_TICKS,
    PROACTIVE_PREFILL_W,
    PROACTIVE_PREFILL_ZONE_C,
    RECOVER_MARGIN_CPU,
    RECOVER_MARGIN_GPU,
    RECOVER_SECS_GPU,
    WARM_DECODE_RECOVER_GPU_C,
    WARM_DECODE_RECOVER_MAX_W,
    WARM_DECODE_RECOVER_SECS,
    WARM_DECODE_RECOVER_ZONE_C,
)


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

from __future__ import annotations

import math
import os
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from sqlalchemy import func
from sqlmodel import Session, col, select

from newboom.config import (
    ATL_DEFAULT,
    ATL_WINDOW,
    CTL_DEFAULT,
    CTL_WINDOW,
    DEFAULT_HR_MAX,
    DEFAULT_HR_REST,
    ENERGY_CEIL,
    ENERGY_FLOOR,
    ENERGY_K,
    FIRST_ENERGY,
    HR_MAX_FROM_AGE,
    LOAD_THRESHOLD_FRAC,
    NON_SPORT_STRATEGY,
    REKEY_LOOKBACK_DAYS,
    S1_COEF,
    SIGMOID_M,
    SIGMOID_S,
    SPORT_SESSION_GAP_MIN,
    SPORT_SESSION_MIN_MIN,
    SPORT_SESSION_WINDOW_DAYS,
    STALE_WINDOW_DAYS,
    STATUS_BASE,
    STATUS_LOAD_DEFAULT,
    STATUS_SLEEP_DEFAULT,
    STATUS_TEMP_FIRST_DAY,
    STATUS_WEIGHT_MATRIX,
    TAU_BASE,
    TAU_LOW,
    TSS_DIV,
    TSS_FEMALE_COEF,
    TSS_FEMALE_EXP,
    TSS_MALE_COEF,
    TSS_MALE_EXP,
    ZONE_FRACTIONS,
)
from newboom.database import engine
from newboom.dayboundary import (
    boundaries_over,
    day_at,
    day_start,
    main_record_for_day,
    pending_rekey_wakes,
    resolve_boundary,
    resolve_load_day,
    set_rekey_watermark,
)
from newboom.model import (
    PPI,
    ActivityState,
    DailySummary,
    Device,
    HourlyStatus,
    MinuteMetric,
    Progress,
    Sleep,
    SportSession,
    Task,
    WindowMetric,
    WindowState,
)

# --- HELPER FUNCTIONS ---


# Normalization anchors for the pressure-domain sigmoid: the raw logistic σ(P)
# is re-centered so S(0) = 0 (the zero-load rule: no confirmed load deducts
# nothing) and the 0→1 span maps onto the range P(t) actually occupies.
_SIGMOID_AT_ZERO = 1.0 / (1.0 + math.exp(SIGMOID_M / SIGMOID_S))  # σ(0)
_SIGMOID_SPAN = 1.0 - _SIGMOID_AT_ZERO


def _sigmoid(pressure: float) -> float:
    """S(P): normalized load-pressure sigmoid — 0 at zero pressure, →1 as P grows.

    Recalibrated for the continuous pressure trajectory (cross-day doc §4): the
    §8 calibration (m=125, s=45) targeted the day-cumulative totalLoad and left
    the decaying P(t) (~10-100 on a normal-to-active day) in the flat lower
    tail, so energy never drained. Normalizing at S(0)=0 keeps the zero-load
    rule for any P, not just exactly-zero P.
    """
    if pressure == 0:
        return 0.0
    sigma = 1.0 / (1.0 + math.exp(-(pressure - SIGMOID_M) / SIGMOID_S))
    return (sigma - _SIGMOID_AT_ZERO) / _SIGMOID_SPAN


def _today_local(device: Device | None) -> date:
    """Local 'today' — the server's wall-clock date.

    The system is pure local (single zone), so the device's ``tz`` is
    informational and not applied here. Kept for the staleness clock and the
    calendar-day diagnostics; the *pipeline's* day axis is the load day from
    :func:`newboom.dayboundary.resolve_load_day` (wake-anchored, cross-day doc
    §2), not this calendar date.
    """
    return datetime.now().date()


def _load_today(session: Session, device: Device | None) -> date:
    """The device's current **load day** (cross-day doc §1/§2): the day whose
    boundary (wake, or the 08:00-style fallback) contains *now*. At 00:30, while
    the user is still in the previous night's cycle, this is yesterday — the
    calendar label rolled over, the data day did not."""
    return resolve_load_day(session, device, datetime.now()).day


def _day_range(session: Session, device: Device | None, day: date) -> tuple[datetime, datetime]:
    """``[start, end)`` of load day *day* for PPI queries: from the day's
    boundary (wake / fallback) to the next day's boundary (cross-day doc §1/§2:
    the day runs wake-to-wake, midnight included)."""
    start = day_start(session, device, day)
    end = day_start(session, device, day + timedelta(days=1))
    if end <= start:  # degenerate guard (pathological double-main-sleep day)
        end = start + timedelta(days=1)
    return start, end


def _hr_params(
    device: Device | None, past_summaries: list[DailySummary]
) -> tuple[float, float]:
    """Reference heart-rate range (rest, max) for the load math."""
    if past_summaries and past_summaries[0].hr_max is not None:
        hr_max = past_summaries[0].hr_max
    elif device and device.age:
        hr_max = HR_MAX_FROM_AGE - device.age
    else:
        hr_max = DEFAULT_HR_MAX
    return DEFAULT_HR_REST, hr_max


def _update_hr_max(
    session: Session,
    device_id: int,
    day_start_dt: datetime,
    day_end_dt: datetime,
    hr_max: float,
) -> float:
    """Spec §7: raise HR_max when a sustained (≥5 s) HR exceeds the stored value.

    Scans the day's PPI (the load-day range, cross-day doc §2) for runs of ≥5
    consecutive samples above the current HR_max and returns the peak HR in such
    a sustained run, else unchanged. The raised value is stored on the daily
    summary and chains to later days.
    """
    ppis = session.exec(
        select(PPI)
        .where(PPI.device_id == device_id)
        .where(col(PPI.time) >= day_start_dt)
        .where(col(PPI.time) < day_end_dt)
        .order_by(col(PPI.time).asc())
    ).all()
    if not ppis:
        return hr_max
    best = hr_max
    run_len = 0
    run_max = 0.0
    for p in ppis:
        hr = float(p.hr) if p.hr else 0.0
        if hr > hr_max:
            run_len += 1
            run_max = max(run_max, hr)
            if run_len >= 5:
                best = max(best, run_max)
        else:
            run_len = 0
            run_max = 0.0
    return best


def _extract_sleep_metrics(
    sleep_record: Sleep | None,
    night_windows: list[WindowMetric],
    morning_hr: list[tuple[datetime, float]] | None = None,
) -> dict[str, Any]:
    """Calculates nightly HRV, morning HRV, sleep durations, and bedtime from raw night records."""
    # Spec §基准值: hrv_night is the RMSSD mean *during sleep*, so restrict the
    # average to sleep windows (is_sleep True); non-sleep / no-data windows excluded.
    valid_rmssds = [
        w.rmssd_ms for w in night_windows if w.is_sleep and w.rmssd_ms is not None
    ]
    hrv_night_val = float(np.mean(valid_rmssds)) if valid_rmssds else None

    # Morning HRV: spec §6 — RMSSD of the post-wake phase, measured from the
    # sleep->wake transition up to the first interruption (return to sleep, the
    # awake span exceeding ~5 min, or a sustained +20 bpm HR rise). Windows carry
    # is_sleep (majority PPI activity); the list already extends into the morning.
    hrv_morning_val = _morning_hrv(night_windows, morning_hr)

    rest_hr_val = sleep_record.heart_rate_rest if sleep_record else None

    if sleep_record:
        total_sleep_sec = (
            sleep_record.light_sleep_period
            + sleep_record.deep_sleep_period
            + sleep_record.other_sleep_period
        )
        sleep_duration_h = total_sleep_sec / 3600.0
        deep_sleep_min = sleep_record.deep_sleep_period / 60.0
        sleep_quality = int(np.clip(100 * (total_sleep_sec / (8 * 3600)), 0, 100))

        # Calculate bedtime in hours from midnight (0.0 - 24.0)
        bed_dt = sleep_record.time - timedelta(seconds=sleep_record.sleep_onset_time)
        bed_time_h = bed_dt.hour + bed_dt.minute / 60.0
    else:
        # Cross-day doc §5: 「没有实际监测数据时，不生成睡眠评分和睡眠阶段数据」—
        # no settled Sleep record means NO sleep metrics. The old code fabricated
        # 7h / quality 75 / 23:00 bedtime here, which leaked a fake sleep score
        # into ``/go`` (healthStatus.sleep=75) on every night the user did not
        # sleep (or the device did not report). None flows through as "unscored".
        sleep_duration_h = None
        deep_sleep_min = None
        sleep_quality = None
        bed_time_h = None

    return {
        "hrv_night_val": hrv_night_val,
        "hrv_morning_val": hrv_morning_val,
        "rest_hr_val": rest_hr_val,
        "sleep_duration_h": sleep_duration_h,
        "deep_sleep_min": deep_sleep_min,
        "sleep_quality": sleep_quality,
        "bed_time_h": bed_time_h,
    }


def _windowed_mean(
    points: list[tuple[datetime, float]], start_dt: datetime, span_s: float
) -> float | None:
    """Mean of the values within [start_dt, start_dt + span_s); None if empty."""
    vals = [v for t, v in points if 0.0 <= (t - start_dt).total_seconds() < span_s]
    return float(np.mean(vals)) if vals else None


def _first_hr_rise(
    hr_points: list[tuple[datetime, float]],
    ref: float,
    delta: float = 20.0,
    span_s: float = 5.0,
) -> datetime | None:
    """First time the rolling `span_s`-mean HR exceeds `ref + delta`.

    Spec §6 interruption: a sustained +20 bpm rise over the measurement start
    (the first span_s average) truncates the post-wake window.
    """
    if len(hr_points) < 2:
        return None
    target = ref + delta
    left = 0
    acc = 0.0
    for right in range(len(hr_points)):
        t_r, hr_r = hr_points[right]
        acc += hr_r
        while (t_r - hr_points[left][0]).total_seconds() > span_s:
            acc -= hr_points[left][1]
            left += 1
        if acc / (right - left + 1) > target:
            return t_r
    return None


def _morning_hrv(
    night_windows: list[WindowMetric],
    morning_hr: list[tuple[datetime, float]] | None = None,
) -> float | None:
    """RMSSD of the post-wake morning phase (spec §6).

    Windows already extend into the morning and carry `is_sleep` (majority of the
    window's PPI activity). Find the first sleep->wake transition, then take the
    mean RMSSD of the following awake windows up to the first interruption: a
    return to sleep, the awake span exceeding the ~5-minute measurement window,
    or a sustained +20 bpm HR rise over the first-5s average. Returns None when
    no clean wake transition is found.
    """
    wake_idx: int | None = None
    for i in range(1, len(night_windows)):
        if night_windows[i - 1].is_sleep and not night_windows[i].is_sleep:
            wake_idx = i
            break
    if wake_idx is None:
        return None

    start_dt = night_windows[wake_idx].window_start
    stop_dt = start_dt + timedelta(minutes=5)  # 5-minute measurement cap
    for w in night_windows[wake_idx:]:
        if w.is_sleep:  # returned to sleep -> truncate here
            stop_dt = min(stop_dt, w.window_start)
            break
    if morning_hr:
        ref = _windowed_mean(morning_hr, start_dt, 5.0)
        if ref is not None:
            rise = _first_hr_rise(morning_hr, ref, 20.0, 5.0)
            if rise is not None:
                stop_dt = min(stop_dt, rise)

    span_s = (stop_dt - start_dt).total_seconds()
    rmssds = [
        w.rmssd_ms
        for w in night_windows[wake_idx:]
        if not w.is_sleep
        and w.rmssd_ms is not None
        and (w.window_start - start_dt).total_seconds() < span_s
    ]
    if not rmssds:
        return None
    return float(np.mean(rmssds))


def _morning_hr_series(
    session: Session,
    device_id: int,
    day_start_dt: datetime,
    day_end_dt: datetime,
) -> list[tuple[datetime, float]]:
    """Per-pulse (time, hr) for the load day, for the post-wake HR-rise rule."""
    ppis = session.exec(
        select(PPI)
        .where(PPI.device_id == device_id)
        .where(col(PPI.time) >= day_start_dt)
        .where(col(PPI.time) < day_end_dt)
        .order_by(col(PPI.time).asc())
    ).all()
    return [(p.time, float(p.hr)) for p in ppis if p.hr is not None]


def _compute_rolling_baselines(past_summaries: list[DailySummary]) -> dict[str, Any]:
    """Computes 7-day rolling means and standard deviations from the per-day
    raw metric values stored on prior summaries (P0-1)."""

    def rolling_stats(values: list[float | None]) -> tuple[float | None, float | None]:
        clean_vals = [v for v in values if v is not None]
        if not clean_vals:
            return None, None
        return float(np.mean(clean_vals)), float(np.std(clean_vals)) if len(
            clean_vals
        ) > 1 else 0.0

    hrv_night_avg, hrv_night_std = rolling_stats(
        [s.hrv_night_val for s in past_summaries]
    )
    hrv_morning_avg, hrv_morning_std = rolling_stats(
        [s.hrv_morning_val for s in past_summaries]
    )
    rhr_avg, rhr_std = rolling_stats([s.rest_heart_rate_val for s in past_summaries])
    bed_time_avg, _ = rolling_stats([s.bed_time_val for s in past_summaries])
    nonsport_hr_avg, nonsport_hr_std = rolling_stats(
        [s.non_sport_sleep_hr_val for s in past_summaries]
    )

    return {
        "valid_days_count": len(past_summaries),
        "hrv_night_avg": hrv_night_avg,
        "hrv_night_std": hrv_night_std,
        "hrv_morning_avg": hrv_morning_avg,
        "hrv_morning_std": hrv_morning_std,
        "rhr_avg": rhr_avg,
        "rhr_std": rhr_std,
        "bed_time_avg": bed_time_avg,
        "nonsport_hr_avg": nonsport_hr_avg,
        "nonsport_hr_std": nonsport_hr_std,
    }


def _cv_band(std: float | None, avg: float | None) -> int:
    """CV band index for std/avg: 0=<5%, 1=5-10%, 2=10-15%, 3=>15% (boom §1)."""
    if not std or not avg or avg == 0:
        return 0
    ratio = std / avg
    if ratio < 0.05:
        return 0
    if ratio < 0.10:
        return 1
    if ratio < 0.15:
        return 2
    return 3


def _duration_band(hours: float | None) -> int | None:
    """Sleep-duration band: 0=>8h, 1=6.5-8h, 2=5-6.5h, 3=<5h (boom §2).
    ``None`` when the night has no sleep data (cross-day doc §5) — the caller
    then leaves ``sleep_score`` unscored instead of banding a fabricated value."""
    if hours is None:
        return None
    if hours > 8:
        return 0
    if hours >= 6.5:
        return 1
    if hours >= 5:
        return 2
    return 3


def _lateness_band(lateness_min: float) -> int:
    """Bedtime-lateness band: 0=<30min, 1=30-60, 2=60-90, 3=>90 (boom §2)."""
    if lateness_min < 30:
        return 0
    if lateness_min < 60:
        return 1
    if lateness_min < 90:
        return 2
    return 3


def _temporary_status(
    metrics: dict[str, Any],
    baselines: dict[str, Any],
    past_summaries: list[DailySummary],
    load_score: int,
) -> tuple[int, int, int | None, int, bool]:
    """First-7-days temporary status (boom §6): carry the prior morning score
    forward with fixed add/subtract deltas, including the SpO2 night delta.

    The sleep-score component stays ``None`` when the night has no settled sleep
    record (cross-day doc §5: no data → no sleep score), in both the first-day
    and the carry-forward paths."""
    sleep_component: int | None = (
        STATUS_SLEEP_DEFAULT if metrics["sleep_duration_h"] is not None else None
    )
    if baselines["valid_days_count"] == 0:
        return (
            STATUS_TEMP_FIRST_DAY,
            STATUS_BASE,
            sleep_component,
            load_score,
            True,
        )

    prev = past_summaries[0]
    prev_score = prev.status_score or STATUS_TEMP_FIRST_DAY

    # Δ_sleep: >=8h +5; 6.5-8h 0; 5-6.5h -5; <5h -10. A night with no sleep
    # data (cross-day doc §5) contributes no delta — never banded from a
    # fabricated duration.
    dur = metrics["sleep_duration_h"]
    if dur is None:
        delta_sleep = 0
    elif dur >= 8:
        delta_sleep = 5
    elif dur >= 6.5:
        delta_sleep = 0
    elif dur >= 5:
        delta_sleep = -5
    else:
        delta_sleep = -10

    # Δ_RHR vs the previous valid day: down >=5bpm +3; up >=5bpm -3; else 0.
    delta_rhr = 0
    if metrics["rest_hr_val"] and prev.rest_heart_rate_val:
        diff_rhr = metrics["rest_hr_val"] - prev.rest_heart_rate_val
        if diff_rhr <= -5:
            delta_rhr = 3
        elif diff_rhr >= 5:
            delta_rhr = -3

    # Δ_HRV vs the previous valid day: up >=10% +3; down >=10% -3; else 0.
    delta_hrv = 0
    cur_hrv = metrics["hrv_night_val"]
    prev_hrv = prev.hrv_night_val
    if cur_hrv and prev_hrv:
        change = (cur_hrv - prev_hrv) / prev_hrv
        if change >= 0.10:
            delta_hrv = 3
        elif change <= -0.10:
            delta_hrv = -3

    # Δ_SpO2 vs absolute thresholds (§6.3): >=95% 0; 90-95% -5; <90% -10.
    # PPI.spo2 / spo2_night_avg is device-raw (×10, 950 = 95.0%); fold back to a
    # percentage before comparing to the 90/95 tiers (0 = not reported, already
    # filtered out by _aggregate_night_spo2).
    delta_spo2 = 0
    spo2 = metrics.get("spo2_night_avg")
    if spo2 is not None:
        pct = spo2 / 10.0
        if pct < 90:
            delta_spo2 = -10
        elif pct < 95:
            delta_spo2 = -5

    status_score = int(
        np.clip(
            prev_score + delta_sleep + delta_rhr + delta_hrv + delta_spo2,
            30,
            90,
        )
    )
    return status_score, STATUS_BASE, sleep_component, load_score, True


def _deduction_bonus(
    metrics: dict[str, Any], baselines: dict[str, Any]
) -> tuple[int, int, int]:
    """Formal status deduction/bonus (boom §3-§4).

    For each metric the most-severe applicable tier is picked: a value more than
    1 std from its baseline takes the +/-10 tier, a milder deviation the +/-5
    tier (SpO2 has a deduction only, no bonus). The per-metric deltas are then
    summed into `deduction_points` (negative) and `bonus_points` (positive); a
    metric whose baseline or value is missing is skipped. Returns
    (deduction_points, bonus_points, adjustment).
    F-05 decision: additive reading of §3/§4 — the spec lists no cap, so each
    failing factor's tier is summed (can reach -40/+30); the caller clamps to
    0-100 (F-10).
    """

    def metric_delta(
        value: float | None,
        avg: float | None,
        std: float | None,
        bad_when_high: bool,
    ) -> int:
        """Worst-tier delta for a baseline ± std comparison.

        `bad_when_high` True for RHR (high = worse); False for HRV (low = worse).
        Returns a single value in {-10, -5, 0, +5, +10}.
        """
        if value is None or avg is None:
            return 0
        dev = (value - avg) if bad_when_high else (avg - value)
        if dev > 0:  # worse than baseline -> deduct
            return -10 if std and std > 0 and dev > std else -5
        if dev < 0:  # better than baseline -> bonus
            return 10 if std and std > 0 and -dev > std else 5
        return 0

    deltas = [
        metric_delta(
            metrics.get("rest_hr_val"),
            baselines.get("rhr_avg"),
            baselines.get("rhr_std"),
            True,
        ),
        metric_delta(
            metrics.get("hrv_night_val"),
            baselines.get("hrv_night_avg"),
            baselines.get("hrv_night_std"),
            False,
        ),
        metric_delta(
            metrics.get("hrv_morning_val"),
            baselines.get("hrv_morning_avg"),
            baselines.get("hrv_morning_std"),
            False,
        ),
    ]
    # SpO2 is device-raw (×10); fold to a percentage before the 90/95 tiers
    # (deduction only, no bonus — see docstring).
    spo2 = metrics.get("spo2_night_avg")
    if spo2 is not None:
        pct = spo2 / 10.0
        if pct < 90:
            deltas.append(-10)
        elif pct < 95:
            deltas.append(-5)

    deduction_points = sum(d for d in deltas if d < 0)
    bonus_points = sum(d for d in deltas if d > 0)
    return deduction_points, bonus_points, deduction_points + bonus_points


def _calculate_status_score(
    metrics: dict[str, Any],
    baselines: dict[str, Any],
    past_summaries: list[DailySummary],
) -> tuple[int, int, int, int, bool, int, int]:
    """Calculates status, base, sleep, and load scores.

    Formal algorithm (>= 7 valid days with HRV + RHR baselines): base and sleep
    scores from the 4x4 weight matrix (boom §1-§2). Temporary algorithm (first 7
    days): fixed-gear deltas on the prior morning score (boom §6).

    Pending: the recovery_* fields only. Formal deduction/bonus (§3-§4), the
    SpO2-dependent deltas, post-wake morning HRV (§6), and the per-hour dynamic
    correction (§5, via ``process_hourly_status``) are now all computed.
    """
    is_temporary = baselines["valid_days_count"] < 7
    load_score = STATUS_LOAD_DEFAULT

    if is_temporary or not (
        baselines["hrv_night_avg"] and baselines["hrv_morning_avg"]
    ):
        result = _temporary_status(metrics, baselines, past_summaries, load_score)
        return (*result, 0, 0)

    # Formal algorithm: base score from hrv_night & hrv_morning CV bands (§1).
    base_row = _cv_band(baselines["hrv_night_std"], baselines["hrv_night_avg"])
    base_col = _cv_band(baselines["hrv_morning_std"], baselines["hrv_morning_avg"])
    base_score = round(STATUS_BASE / STATUS_WEIGHT_MATRIX[base_row][base_col])

    # Formal algorithm: sleep score from duration band x bedtime-lateness band (§2).
    # Recommended bedtime = 7-day avg bedtime - 1h; lateness = actual - recommended.
    # No settled sleep record (§5) → no sleep band: the score is the base score +
    # deductions/bonuses only, and ``sleep_score`` stays None (unscored, never 0).
    sleep_score: int | None = None
    if metrics["sleep_duration_h"] is not None and metrics["bed_time_h"] is not None:
        if baselines["bed_time_avg"] is not None:
            lateness_min = (
                metrics["bed_time_h"] - (baselines["bed_time_avg"] - 1.0)
            ) * 60.0
        else:
            lateness_min = 0.0
        sleep_row = _duration_band(metrics["sleep_duration_h"])
        sleep_col = _lateness_band(lateness_min)
        if sleep_row is not None:
            sleep_score = round(STATUS_BASE / STATUS_WEIGHT_MATRIX[sleep_row][sleep_col])

    # Formal deduction/bonus (boom §3-§4): worst-tier-per-metric, summed across
    # the three metrics + SpO2. This is the additive reading of §3/§4 — each
    # failing factor contributes its own tier and the spec lists no cap — so the
    # sum can reach -40/+30. F-10 clamps the final score to the UI range below.
    deduction_points, bonus_points, adjustment = _deduction_bonus(metrics, baselines)
    # F-10: the spec UI range is 0-100 but the formal sum is unbounded; clamp.
    # Without a sleep score (§5: no data → no score) the day's status is the
    # base score + adjustment only — never a fabricated sleep component.
    if sleep_score is None:
        status_score = int(np.clip(base_score + adjustment, 0, 100))
    else:
        status_score = int(np.clip(base_score + sleep_score + adjustment, 0, 100))
    return (
        status_score,
        base_score,
        sleep_score,
        load_score,
        is_temporary,
        deduction_points,
        bonus_points,
    )


def recover_start_energy(session: Session, device_id: int, target_date: date) -> float:
    """Morning start energy E_d for ``target_date`` (spec §8 energy recovery).

    .. deprecated:: superseded by the continuous energy trajectory
       (cross-day doc §4): the per-minute path no longer rebases on a nightly
       E_d — ``MinuteMetric.energy_pressure`` carries one unbroken trajectory.
       Retained for the §8 F_d-rolling tests and offline migration tooling.

    Recovers one overnight step off the most recent *valid* day-end energy
    ``F_d`` (``DailySummary.energy_end_f``, ``None`` when a day is incomplete)
    within ``STALE_WINDOW_DAYS``:

        E_d = clamp(1 - (1 - F_d) * exp(-1 / tau), 0, 1)

    ``tau`` is ``TAU_LOW`` (3.0) once >= 7 valid ``F_d`` exist and the latest
    ``F_d`` falls below the 7-day ``mean - std`` band (a low-recovery state),
    else ``TAU_BASE`` (1.5). The gap length does not change the amount: a 1-day
    and a 6-day gap both recover the same single step off the last valid
    ``F_d`` — recovery is per-day, not time-scaled (the spec is day-indexed).

    This is the single source of E_d: the summary stage stores it on
    ``energy_start_e`` and the on-the-fly minute path (a night whose summary is
    not yet written) calls the same function, so the first minutes of a night
    recover off the prior ``F_d`` instead of defaulting to a full tank. With no
    valid ``F_d`` within the window — first enablement, or a data gap wider than
    ``STALE_WINDOW_DAYS`` — E_d falls back to ``FIRST_ENERGY`` (E_1 = 1.0).
    """
    valid = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(col(DailySummary.summary_date) < target_date)
        .where(col(DailySummary.energy_end_f).isnot(None))
        .order_by(col(DailySummary.summary_date).desc())
        .limit(7)
    ).all()
    if not valid:
        return FIRST_ENERGY

    # Rows are desc by summary_date, so the most recent valid F_d is the seed.
    latest = valid[0]
    prev_f = float(latest.energy_end_f)
    # A seed older than the staleness window is untrustworthy: resume from a full
    # tank rather than chaining off a F_d from before a wide data gap.
    if (target_date - latest.summary_date).days > STALE_WINDOW_DAYS:
        return FIRST_ENERGY

    past_f = [float(r.energy_end_f) for r in valid]
    tau = TAU_BASE
    if len(past_f) >= 7:
        f_avg = float(np.mean(past_f))
        f_std = float(np.std(past_f))
        if prev_f < (f_avg - f_std):
            tau = TAU_LOW
    return float(np.clip(1.0 - (1.0 - prev_f) * np.exp(-1.0 / tau), 0.0, 1.0))


def _compute_body_state_modifier_t(
    metrics: dict[str, Any],
    baselines: dict[str, Any],
) -> float:
    """Body State Modifier T_d (spec §8 §3.2): 1.0 normally, or >1 when the
    morning HRV is significantly below the 7-day baseline. E_d is recovered
    separately by :func:`recover_start_energy`."""
    t_d = 1.0
    hrv_m_val = metrics["hrv_morning_val"]
    hrv_m_avg = baselines["hrv_morning_avg"]
    hrv_m_std = baselines["hrv_morning_std"]

    if (
        hrv_m_val
        and hrv_m_avg
        and hrv_m_std
        and hrv_m_std > 0
        and hrv_m_val < (hrv_m_avg - hrv_m_std)
    ):
        t_d = max(1.0, (hrv_m_avg - hrv_m_val) / hrv_m_std)
    return t_d


def _aggregate_night_spo2(
    session: Session,
    device_id: int,
    day_start_dt: datetime,
    day_end_dt: datetime,
) -> tuple[float | None, float | None]:
    """Night-level SpO2 mean/min from raw PPI.spo2 (boom §4, gap item 3), over
    the load-day range (cross-day doc §2: the day runs wake-to-wake).

    PPI.spo2 = 0 means "not reported," so 0/None readings are filtered out.
    Returns (mean, min) over the day's reported readings, or (None, None).
    """
    readings: list[float] = []
    for spo2 in session.exec(
        select(PPI.spo2)
        .where(PPI.device_id == device_id)
        .where(col(PPI.time) >= day_start_dt)
        .where(col(PPI.time) < day_end_dt)
    ).all():
        if spo2 and spo2 > 0:
            readings.append(float(spo2))
    if not readings:
        return None, None
    return float(np.mean(readings)), float(min(readings))


def _nonsport_hr_mean(
    session: Session,
    device_id: int,
    day_start_dt: datetime,
    day_end_dt: datetime,
    hr_max: float,
    hr_rest: float,
) -> float | None:
    """Per-day mean HR over non-exercise, non-sleep PPI (boom §5 baseline), over
    the load-day range (cross-day doc §2).

    Classification is switchable via config.NON_SPORT_STRATEGY so both candidate
    definitions can be tried:
      "threshold" -- waking PPI with HR < LOAD_THRESHOLD_FRAC*HRR + HR_rest,
                    reusing the S1 load signal (activity is not sleep).
      "activity"  -- PPI.activity in {RELAXED, LOW_ACTIVITY} (awake, non-sport).
    Returns the mean HR, or None if no qualifying PPI falls in the day.
    """
    rows = list(
        session.exec(
            select(PPI)
            .where(PPI.device_id == device_id)
            .where(col(PPI.time) >= day_start_dt)
            .where(col(PPI.time) < day_end_dt)
        ).all()
    )
    readings: list[float] = []
    if NON_SPORT_STRATEGY == "activity":
        keep = {ActivityState.RELAXED, ActivityState.LOW_ACTIVITY}
        for ppi in rows:
            if ActivityState(ppi.activity) in keep:
                readings.append(float(ppi.hr))
    else:  # "threshold" (default)
        threshold = LOAD_THRESHOLD_FRAC * (hr_max - hr_rest) + hr_rest
        for ppi in rows:
            act = ActivityState(ppi.activity)
            if not act.is_sleep and ppi.hr < threshold:
                readings.append(float(ppi.hr))
    if not readings:
        return None
    return float(np.mean(readings))


def _autonomic_summary(night_windows: list[WindowMetric]) -> dict[str, float | None]:
    """Per-night autonomic state balance (recovery reference ``state_episodes``):
    the fraction of non-invalid windows in each ribbon state (sympathetic /
    parasympathetic / transition). Values are None when the night has no
    non-invalid windows. Full per-episode detail (start/end/duration) is a larger
    extension left for the UI layer."""
    counts = {
        WindowState.SYMPATHETIC: 0,
        WindowState.PARASYMPATHETIC: 0,
        WindowState.TRANSITION: 0,
    }
    for w in night_windows:
        st = w.state
        if st in counts:
            counts[st] += 1
    total = sum(counts.values())
    if total == 0:
        return {
            "sympathetic_pct": None,
            "parasympathetic_pct": None,
            "transition_pct": None,
        }
    return {
        "sympathetic_pct": counts[WindowState.SYMPATHETIC] / total * 100.0,
        "parasympathetic_pct": counts[WindowState.PARASYMPATHETIC] / total * 100.0,
        "transition_pct": counts[WindowState.TRANSITION] / total * 100.0,
    }


# Static ``boom_go_text`` used when the LLM is unavailable or not configured.
# Preserves the pre-LLM behaviour (the value previously hardcoded here).
_DEFAULT_BOOM_GO_TEXT = (
    "前几天连续训练负荷较大, HRV较低但储能情况良好, "
    "预计明天HRV上升达到超量恢复黄金窗口。建议降低训练, 注意恢复调整。"
)


def _generate_boom_go_text(
    energy_pct: int,
    status_score: int,
    sleep_score: int | None,
    load_score: int,
    resting_hr: float | None,
    hrv: float | None,
    spo2: float | None,
) -> str:
    """LLM-generated ``boom_go_text`` (DashScope Bailian), with a static fallback.

    Mirrors boom_api's ``_generate_boom_go_text``: build a context from the day's
    health metrics, ask for a 15–30 char motivational line, and fall back to
    :data:`_DEFAULT_BOOM_GO_TEXT` when the LLM is unavailable, returns nothing,
    or is not configured. The no-key short-circuit keeps this path hermetic for
    tests and key-less dev (no network call).
    """
    if not os.getenv("DASHSCOPE_API_KEY"):
        return _DEFAULT_BOOM_GO_TEXT

    ctx_lines = [
        f"储能百分比: {energy_pct}%",
        f"综合状态分: {status_score}/100 | 睡眠分: {sleep_score if sleep_score is not None else '-'} | 负荷分: {load_score}",
        f"静息心率: {resting_hr if resting_hr is not None else '?'}bpm | 血氧: {spo2 if spo2 is not None else '?'}%",
        f"HRV(RMSSD): {hrv if hrv is not None else '?'}ms",
    ]
    prompt = (
        "你是一位专业的运动健康教练。根据以下用户的身体状态数据，"
        "用一句简短的中文鼓励文案回复用户（15~30个字），鼓励他/她去训练。\n\n"
        "当前身体状态：\n" + "\n".join(ctx_lines) + "\n\n"
        "判断规则：储能≥80→强烈鼓励去练；60-79→稳态训练建议；<60→建议休息恢复。\n"
        "要求：简洁有力，口语化，有鼓动性。不要使用英文，不要带标点符号列表符。"
    )

    from newboom.llm import Chat

    try:
        reply = Chat().ask(prompt)
    except Exception:
        reply = None
    if not (reply and reply.strip()):
        return _DEFAULT_BOOM_GO_TEXT
    return reply.strip()


def _supercomp_text(
    atl: float | None, ctl: float | None, tsb: float | None
) -> str:
    """Computed 超量恢复黄金窗口 text (cross-day doc §4: the golden window is a
    real, continuously-derived state — never a hardcoded string).

    This codebase's TSB = ATL − CTL (config: positive => recent load above
    baseline, i.e. fatigued). Supercompensation is the state where fitness (CTL)
    is built up while fatigue (ATL) has dissipated → TSB clearly negative:

    * ``ctl >= 30`` and ``tsb <= -10`` → in the golden window (hard training OK)
    * ``tsb <= 0``                     → approaching the window
    * otherwise                        → fatigue accumulating, recovery training
    * no finalized ATL/CTL yet         → the neutral default text

    Thresholds are engineering defaults pending a product spec; the point of the
    change is that the value is *computed from the training-load state* and
    follows the wake-anchored day cycle instead of a frozen "次日 10:00 – 14:00".
    """
    if atl is None or ctl is None or tsb is None:
        return "状态积累中，暂无超量恢复窗口"
    if ctl >= 30 and tsb <= -10:
        return "已处于超量恢复黄金窗口，可安排高强度训练"
    if tsb <= 0:
        return "接近超量恢复黄金窗口，注意恢复"
    return "疲劳累积中，建议恢复性训练"


def _latest_atlctl(
    session: Session, device_id: int
) -> tuple[float | None, float | None, float | None]:
    """The most recent finalized (atl, ctl, tsb) triple — the current training
    state until the open day closes."""
    row = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(col(DailySummary.atl).isnot(None))
        .order_by(col(DailySummary.summary_date).desc())
    ).first()
    if row is None:
        return None, None, None
    return row.atl, row.ctl, row.tsb


def _start_energy_snapshot(
    session: Session, device_id: int, day: date, device: Device | None = None
) -> float:
    """Continuous energy at the start of *day* (cross-day doc §4: energy is one
    unbroken trajectory — no nightly E_d rebase). The snapshot is the first
    minute's ``total_energy`` of the day, else the last minute before the day
    starts, else ``FIRST_ENERGY`` (first enablement). Stored on
    ``energy_start_e`` for the §4.1 charge/consume display only; the per-minute
    curve never rebases on it."""
    day_start_dt = day_start(session, device, day)
    first = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(MinuteMetric.night_date == day)
        .order_by(col(MinuteMetric.timestamp).asc())
        .limit(1)
    ).first()
    if first is not None:
        return first.total_energy / 100.0
    prev = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(col(MinuteMetric.timestamp) < day_start_dt)
        .where(col(MinuteMetric.total_energy).isnot(None))
        .order_by(col(MinuteMetric.timestamp).desc())
        .limit(1)
    ).first()
    if prev is not None:
        return prev.total_energy / 100.0
    return FIRST_ENERGY


# --- MAIN ORCHESTRATOR FUNCTION ---


def process_daily_summary(device_id: int, target_date: date) -> DailySummary | None:
    """Computes and stores the DailySummary for one **load day** (cross-day doc
    §1/§2: the day runs wake-to-wake; ``target_date`` is the load-day label —
    the wake date of the night that opened it).

    Night attribution (§5): the day's sleep fields come from the main ``Sleep``
    record whose **wake** falls on ``target_date`` (``Sleep.night_date``), and
    its nightly windows are selected by overlap with that record's ``[bed,
    wake]`` interval — never by the 08:00-folded ``WindowMetric.night_date``
    bucket, which splits a straddling night across two dates. A day with no
    settled record still gets a summary (all-nighter / device-off days are real
    days) but with **no sleep metrics** (§5: no data → no sleep score).
    """
    with Session(engine) as session:
        device = session.exec(select(Device).where(Device.id == device_id)).first()

        # 1. The day's night: main Sleep record attributed by wake date (§5).
        sleep_record = main_record_for_day(session, device_id, target_date)

        # Nightly windows: overlap with the settled night's [bed, wake] (the
        # nights.night_windows rule, inlined to keep this module import-light).
        night_windows: list[WindowMetric] = []
        if sleep_record is not None:
            bed = sleep_record.time - timedelta(
                seconds=sleep_record.sleep_onset_time
            )
            wake = sleep_record.time - timedelta(seconds=sleep_record.awake_time)
            if wake > bed:
                night_windows = list(
                    session.exec(
                        select(WindowMetric)
                        .where(WindowMetric.device_id == device_id)
                        .where(col(WindowMetric.window_start) < wake)
                        .where(col(WindowMetric.window_end) > bed)
                        .order_by(col(WindowMetric.window_start).asc())
                    ).all()
                )
        if not night_windows and sleep_record is None:
            # No settled night: fall back to the night_date bucket — best
            # effort for legacy devices without sleep uploads. A settled night
            # is scored by [bed, wake) overlap ONLY (§5): its bucket holds the
            # wake day's *daytime* windows, not the night's, so falling back
            # to the bucket when the overlap merely lags would score the wrong
            # period (audit L5) — that case proceeds with no sleep metrics and
            # recomputes once the windows land. A day with neither a record
            # nor any window has no data: no summary row is created (the
            # pipeline retries later days).
            night_windows = list(
                session.exec(
                    select(WindowMetric)
                    .where(WindowMetric.device_id == device_id)
                    .where(WindowMetric.night_date == target_date)
                    .order_by(col(WindowMetric.window_start).asc())
                ).all()
            )
            if not night_windows:
                return None

        # The load-day PPI range [wake/fallback boundary, next boundary) (§2).
        day_start_dt, day_end_dt = _day_range(session, device, target_date)
        morning_hr = _morning_hr_series(session, device_id, day_start_dt, day_end_dt)

        # 2. Extract sleep/HRV metrics & fetch past summaries
        metrics = _extract_sleep_metrics(sleep_record, list(night_windows), morning_hr)

        # 2b. Per-night autonomic state balance (recovery reference).
        autonomic = _autonomic_summary(list(night_windows))

        past_summaries = list(
            session.exec(
                select(DailySummary)
                .where(DailySummary.device_id == device_id)
                .where(DailySummary.summary_date < target_date)
                .order_by(col(DailySummary.summary_date).desc())
                .limit(7)
            ).all()
        )
        _, hr_max = _hr_params(device, past_summaries)
        # Spec §7: raise HR_max for this day if a sustained (≥5 s) HR exceeds it.
        hr_max = _update_hr_max(session, device_id, day_start_dt, day_end_dt, hr_max)
        spo2_night_avg, spo2_night_min = _aggregate_night_spo2(
            session, device_id, day_start_dt, day_end_dt
        )
        nonsport_hr = _nonsport_hr_mean(
            session,
            device_id,
            day_start_dt,
            day_end_dt,
            hr_max,
            metrics["rest_hr_val"] or DEFAULT_HR_REST,
        )
        metrics["spo2_night_avg"] = spo2_night_avg

        # 3. Calculate baselines, status scores, and energy parameters (E_d/T_d); ATL/CTL/TSB finalized per-day
        baselines = _compute_rolling_baselines(past_summaries)
        (
            status_score,
            base_score,
            sleep_score,
            load_score,
            is_temporary,
            deduction_points,
            bonus_points,
        ) = _calculate_status_score(metrics, baselines, past_summaries)
        t_d = _compute_body_state_modifier_t(metrics, baselines)
        # Continuous energy snapshot at the day's start (§4: no nightly rebase).
        start_e = _start_energy_snapshot(session, device_id, target_date, device)

        energy_pct = round(100 * max(0.0, min(1.0, start_e)))
        coaching_text = _generate_boom_go_text(
            energy_pct,
            status_score,
            sleep_score,
            load_score,
            baselines.get("rhr_avg"),
            baselines.get("hrv_night_avg"),
            metrics.get("spo2_night_avg"),
        )
        # Computed golden-window text from the latest finalized training state
        # (cross-day doc §4 — never a hardcoded string). Refreshed again at
        # finalize once the day's own ATL/CTL/TSB land.
        supercomp = _supercomp_text(*_latest_atlctl(session, device_id))

        # 4. Upsert DailySummary
        existing = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(DailySummary.summary_date == target_date)
        ).first()

        if existing:
            existing.hrv_night_avg = baselines["hrv_night_avg"]
            existing.hrv_night_std = baselines["hrv_night_std"]
            existing.hrv_morning_avg = baselines["hrv_morning_avg"]
            existing.hrv_morning_std = baselines["hrv_morning_std"]
            existing.bed_time_avg = baselines["bed_time_avg"]
            existing.rest_heart_rate_avg = baselines["rhr_avg"]
            existing.rest_heart_rate_std = baselines["rhr_std"]
            existing.hr_max = hr_max
            existing.spo2_night_avg = spo2_night_avg
            existing.spo2_night_min = spo2_night_min
            existing.non_sport_sleep_hr_avg = baselines["nonsport_hr_avg"]
            existing.non_sport_sleep_hr_std = baselines["nonsport_hr_std"]
            # Per-day raw values (P0-1): today's measurement, kept separate from
            # the 7-day rolling baselines stored in the *_avg/*_std fields.
            existing.hrv_night_val = metrics["hrv_night_val"]
            existing.hrv_morning_val = metrics["hrv_morning_val"]
            existing.rest_heart_rate_val = metrics["rest_hr_val"]
            existing.non_sport_sleep_hr_val = nonsport_hr
            existing.bed_time_val = metrics["bed_time_h"]
            existing.sympathetic_pct = autonomic["sympathetic_pct"]
            existing.parasympathetic_pct = autonomic["parasympathetic_pct"]
            existing.transition_pct = autonomic["transition_pct"]
            existing.status_score = status_score
            existing.deduction_points = deduction_points
            existing.bonus_points = bonus_points
            existing.base_score = base_score
            existing.sleep_score = sleep_score
            existing.load_score = load_score
            existing.sleep_quality = metrics["sleep_quality"]
            # recovery_sleep_* are owned by the boom_recovery stage (real
            # Trestorative values); left untouched here so the hard-coded
            # placeholder no longer overwrites them on daily recomputes.
            existing.boom_go_text = coaching_text
            existing.supercomp_time = supercomp
            existing.training_suggestion = "中高强度训练（阈值 / 间歇）"
            existing.training_duration = "60–90分钟"
            existing.training_target = "提升能力上限（耐力/阈值）"
            existing.is_temporary_algorithm = is_temporary
            existing.status_morning = status_score
            existing.status_current = status_score
            existing.energy_start_e = start_e
            existing.body_state_modifier_t = t_d
            summary = existing
        else:
            summary = DailySummary(
                device_id=device_id,
                summary_date=target_date,
                hrv_night_avg=baselines["hrv_night_avg"],
                hrv_night_std=baselines["hrv_night_std"],
                hrv_morning_avg=baselines["hrv_morning_avg"],
                hrv_morning_std=baselines["hrv_morning_std"],
                bed_time_avg=baselines["bed_time_avg"],
                rest_heart_rate_avg=baselines["rhr_avg"],
                rest_heart_rate_std=baselines["rhr_std"],
                hr_max=hr_max,
                spo2_night_avg=spo2_night_avg,
                spo2_night_min=spo2_night_min,
                non_sport_sleep_hr_avg=baselines["nonsport_hr_avg"],
                non_sport_sleep_hr_std=baselines["nonsport_hr_std"],
                # Per-day raw values (P0-1), separate from the 7-day baselines.
                hrv_night_val=metrics["hrv_night_val"],
                hrv_morning_val=metrics["hrv_morning_val"],
                rest_heart_rate_val=metrics["rest_hr_val"],
                non_sport_sleep_hr_val=nonsport_hr,
                bed_time_val=metrics["bed_time_h"],
                sympathetic_pct=autonomic["sympathetic_pct"],
                parasympathetic_pct=autonomic["parasympathetic_pct"],
                transition_pct=autonomic["transition_pct"],
                status_score=status_score,
                deduction_points=deduction_points,
                bonus_points=bonus_points,
                base_score=base_score,
                sleep_score=sleep_score,
                load_score=load_score,
                sleep_quality=metrics["sleep_quality"],
                # recovery_sleep_* are owned by the boom_recovery stage (real
                # Trestorative values); the recovery stage fills them on settled
                # nights instead of a hard-coded placeholder.
                boom_go_text=coaching_text,
                supercomp_time=supercomp,
                training_suggestion="中高强度训练（阈值 / 间歇）",
                training_duration="60–90分钟",
                training_target="提升能力上限（耐力/阈值）",
                is_temporary_algorithm=is_temporary,
                status_morning=status_score,
                status_current=status_score,
                energy_start_e=start_e,
                body_state_modifier_t=t_d,
            )
            session.add(summary)

        session.commit()
        session.refresh(summary)
        return summary


def _minute_load_increment(
    is_female: bool, hr_rest: float, hr_max: float, hr_avg: float
) -> tuple[float, float]:
    """Per-minute S1/tss increment (spec §7), one call per 1-min average HR.

    S1 (non-exercise) and tss (exercise) are mutually exclusive at the 45%-HRR
    threshold; tss carries the spec's /60 factor. Returns (delta_s1, delta_tss).
    """
    hrr = hr_max - hr_rest
    if hrr <= 0 or hr_avg <= hr_rest:
        return 0.0, 0.0
    ratio = (hr_avg - hr_rest) / (LOAD_THRESHOLD_FRAC * hrr)
    if ratio <= 0:
        return 0.0, 0.0
    threshold_hr = LOAD_THRESHOLD_FRAC * hrr + hr_rest
    if hr_avg < threshold_hr:
        return S1_COEF * ratio * math.exp(ratio), 0.0
    if is_female:
        delta_tss = TSS_FEMALE_COEF * ratio * math.exp(TSS_FEMALE_EXP * ratio) / TSS_DIV
    else:
        delta_tss = TSS_MALE_COEF * ratio * math.exp(TSS_MALE_EXP * ratio) / TSS_DIV
    return 0.0, delta_tss


def _hr_zone(heart_rate: float, hr_rest: float, hr_max: float) -> int:
    """HR zone 0..len(ZONE_FRACTIONS)+1 from the HRR fraction (spec loadZones)."""
    hrr = hr_max - hr_rest
    if hrr <= 0:
        return 0
    fraction = (heart_rate - hr_rest) / hrr
    for threshold, zone in zip(ZONE_FRACTIONS, range(1, len(ZONE_FRACTIONS) + 1)):
        if fraction < threshold:
            return zone
    return len(ZONE_FRACTIONS) + 1


def _build_minute_metric(
    device_id: int,
    target_date: date,
    timestamp: datetime,
    heart_rate: float,
    is_female: bool,
    hr_rest: float,
    hr_max: float,
    t_d: float,
    prev_s1: float,
    prev_tss: float,
    pressure: float,
    dt_s: float,
) -> tuple[MinuteMetric, float, float, float]:
    """Builds one MinuteMetric for a 1-min bin; returns it with the new
    cumulative S1/tss and the updated continuous energy pressure.

    Energy (cross-day doc §4: 「储能值…全天连续计算…不进行人为清零或重置」):
    a single unbroken pressure trajectory ``P(t) = P·exp(−Δt/τ) + load_delta``
    (τ = ``TAU_BASE``) feeds ``F = FIRST_ENERGY − 0.5·T_d·sigmoid(P)``. P is
    seeded from the previous stored minute and never rebases at a day boundary,
    midnight, bedtime or wake — the old per-night E_d rebase (spec §8's day-
    indexed E_d/F_d) is superseded. ``T_d`` remains the daily body-state
    modifier. The per-day cumulative S1/tss (the load curve) still resets at
    the day boundary — that reset IS the product rule (§2: 重新累计)."""
    delta_s1, delta_tss = _minute_load_increment(is_female, hr_rest, hr_max, heart_rate)
    delta = delta_s1 + delta_tss
    current_s1 = prev_s1 + delta_s1
    current_tss = prev_tss + delta_tss
    total_load = current_s1 + current_tss
    pressure = pressure * math.exp(-max(dt_s, 0.0) / (TAU_BASE * 3600.0)) + delta
    f_dt = max(
        ENERGY_FLOOR,
        min(ENERGY_CEIL, FIRST_ENERGY - ENERGY_K * t_d * _sigmoid(pressure)),
    )
    total_energy = round(100 * max(0.0, min(1.0, f_dt)))
    metric = MinuteMetric(
        device_id=device_id,
        timestamp=timestamp,
        night_date=target_date,
        heart_rate=heart_rate,
        s1_load=current_s1,
        tss_load=current_tss,
        total_load=total_load,
        total_energy=total_energy,
        energy_pressure=pressure,
        heart_rate_zone=_hr_zone(heart_rate, hr_rest, hr_max),
        steps=0,
        calories=0.0,
        load_delta=delta,
        tss_delta=delta_tss,
    )
    return metric, current_s1, current_tss, pressure


def _resolve_hr_rest(
    night: date,
    summary: DailySummary | None,
    latest_summary: DailySummary | None,
    sleep_by_night: dict[date, float],
) -> float:
    """RHR baseline for the load math (spec §7: "取过去7天静息心率基线").

    P0-2 fallback chain, in order:
      1. the night's own 7-day rolling baseline (stored on ``rest_heart_rate_avg``
         after P0-1),
      2. the most recent closed day's rolling baseline (the current in-progress
         night has no summary yet),
      3. that night's sleep-derived resting HR,
      4. the fixed default (60).
    """
    if summary is not None and summary.rest_heart_rate_avg is not None:
        return float(summary.rest_heart_rate_avg)
    if latest_summary is not None and latest_summary.rest_heart_rate_avg is not None:
        return float(latest_summary.rest_heart_rate_avg)
    sleep_hr = sleep_by_night.get(night)
    if sleep_hr is not None and sleep_hr > 0:
        return float(sleep_hr)
    return DEFAULT_HR_REST


def process_minute_metric(device_id: int) -> int:
    """Bins un-evaluated PPI into 1-minute average-HR buckets and persists one
    MinuteMetric per bucket (spec §7: load accumulates per minute, not per second).

    Buckets are built from PPI already ordered by time. Each minute is keyed to
    its **load day** via the dynamic boundary (``dayboundary``: the night's real
    wake, or the 08:00-style fallback while the night is unresolved — cross-day
    doc §1/§2), so load accumulates continuously across midnight and re-accumulates
    from the real wake-up. The cumulative S1/tss is carried forward per load day,
    seeded from that day's last stored MinuteMetric; the energy pressure P(t) is
    one continuous trajectory seeded from the last stored minute (§4: never reset
    at a boundary). The whole batch is written in a single commit.
    Returns the number of buckets written.
    """
    with Session(engine) as session:
        device = session.exec(select(Device).where(Device.id == device_id)).first()
        is_female = device.is_female if device else False

        # Get or initialize progress tracker for the device
        progress = session.exec(
            select(Progress)
            .where(Progress.device_id == device_id)
            .where(Progress.task == Task.MINUTE_METRIC)
        ).first()

        if not progress:
            progress = Progress(device_id=device_id, task=Task.MINUTE_METRIC)
            session.add(progress)
            session.commit()
            session.refresh(progress)

        start_time = progress.end_time
        if not start_time:
            # Limit to 1: an unbounded `order_by(time).first()` materializes the
            # entire PPI table through the ORM to read a single row (~6s on a
            # 1M-row device). The index seek with LIMIT 1 is sub-millisecond.
            earliest_ppi = session.exec(
                select(PPI)
                .where(PPI.device_id == device_id)
                .order_by(col(PPI.time).asc())
                .limit(1)
            ).first()
            # Seed 1s BELOW the first row: the fetch below is `time > start_time`
            # (the last row of a batch is the new cursor and must not be
            # re-processed), so seeding AT the first row would drop it — and its
            # whole minute bucket — forever (cross-day doc §7: no data loss).
            start_time = (
                earliest_ppi.time - timedelta(seconds=1) if earliest_ppi else datetime.min
            )

        # Fetch all PPI records newer than the last processed minutely timestamp
        unprocessed_ppi = session.exec(
            select(PPI)
            .where(PPI.device_id == device_id)
            .where(PPI.time > start_time)
            .order_by(col(PPI.time).asc())
        ).all()

        if not unprocessed_ppi:
            return 0

        # 1. Bin PPI into 1-minute average-HR buckets keyed by minute.
        #    Insertion order follows the time-ordered PPI, so it is chronological.
        buckets: dict[datetime, list[float]] = {}
        for p in unprocessed_ppi:
            if not p.hr:  # 0 / missing HR contributes no load
                continue
            minute_start = p.time.replace(second=0, microsecond=0)
            buckets.setdefault(minute_start, []).append(float(p.hr))

        if not buckets:
            progress.end_time = unprocessed_ppi[-1].time
            session.add(progress)
            session.commit()
            return 0

        # 1b. Load-day assignment (cross-day doc §1/§2): each minute keys to the
        #     dynamic boundary in effect at that moment — the night's real wake,
        #     or the 08:00-style fallback while the night is unresolved. Minute
        #     00:00–wake stays in the *previous* day (midnight only rolls the
        #     calendar label, §1); minutes from the wake on start the new day.
        #     Segments are resolved once per batch (a handful of boundary events),
        #     not once per second.
        t0 = min(buckets)
        t1 = max(buckets) + timedelta(minutes=1)
        segments = boundaries_over(session, device, t0, t1)
        involved_days = {day_at(segments, m) for m in buckets}

        # 2. Day reference values (t_d, hr_rest, hr_max) per involved day.
        summaries = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(col(DailySummary.summary_date).in_(list(involved_days)))
        ).all()
        summary_by_date = {s.summary_date: s for s in summaries}

        # 2b. RHR baseline fallback chain (P0-2): the current in-progress night
        # has no summary yet, so fall back to the most recent closed day's
        # rolling baseline, then that night's sleep-derived rest HR, then 60.
        latest_summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(col(DailySummary.rest_heart_rate_avg).isnot(None))
            .order_by(col(DailySummary.summary_date).desc())
            .limit(1)
        ).first()
        sleep_by_night: dict[date, float] = {}
        best_seconds: dict[date, int] = {}
        for s in session.exec(
            select(Sleep)
            .where(Sleep.device_id == device_id)
            .order_by(col(Sleep.time).asc())
        ).all():
            # Keyed by the record's wake date (``Sleep.night_date``, cross-day
            # doc §5) — the same key the minute buckets use. A night can hold
            # several records (main overnight + nap): the longest-sleep one that
            # carries a rest HR wins, so a later nap does not shadow it.
            if not s.heart_rate_rest:
                continue
            night = s.night_date
            if s.total_sleep_seconds > best_seconds.get(night, -1):
                best_seconds[night] = s.total_sleep_seconds
                sleep_by_night[night] = float(s.heart_rate_rest)

        # 3. Existing MinuteMetrics per day: seed the cumulative S1/tss from the
        #    last stored bucket and map by timestamp for upsert.
        existing_by_ts: dict[datetime, MinuteMetric] = {}
        last_by_day: dict[date, MinuteMetric] = {}
        for day in involved_days:
            rows = session.exec(
                select(MinuteMetric)
                .where(MinuteMetric.device_id == device_id)
                .where(MinuteMetric.night_date == day)
                .order_by(col(MinuteMetric.timestamp).asc())
            ).all()
            for r in rows:
                existing_by_ts[r.timestamp] = r
                # Seed ONLY from rows stored before the batch window: on a
                # cursor rollback (clock-skew guard) or a rekey overlap, the
                # day's newest row can sit inside or after the re-covered
                # buckets — seeding from it would double-count the day's
                # cumulative load on the upsert (audit H1).
                if r.timestamp < t0:
                    last_by_day[day] = r

        # 3b. Continuous energy trajectory seed (cross-day doc §4): P evolves
        #     from the last stored minute's pressure — one trajectory across ALL
        #     day boundaries, never reset. No stored pressure yet → P starts 0.
        #     Bounded to rows before the batch window (audit H1): on a cursor
        #     rollback the newest row can sit after the re-covered buckets, and
        #     seeding from a future minute would inflate the whole window (its
        #     negative dt_s clamps to 0 — no decay — from an endpoint state).
        last_p = session.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == device_id)
            .where(col(MinuteMetric.energy_pressure).isnot(None))
            .where(col(MinuteMetric.timestamp) < t0)
            .order_by(col(MinuteMetric.timestamp).desc())
            .limit(1)
        ).first()
        pressure = float(last_p.energy_pressure) if last_p is not None else 0.0
        prev_ts: datetime | None = last_p.timestamp if last_p is not None else None

        # 4. Walk buckets chronologically; accumulate per load day, evolve P.
        cur_day: date | None = None
        cur_s1 = 0.0
        cur_tss = 0.0
        for minute_start in sorted(buckets):
            day = day_at(segments, minute_start)
            if day != cur_day:
                last = last_by_day.get(day)
                cur_s1 = last.s1_load if last else 0.0
                cur_tss = last.tss_load if last else 0.0
                cur_day = day

            hrs = buckets[minute_start]
            avg_hr = sum(hrs) / len(hrs)

            summary = summary_by_date.get(day)
            hr_rest = _resolve_hr_rest(day, summary, latest_summary, sleep_by_night)
            if summary:
                hr_max = summary.hr_max or DEFAULT_HR_MAX
                t_d = (
                    summary.body_state_modifier_t
                    if summary.body_state_modifier_t is not None
                    else 1.0
                )
            else:
                # Chain hr_max from the most recent closed day's summary (the
                # day's own summary does not exist yet); the age-based default
                # is the last resort. ``latest_summary`` is already in scope
                # for the hr_rest fallback above — sampling it here keeps the
                # load ratio consistent with the rest of the day's minutes
                # once the day's summary lands (audit M2).
                _, hr_max = _hr_params(
                    device, [latest_summary] if latest_summary is not None else []
                )
                t_d = 1.0

            dt_s = (
                (minute_start - prev_ts).total_seconds() if prev_ts is not None else 60.0
            )
            metric, cur_s1, cur_tss, pressure = _build_minute_metric(
                device_id,
                day,
                minute_start,
                avg_hr,
                is_female,
                hr_rest,
                hr_max,
                t_d,
                cur_s1,
                cur_tss,
                pressure,
                dt_s,
            )
            prev_ts = minute_start

            existing = existing_by_ts.get(minute_start)
            if existing is not None:
                existing.heart_rate = metric.heart_rate
                existing.s1_load = metric.s1_load
                existing.tss_load = metric.tss_load
                existing.total_load = metric.total_load
                existing.total_energy = metric.total_energy
                existing.energy_pressure = metric.energy_pressure
                existing.night_date = metric.night_date
                existing.heart_rate_zone = metric.heart_rate_zone
                existing.load_delta = metric.load_delta
                existing.tss_delta = metric.tss_delta
                session.add(existing)
            else:
                session.add(metric)

        # Single commit for the whole batch (replaces the per-PPI commit).
        progress.end_time = unprocessed_ppi[-1].time
        session.add(progress)
        session.commit()

        return len(buckets)


def _is_nonsport_sample(
    activity: ActivityState, hr: float, threshold: float, strategy: str
) -> bool:
    """True when a PPI sample is non-exercise / non-sleep (§5 zone basis).

    "activity": activity in {RELAXED, LOW_ACTIVITY}; "threshold" (default):
    not a sleep state and HR below the S1 load threshold.
    """
    act = ActivityState(activity)
    if strategy == "activity":
        return act in {ActivityState.RELAXED, ActivityState.LOW_ACTIVITY}
    return not act.is_sleep and hr < threshold


def _query_ppi_window(
    session: Session, device_id: int, start: datetime, end: datetime
) -> list[PPI]:
    return list(
        session.exec(
            select(PPI)
            .where(PPI.device_id == device_id)
            .where(col(PPI.time) >= start)
            .where(col(PPI.time) < end)
            .order_by(col(PPI.time).asc())
        ).all()
    )


def _hr5min_non_sport(
    session: Session,
    device_id: int,
    window_end: datetime,
    hr_max: float,
    hr_rest: float,
    strategy: str,
) -> float | None:
    """5-min mean non-exercise/non-sleep HR ending at window_end (§6.3)."""
    threshold = LOAD_THRESHOLD_FRAC * (hr_max - hr_rest) + hr_rest
    rows = _query_ppi_window(
        session, device_id, window_end - timedelta(minutes=5), window_end
    )
    readings = [
        float(p.hr)
        for p in rows
        if p.hr and _is_nonsport_sample(p.activity, float(p.hr), threshold, strategy)
    ]
    if not readings:
        return None
    return float(np.mean(readings))


def _active_morning_time(
    session: Session, device_id: int, hour_end: datetime
) -> datetime:
    """Morning start of the active waking period (spec §5: "from the moment the
    morning status was obtained"). Proxied as the end of the most recent
    is_sleep window before ``hour_end`` (the last wake); falls back to local
    midnight when no preceding sleep window exists."""
    wake = session.exec(
        select(WindowMetric.window_end)
        .where(WindowMetric.device_id == device_id)
        .where(col(WindowMetric.is_sleep).is_(True))
        .where(col(WindowMetric.window_end) <= hour_end)
        .order_by(col(WindowMetric.window_end).desc())
    ).first()
    if wake is None:
        return datetime.combine(hour_end.date(), datetime.min.time())
    return wake


def _zone_hours(
    session: Session,
    device_id: int,
    window_start: datetime,
    window_end: datetime,
    hr_max: float,
    hr_rest: float,
    baseline: float,
    std: float,
    strategy: str,
) -> tuple[float, float, float, float]:
    """Hours of non-exercise/non-sleep HR in each RHR zone (§5).

    Returns (t1, t2, t3, t4): t1 = HR<baseline, t2 = HR>baseline,
    t3 = HR<baseline-std, t4 = HR>baseline+std. PPI is ~1Hz, so sample counts
    convert to hours by dividing by 3600.
    """
    threshold = LOAD_THRESHOLD_FRAC * (hr_max - hr_rest) + hr_rest
    rows = _query_ppi_window(session, device_id, window_start, window_end)
    below = above = below_lo = above_hi = 0
    for p in rows:
        hr = float(p.hr)
        if hr <= 0 or not _is_nonsport_sample(p.activity, hr, threshold, strategy):
            continue
        if hr < baseline:
            below += 1
        if hr > baseline:
            above += 1
        if hr < baseline - std:
            below_lo += 1
        if hr > baseline + std:
            above_hi += 1
    per_hour = 1.0 / 3600.0
    return (
        below * per_hour,
        above * per_hour,
        below_lo * per_hour,
        above_hi * per_hour,
    )


def process_hourly_status(device_id: int) -> int:
    """Compute and store the current hour's dynamic status snapshot (§5 / §6.3).

    Gated on the hour boundary: only the hour of the latest PPI is snapshotted,
    and only when its hour bucket is newer than the device's last HourlyStatus
    (the 10s worker re-runs this every loop). It restarts from the frozen morning
    status each hour, so no prior-hour penalty carries over. Returns the number of
    new HourlyStatus rows written (0 or 1).
    """
    with Session(engine) as session:
        latest = session.exec(
            select(PPI.time)
            .where(PPI.device_id == device_id)
            .order_by(col(PPI.time).desc())
        ).first()
        if latest is None:
            return 0
        hour_end = latest.replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
        hour_start = hour_end - timedelta(hours=1)

        # Hour-boundary gate: skip if this hour is already snapshotted.
        last_hour = session.exec(
            select(HourlyStatus.hour_start)
            .where(HourlyStatus.device_id == device_id)
            .order_by(col(HourlyStatus.hour_start).desc())
        ).first()
        if last_hour is not None and last_hour >= hour_start:
            return 0

        # Morning status source: the most recent DailySummary.
        daily = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .order_by(col(DailySummary.summary_date).desc())
        ).first()
        if daily is None or daily.status_score is None:
            return 0
        morning_status = daily.status_morning or daily.status_score
        rhr_today = daily.rest_heart_rate_avg or DEFAULT_HR_REST

        recent = list(
            session.exec(
                select(DailySummary)
                .where(DailySummary.device_id == device_id)
                .order_by(col(DailySummary.summary_date).desc())
                .limit(7)
            ).all()
        )
        baselines = _compute_rolling_baselines(recent)
        is_temporary = daily.is_temporary_algorithm or baselines["rhr_avg"] is None

        device = session.exec(select(Device).where(Device.id == device_id)).first()
        _, hr_max = _hr_params(device, recent)
        strategy = NON_SPORT_STRATEGY

        t1 = t2 = t3 = t4 = 0.0
        hr_5min = None
        is_sleep_or_exercise = False
        if not is_temporary:
            # Formal §5: time-in-zone from the active-day morning (wake) to now.
            window_start = _active_morning_time(session, device_id, hour_end)
            # Spec §5 baseline is the non-sport/non-sleep HR (§基准值
            # non_SportSleepHR), not the resting HR; fall back to RHR when the
            # non-sport baseline is unavailable.
            ns_avg = baselines["nonsport_hr_avg"]
            baseline = ns_avg if ns_avg is not None else baselines["rhr_avg"]
            t1, t2, t3, t4 = _zone_hours(
                session,
                device_id,
                window_start,
                hour_end,
                hr_max,
                rhr_today,
                baseline,
                baselines["nonsport_hr_std"] or 0.0,
                strategy,
            )
            is_sleep_or_exercise = t1 + t2 + t3 + t4 == 0.0
            adjustment = 5 * (t1 - t2) + 10 * (t3 - t4)
        else:
            # Temporary §6.3: 5-min HR vs today's RHR; sleep/exercise/missing -> 0.
            hr_5min = _hr5min_non_sport(
                session, device_id, hour_end, hr_max, rhr_today, strategy
            )
            if hr_5min is None:
                is_sleep_or_exercise = True
                adjustment = 0
            elif hr_5min > rhr_today + 40:
                adjustment = -5
            elif hr_5min > rhr_today + 20:
                adjustment = -2
            else:
                adjustment = 0

        # §6.3 clamps the temporary hourly status to [30, 90]. The formal §5
        # status is clamped to the UI range [0, 100] (F-10), matching the
        # clamped daily formal status_score it starts from.
        raw_status = int(morning_status + adjustment)
        current_status = (
            int(np.clip(raw_status, 30, 90))
            if is_temporary
            else int(np.clip(raw_status, 0, 100))
        )

        existing = session.exec(
            select(HourlyStatus)
            .where(HourlyStatus.device_id == device_id)
            .where(HourlyStatus.hour_start == hour_start)
        ).first()
        if existing:
            existing.morning_status = morning_status
            existing.current_status = current_status
            existing.t1, existing.t2, existing.t3, existing.t4 = t1, t2, t3, t4
            existing.hr_5min_avg = hr_5min
            existing.is_sleep_or_exercise = is_sleep_or_exercise
            existing.is_temporary = is_temporary
            snapshot = existing
        else:
            snapshot = HourlyStatus(
                device_id=device_id,
                hour_start=hour_start,
                morning_status=morning_status,
                current_status=current_status,
                t1=t1,
                t2=t2,
                t3=t3,
                t4=t4,
                hr_5min_avg=hr_5min,
                is_sleep_or_exercise=is_sleep_or_exercise,
                is_temporary=is_temporary,
            )
            session.add(snapshot)

        # Reflect the latest adjusted value on the daily summary.
        daily.status_current = current_status
        session.add(daily)
        session.commit()
        session.refresh(snapshot)
        return 1


def process_daily_summary_pipeline(device_id: int) -> int:
    """
    Computes daily summaries day-by-day from the earliest available PPI up to
    the device's current **load day** (``dayboundary``: wake-anchored, cross-day
    doc §1/§2 — not the server calendar date).

    The cursor loop processes each past day once (summary or not, so a genuinely
    empty night does not stall later days) and leaves the cursor at the last
    closed day. The *open* (current) load day is recomputed on every pass,
    independent of the cursor: its data still arrives after local midnight, and
    freezing it at a 00:00 (empty) snapshot is what previously left an active
    device with a zeroed ``/go`` forever.

    Finalization is **deferred** (cross-day doc §1): a day is no longer frozen
    ~10 s after midnight — its minutes keep arriving until the day's boundary
    (wake / fallback) passes, and ``finalize_daily_summaries`` closes days whose
    boundary has passed, re-finalizing when new minutes landed and repairing the
    ATL/CTL chain after any total changed.
    """
    with Session(engine) as session:
        device = session.exec(select(Device).where(Device.id == device_id)).first()

        # 1. Fetch or initialize progress tracker for the DAILY_SUMMARY task
        progress = session.exec(
            select(Progress)
            .where(Progress.device_id == device_id)
            .where(Progress.task == Task.DAILY_SUMMARY)
        ).first()

        # Find the absolute earliest PPI date for this device as our baseline start.
        # Limit to 1: an unbounded `order_by(time).first()` materializes the entire
        # PPI table through the ORM to read one row (~6s on a 1M-row device); the
        # index seek with LIMIT 1 is sub-millisecond. Runs every worker cycle.
        earliest_ppi = session.exec(
            select(PPI)
            .where(PPI.device_id == device_id)
            .order_by(col(PPI.time).asc())
            .limit(1)
        ).first()

        if not earliest_ppi:
            return 0  # No PPI data available yet to form summaries

        earliest_date = resolve_boundary(session, device, earliest_ppi.time).day

        if not progress:
            start_date = earliest_date
            progress = Progress(
                device_id=device_id,
                task=Task.DAILY_SUMMARY,
                # end_time holds the last fully-processed local midnight
                end_time=datetime(start_date.year, start_date.month, start_date.day)
                - timedelta(days=1),
            )
            session.add(progress)
            session.commit()
            session.refresh(progress)

        last_processed_dt = progress.end_time or datetime(
            earliest_date.year, earliest_date.month, earliest_date.day
        ) - timedelta(days=1)
        last_processed_date = last_processed_dt.date()

        # The day axis is the *load* day (wake-anchored), not the calendar date
        # (cross-day doc §1/§2).
        today = resolve_load_day(session, device, datetime.now()).day
        target_date = last_processed_date + timedelta(days=1)

        processed_count = 0
        # Closed days: process each once and advance the cursor past it whether or
        # not a summary was produced, so a genuinely empty night does not stall
        # later days. Finalization is deferred to finalize_daily_summaries below
        # (a closed *calendar* day is not a closed *load* day until its boundary
        # passes — cross-day doc §1).
        while target_date < today:
            if process_daily_summary(device_id, target_date) is not None:
                processed_count += 1
            # Advance progress cursor (naive local midnight, matches storage)
            progress.end_time = datetime(
                target_date.year, target_date.month, target_date.day
            )
            session.add(progress)
            session.commit()
            target_date += timedelta(days=1)

        # Open (current) load day: recompute a rolling summary every cycle,
        # independent of the cursor, so data arriving after local midnight is
        # reflected and a mid-day-starting device is not frozen at its empty
        # 00:00 snapshot. The cursor stays at the last *closed* day, so the day
        # is closed+finalized once its boundary passes.
        if process_daily_summary(device_id, today) is not None:
            processed_count += 1

        # §7 late sync: a day whose data arrived after the cursor passed it
        # (multi-day offline, re-synced by actual event time) still needs its
        # summary row — create rows for recent closed days that have minute
        # data but no summary.
        _ensure_late_day_summaries(session, device, device_id, today)

        # Deferred finalize pass: close days whose boundary passed, re-finalize
        # changed days, repair the ATL/CTL chain.
        finalize_daily_summaries(device_id)

        return processed_count


def _ensure_late_day_summaries(
    session: Session, device: Device | None, device_id: int, today: date
) -> None:
    """Cross-day doc §7: 「用户多天未同步设备，重新同步后需要按照数据实际发生的
    时间恢复所有记录」— the per-minute stage backfills MinuteMetrics for late
    data, but a day the DAILY_SUMMARY cursor passed while empty would never get
    its summary row. Create rows for recent closed days that have minutes but no
    summary (bounded lookback; the finalize pass then closes them)."""
    since = today - timedelta(days=REKEY_LOOKBACK_DAYS)
    summarized = set(
        session.exec(
            select(DailySummary.summary_date)
            .where(DailySummary.device_id == device_id)
            .where(col(DailySummary.summary_date) >= since)
            .where(col(DailySummary.summary_date) < today)
        ).all()
    )
    with_minutes = {
        row
        for row in session.exec(
            select(MinuteMetric.night_date)
            .where(MinuteMetric.device_id == device_id)
            .where(col(MinuteMetric.night_date) >= since)
            .where(col(MinuteMetric.night_date) < today)
            .distinct()
        ).all()
    }
    for day in sorted(with_minutes - summarized):
        process_daily_summary(device_id, day)


def _finalize_one_day(device_id: int, target_date: date, force: bool = False) -> None:
    """Closes a single load day: total load/tss from per-minute deltas, the
    energy F_d snapshot, and the ATL/CTL/TSB chain.

    Idempotent, and **re-finalizable** (cross-day doc §1): a day already
    finalized is skipped only when its minutes have not changed since
    (``last_valid_energy_ts`` == the latest minute's timestamp). Minutes that
    land after the calendar midnight but before the day's *boundary* (the 00:00
    → wake window) trigger a re-finalize, so the day total finally includes
    them — the old code froze the day at midnight and dropped that load.
    ``force=True`` re-finalizes unconditionally (ATL/CTL chain repair after an
    earlier day's total changed).

    Energy (cross-day doc §4): ``energy_end_f`` is the continuous trajectory's
    value at the day's last valid minute (``MinuteMetric.total_energy``), not a
    day-end rebase — ``F = FIRST_ENERGY − 0.5·T_d·sigmoid(P)`` with P decayed
    and loaded minute by minute.

    Spec §8 data-missing rule: a day with no load data is *incomplete* — it is
    flagged via ``energy_incomplete`` and its ``energy_end_f`` / ``total_load`` /
    ``total_tss`` are left None so the day is excluded from the rolling chains,
    with no 0-substitution. It is re-attempted on later runs until a valid F_d
    can be produced.
    """
    with Session(engine) as session:
        summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(DailySummary.summary_date == target_date)
        ).first()
        if not summary:
            return

        minutes = session.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == device_id)
            .where(MinuteMetric.night_date == target_date)
            .order_by(col(MinuteMetric.timestamp).asc())
        ).all()

        # Incomplete day: no load data → flag it and leave F_d / total_load / total_tss
        # unset so the day is excluded from the chains.
        if not minutes:
            summary.energy_incomplete = True
            summary.energy_end_f = None
            summary.total_load = None
            summary.total_tss = None
            summary.last_valid_energy_ts = None
            session.add(summary)
            session.commit()
            return

        last_ts = minutes[-1].timestamp
        if (
            not force
            and summary.total_load is not None
            and summary.last_valid_energy_ts == last_ts
        ):
            return  # finalized against the current minutes — nothing changed

        total_load = sum((m.load_delta for m in minutes), 0.0)
        total_tss = sum((m.tss_delta for m in minutes), 0.0)

        # Continuous energy snapshot at the last valid minute (§4).
        f_d = max(0.0, min(1.0, minutes[-1].total_energy / 100.0))

        past = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(DailySummary.summary_date < target_date)
            .where(col(DailySummary.atl).isnot(None))
            .order_by(col(DailySummary.summary_date).desc())
            .limit(1)
        ).first()
        prev_atl = past.atl if past and past.atl is not None else ATL_DEFAULT
        prev_ctl = past.ctl if past and past.ctl is not None else CTL_DEFAULT
        atl = prev_atl + (total_load - prev_atl) / ATL_WINDOW
        ctl = prev_ctl + (total_load - prev_ctl) / CTL_WINDOW

        summary.total_load = total_load
        summary.total_tss = total_tss
        summary.energy_end_f = f_d
        summary.atl = atl
        summary.ctl = ctl
        summary.tsb = atl - ctl
        summary.energy_incomplete = False
        summary.last_valid_energy_ts = last_ts
        # Golden-window text refreshed from this day's finalized state (§4).
        summary.supercomp_time = _supercomp_text(atl, ctl, atl - ctl)
        session.add(summary)
        session.commit()


def finalize_daily_summaries(device_id: int) -> int:
    """Close and finalize every load day whose boundary has passed.

    A day is *closed* when the current load day (``dayboundary``, wake-anchored)
    has moved past it — not when the calendar date rolls (§1): between midnight
    and the user's wake-up the day is still open and keeps accumulating. Days
    whose minutes changed since the last finalize are re-finalized; when any
    total changed, the ATL/CTL chain is re-finalized (forced) for all later
    closed days so the EMAs never inherit a stale total.
    """
    with Session(engine) as session:
        device = session.exec(select(Device).where(Device.id == device_id)).first()
        cur_day = resolve_load_day(session, device, datetime.now()).day
        since = cur_day - timedelta(days=REKEY_LOOKBACK_DAYS)
        summaries = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(col(DailySummary.summary_date) >= since)
            .where(col(DailySummary.summary_date) < cur_day)
            .order_by(col(DailySummary.summary_date).asc())
        ).all()

        count = 0
        changed_from: date | None = None
        for s in summaries:
            day = s.summary_date
            last_ts = session.exec(
                select(func.max(MinuteMetric.timestamp))
                .where(MinuteMetric.device_id == device_id)
                .where(MinuteMetric.night_date == day)
            ).first()
            if last_ts is None:
                # No minutes: the day can only be flagged incomplete — once.
                # Re-finalizing an already-flagged day every cycle kept it
                # "stale" forever (total_load stays None), churning the whole
                # later-day finalize chain on every worker pass (audit L1).
                # When minutes do arrive, the branch below picks the day up.
                stale = not s.energy_incomplete
            else:
                stale = s.total_load is None or s.last_valid_energy_ts != last_ts
            if stale:
                _finalize_one_day(device_id, day)
                count += 1
                if changed_from is None or day < changed_from:
                    changed_from = day

        # Chain repair: an earlier day's total changed → later days' ATL/CTL/TSB
        # (and golden-window text) are stale even though their own minutes are not.
        if changed_from is not None:
            for s in summaries:
                if s.summary_date > changed_from:
                    _finalize_one_day(device_id, s.summary_date, force=True)
        return count


# ---------------------------------------------------------------------------
# Re-key stage (cross-day doc §3: recalculate from the real wake time)
# ---------------------------------------------------------------------------


def rekey_minutes(
    session: Session,
    device: Device | None,
    device_id: int,
    t0: datetime,
    t1: datetime,
) -> tuple[set[date], date]:
    """Re-key and rebuild every MinuteMetric in ``[t0, t1)`` against the
    *currently resolved* load-day boundaries.

    When a night's main Sleep record settles (or the user confirms a wake), the
    minutes processed before that moment were keyed under the provisional
    boundary (08:00-style fallback / keep-waiting). This rebuilds the range from
    raw PPI: each minute is deleted and re-inserted under the day the live
    boundary resolution assigns to it, with the per-day cumulative S1/tss and
    the continuous energy pressure recomputed. Returns ``(affected_days,
    prior_day)`` where ``prior_day`` is the day the range's first moment belonged
    to before the rebuild (its totals gain/lose minutes → re-finalize from there).

    Idempotent: the rebuild is a pure function of the PPI + current records.
    """
    # Floor to the minute: deletion and the walk must cover the same whole
    # minutes (a mid-minute t0 would leave a stale row the rebuild then
    # re-inserts → unique violation).
    t0 = t0.replace(second=0, microsecond=0)
    segments = boundaries_over(session, device, t0, t1)
    prior_day = segments[0][1].day

    # Seed the continuous pressure trajectory from the last stored minute
    # before t0 (§4: one trajectory across boundaries, never reset).
    last_p = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(col(MinuteMetric.energy_pressure).isnot(None))
        .where(col(MinuteMetric.timestamp) < t0)
        .order_by(col(MinuteMetric.timestamp).desc())
        .limit(1)
    ).first()
    pressure = float(last_p.energy_pressure) if last_p is not None else 0.0
    prev_ts: datetime | None = last_p.timestamp if last_p is not None else None

    # Delete every row in the range, whatever night_date it currently carries
    # (the rebuild re-keys them), then re-walk the raw PPI.
    stale_rows = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(col(MinuteMetric.timestamp) >= t0)
        .where(col(MinuteMetric.timestamp) < t1)
    ).all()
    for r in stale_rows:
        session.delete(r)
    session.flush()

    # Reference values for every day the range can touch (a superset of the
    # days that actually have PPI — at most the range's length).
    last_day = segments[-1][1].day
    range_days = [
        prior_day + timedelta(days=i)
        for i in range((last_day - prior_day).days + 1)
    ]
    summaries = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(col(DailySummary.summary_date).in_(range_days))
    ).all()
    summary_by_date = {s.summary_date: s for s in summaries}
    latest_summary = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(col(DailySummary.rest_heart_rate_avg).isnot(None))
        .order_by(col(DailySummary.summary_date).desc())
        .limit(1)
    ).first()
    sleep_by_night: dict[date, float] = {}
    best_seconds: dict[date, int] = {}
    for s in session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .order_by(col(Sleep.time).asc())
    ).all():
        if not s.heart_rate_rest:
            continue
        night = s.night_date
        if s.total_sleep_seconds > best_seconds.get(night, -1):
            best_seconds[night] = s.total_sleep_seconds
            sleep_by_night[night] = float(s.heart_rate_rest)

    # Cumulative seed: only the day t0 falls inside can have rows before t0
    # (every later day's rows start after their boundary, which is >= t0, and
    # were just deleted — those days re-accumulate from 0).
    seed_row = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(MinuteMetric.night_date == prior_day)
        .where(col(MinuteMetric.timestamp) < t0)
        .order_by(col(MinuteMetric.timestamp).desc())
        .limit(1)
    ).first()

    is_female = device.is_female if device else False
    cur_day: date | None = None
    cur_s1 = seed_row.s1_load if seed_row else 0.0
    cur_tss = seed_row.tss_load if seed_row else 0.0
    affected: set[date] = set()

    # Walk the PPI in day-sized slices: a rebuild range can span the whole
    # lookback window (migration / long-offline backlog), and materializing
    # weeks of 1 Hz PPI at once would blow memory. Minute buckets are aligned
    # to the minute, so midnight-aligned slices never split a bucket.
    slice_start = t0.replace(second=0, microsecond=0)
    while slice_start < t1:
        slice_end = min(
            (slice_start + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            ),
            t1,
        )
        ppis = session.exec(
            select(PPI)
            .where(PPI.device_id == device_id)
            .where(col(PPI.time) >= slice_start)
            .where(col(PPI.time) < slice_end)
            .order_by(col(PPI.time).asc())
        ).all()
        buckets: dict[datetime, list[float]] = {}
        for p in ppis:
            if not p.hr:
                continue
            buckets.setdefault(
                p.time.replace(second=0, microsecond=0), []
            ).append(float(p.hr))

        for minute_start in sorted(buckets):
            day = day_at(segments, minute_start)
            affected.add(day)
            if day != cur_day:
                # A fresh day re-accumulates from its boundary; only prior_day
                # carries a pre-t0 cumulative seed.
                if day == prior_day and seed_row is not None:
                    cur_s1 = seed_row.s1_load
                    cur_tss = seed_row.tss_load
                else:
                    cur_s1 = 0.0
                    cur_tss = 0.0
                cur_day = day

            hrs = buckets[minute_start]
            avg_hr = sum(hrs) / len(hrs)
            summary = summary_by_date.get(day)
            hr_rest = _resolve_hr_rest(day, summary, latest_summary, sleep_by_night)
            if summary:
                hr_max = summary.hr_max or DEFAULT_HR_MAX
                t_d = (
                    summary.body_state_modifier_t
                    if summary.body_state_modifier_t is not None
                    else 1.0
                )
            else:
                # Chain hr_max from the most recent closed day's summary (same
                # rule as the incremental minute path — audit M2).
                _, hr_max = _hr_params(
                    device, [latest_summary] if latest_summary is not None else []
                )
                t_d = 1.0

            dt_s = (
                (minute_start - prev_ts).total_seconds() if prev_ts is not None else 60.0
            )
            metric, cur_s1, cur_tss, pressure = _build_minute_metric(
                device_id,
                day,
                minute_start,
                avg_hr,
                is_female,
                hr_rest,
                hr_max,
                t_d,
                cur_s1,
                cur_tss,
                pressure,
                dt_s,
            )
            prev_ts = minute_start
            session.add(metric)
        slice_start = slice_end

    session.commit()
    return affected, prior_day


def process_rekey(device_id: int) -> int:
    """Worker stage: re-key minutes processed under a provisional boundary once
    the real wake time is known (cross-day doc §3).

    Trigger: a settled main Sleep wake (or manual wake confirmation) newer than
    the ``REKEY`` watermark — e.g. the device synced the night's summary at 9am
    for a 5am wake, so the 6am run processed under the 08:00 fallback must move
    into the new day. Also fires after any sleep-record change or wake
    confirmation (``dayboundary.request_rekey`` rewinds the watermark). The
    rebuild range is capped to ``REKEY_LOOKBACK_DAYS`` so a long-offline backlog
    cannot stall one worker cycle; affected days get their summaries recomputed
    and their finalize chain (ATL/CTL/TSB + golden-window text) re-run.
    Returns the number of days recomputed (0 when nothing is pending).
    """
    with Session(engine) as session:
        device = session.exec(select(Device).where(Device.id == device_id)).first()
        if device is None:
            return 0
        wakes = pending_rekey_wakes(session, device_id)
        if not wakes:
            return 0

        now = datetime.now()
        # Floor to the minute so a boundary landing mid-minute does not leave a
        # half-rebuilt bucket behind (the rebuild deletes whole minutes).
        t0 = wakes[0].replace(second=0, microsecond=0)
        t0 = max(t0, now - timedelta(days=REKEY_LOOKBACK_DAYS))
        t1 = now + timedelta(hours=1)

        affected, prior_day = rekey_minutes(session, device, device_id, t0, t1)

        # Recompute the summaries of every day whose minutes moved, then force
        # the finalize chain from the earliest affected day onward.
        recompute_days = sorted(affected | {prior_day})
        for day in recompute_days:
            process_daily_summary(device_id, day)
        cur_day = resolve_load_day(session, device, now).day
        chain_from = min(recompute_days)
        if chain_from < cur_day:
            rows = session.exec(
                select(DailySummary.summary_date)
                .where(DailySummary.device_id == device_id)
                .where(col(DailySummary.summary_date) >= chain_from)
                .where(col(DailySummary.summary_date) < cur_day)
                .order_by(col(DailySummary.summary_date).asc())
            ).all()
            for day in rows:
                _finalize_one_day(device_id, day, force=True)

        set_rekey_watermark(session, device_id, wakes[-1])
        return len(recompute_days)


# ---------------------------------------------------------------------------
# Sport-session stage (cross-day doc §6: complete cross-midnight records)
# ---------------------------------------------------------------------------


def _detect_sessions(rows: list[MinuteMetric]) -> list[SportSession]:
    """Contiguous runs of exercise minutes (``tss_delta > 0`` — HR above the
    45%-HRR load threshold) with at most ``SPORT_SESSION_GAP_MIN`` idle minutes
    between active ones, kept when the run holds at least
    ``SPORT_SESSION_MIN_MIN`` active minutes. A run crossing midnight (or any
    load-day boundary) is ONE session — the per-minute deltas already attribute
    each minute's load to its own day cycle, so nothing is double-counted."""
    gap = timedelta(minutes=SPORT_SESSION_GAP_MIN)
    sessions: list[SportSession] = []
    run: list[MinuteMetric] = []
    last_active: datetime | None = None

    def flush() -> None:
        nonlocal run, last_active
        if len(run) >= SPORT_SESSION_MIN_MIN:
            sessions.append(
                SportSession(
                    device_id=run[0].device_id,
                    start=run[0].timestamp,
                    end=run[-1].timestamp + timedelta(minutes=1),
                    minutes=len(run),
                    total_load=sum((m.load_delta for m in run), 0.0),
                    total_tss=sum((m.tss_delta for m in run), 0.0),
                    peak_hr=max(
                        (m.heart_rate for m in run if m.heart_rate is not None),
                        default=None,
                    ),
                    updated_at=datetime.now(),
                )
            )
        run = []
        last_active = None

    for m in rows:
        if (m.tss_delta or 0.0) <= 0.0:
            continue
        if run and last_active is not None and (m.timestamp - last_active) > gap:
            flush()
        run.append(m)
        last_active = m.timestamp
    flush()
    return sessions


def process_sport_sessions(device_id: int) -> int:
    """Worker stage: detect exercise sessions from the MinuteMetric load curve
    (cross-day doc §6). Incremental via the ``SPORT_SESSION`` cursor: when new
    minutes exist, the recent window (cursor → now, capped) is re-detected and
    sessions overlapping it are replaced. Sessions are contiguous MinuteMetric
    spans, so one ride across midnight stays one record. Returns the number of
    sessions written in the window.
    """
    with Session(engine) as session:
        progress = session.exec(
            select(Progress)
            .where(Progress.device_id == device_id)
            .where(Progress.task == Task.SPORT_SESSION)
        ).first()
        max_ts = session.exec(
            select(func.max(MinuteMetric.timestamp)).where(
                MinuteMetric.device_id == device_id
            )
        ).first()
        if max_ts is None:
            return 0
        cursor = progress.end_time if progress else None
        if cursor is not None and max_ts <= cursor:
            return 0

        window_start = (
            cursor
            if cursor is not None
            else max_ts - timedelta(days=SPORT_SESSION_WINDOW_DAYS)
        )
        window_start = max(window_start, max_ts - timedelta(days=30))
        window_end = max_ts + timedelta(minutes=1)
        # Extend the window backwards over any session reaching into it
        # (end >= window_start): an in-progress ride must be re-detected as ONE
        # contiguous span from its true start, never as a new fragment per
        # cycle (§6: one ride = one record). Without this the cursor's window
        # starts mid-ride, the ride's earlier half is never seen again, and
        # every cycle with >= SPORT_SESSION_MIN_MIN new exercise minutes
        # appends another overlapping fragment while the original survives
        # (its start is outside the delete window) — audit H3.
        touching = session.exec(
            select(SportSession)
            .where(SportSession.device_id == device_id)
            .where(col(SportSession.end) >= window_start)
            .order_by(col(SportSession.start).asc())
        ).all()
        if touching and touching[0].start < window_start:
            window_start = max(touching[0].start, max_ts - timedelta(days=30))

        rows = session.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == device_id)
            .where(col(MinuteMetric.timestamp) >= window_start)
            .where(col(MinuteMetric.timestamp) < window_end)
            .order_by(col(MinuteMetric.timestamp).asc())
        ).all()
        detected = _detect_sessions(rows)

        # Replace sessions OVERLAPPING the re-detected window — not just those
        # starting inside it: a session in progress when the cursor advanced
        # starts before window_start and must be replaced by the full-span
        # re-detection, or it survives alongside its own fragments (audit H3).
        old = session.exec(
            select(SportSession)
            .where(SportSession.device_id == device_id)
            .where(col(SportSession.start) < window_end)
            .where(col(SportSession.end) >= window_start)
        ).all()
        for s in old:
            session.delete(s)
        session.flush()
        for s in detected:
            session.add(s)

        if progress is None:
            progress = Progress(device_id=device_id, task=Task.SPORT_SESSION)
        progress.end_time = max_ts
        session.add(progress)
        session.commit()
        return len(detected)

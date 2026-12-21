"""Recovery score — docs/BOOM_恢复分数计算说明_完整版.docx.

    Recovery = clip[(Sbase + Δtrend) × Ksleep × Kdebt, 0, 100]   (§8)
    Sbase    = 0.70 × Sphys + 0.30 × Sprocess                    (§4/§5/§8)
    Sphys    = 0.55 × SHRV + 0.45 × SHR                          (§4)
    Sprocess = 0.65 × Sratio + 0.20 × Scontinuity + 0.15 × Shigh (§5)

Every sub-score maps a personal Z deviation onto ``clip(75 ± 25 × Z, 0, 100)``
against a 28-night rolling baseline (μ = median, σ = 1.4826 × MAD, floored at
σmin — §3). Sleep sufficiency (Ksleep, §6.2) and the cumulative sleep debt
(Kdebt, §6.3) multiply the trend-corrected base; insufficient data yields
``None`` (never 0 — §8).

Timing: a night's score needs the *settled* night (the ``Sleep`` record lands
at wake-up, ~07:00), while ``process_daily_summary`` freezes a day ~10 s after
local midnight. The score therefore runs as its own worker stage
(:func:`process_recovery_scores`) over settled nights, guarded by
``recovery_computed_at`` — not inside the daily summary.

Stage design notes
------------------
* The sleep-debt chain is **replayed statelessly** from the device's ``Sleep``
  records on every run (chronological, D_t = max(0, 0.70·D_{t-1} + Tneed −
  Tsleep)), so a recomputed night can never inherit a stale debt. A night with
  no Sleep record is skipped entirely — the debt carries across the gap
  unchanged: §10 forbids counting device-offline time as sleep debt, and
  decaying it would fabricate recovery the same way.
* A night is recomputed when ``recovery_computed_at`` is unset or older than
  the night's ``Sleep.time`` / latest ``WindowMetric.window_end`` (new data,
  re-upload). In-place value corrections that move no timestamp are not
  detected — same tradeoff as the rest of the watermarked pipeline.
* Baselines / trend read the per-night ``recovery_*_val`` columns off prior
  ``DailySummary`` rows and always exclude the night itself (§3.1).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise

import numpy as np
from sqlalchemy import func
from sqlmodel import Session, col, select

from newboom.config import (
    DEFAULT_SLEEP_TARGET_H,
    NIGHT_START_HOUR,
    RECOVERY_BASE_PHYS_WEIGHT,
    RECOVERY_BASE_PROCESS_WEIGHT,
    RECOVERY_BASELINE_DAYS,
    RECOVERY_CENTRAL_MINUTE_S,
    RECOVERY_COVERAGE_MIN,
    RECOVERY_DEBT_DECAY,
    RECOVERY_DEBT_K_FLOOR,
    RECOVERY_DEBT_RATE,
    RECOVERY_MAD_SCALE,
    RECOVERY_MIN_NIGHTS,
    RECOVERY_PHYS_HR_WEIGHT,
    RECOVERY_PHYS_HRV_WEIGHT,
    RECOVERY_PROCESS_CONTINUITY_WEIGHT,
    RECOVERY_PROCESS_HIGH_WEIGHT,
    RECOVERY_PROCESS_RATIO_WEIGHT,
    RECOVERY_SCORE_CENTER,
    RECOVERY_SCORE_SCALE,
    RECOVERY_SIGMA_MIN_CONTINUITY,
    RECOVERY_SIGMA_MIN_HR,
    RECOVERY_SIGMA_MIN_LNRSSD,
    RECOVERY_SIGMA_MIN_RATIO,
    RECOVERY_SLEEP_K_EXP,
    RECOVERY_TREND_GAIN,
    RECOVERY_TREND_LONG_DAYS,
    RECOVERY_TREND_MAX,
    RECOVERY_TREND_MIN,
    RECOVERY_TREND_SHORT_DAYS,
    RECOVERY_TRIAL_NIGHTS,
)
from newboom.database import engine
from newboom.model import (
    PPI,
    ActivityState,
    DailySummary,
    Device,
    Sleep,
    WindowMetric,
    WindowState,
)

logger = logging.getLogger("newboom.boom_recovery")

# PPI activity values that count as sleep (for the night's mean sleep HR).
# Must be enum members, not raw ints: the column's IntEnum bind processor does
# not match plain integers in an IN clause.
_SLEEP_ACTIVITIES = [
    ActivityState.DEEP_SLEEP,
    ActivityState.LIGHT_SLEEP,
    ActivityState.OTHER_SLEEP,
]

# Episode gap tolerance (§5.2): a time jump bigger than this between two
# consecutive low-LF/HF windows breaks the episode (same 1.8× rule as the
# recovery_v0.6 reference).
_GAP_TOLERANCE = 1.8


# ---------------------------------------------------------------------------
# Pure math (§3, §4-§8) — no DB access, unit-testable in isolation
# ---------------------------------------------------------------------------


def round_half_up(x: float) -> int:
    """四舍五入 (§8): half away from zero. Python's banker's ``round`` would
    turn the doc's 36.5 → 36; the doc's own scenario table needs 36.5 → 37."""
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


def mad_baseline(values: list[float]) -> tuple[float, float] | None:
    """§3.1: (μ = median, σ = 1.4826 × MAD). ``None`` when no values."""
    if not values:
        return None
    arr = np.asarray(values, dtype=float)
    mu = float(np.median(arr))
    mad = float(np.median(np.abs(arr - mu)))
    return mu, RECOVERY_MAD_SCALE * mad


def z_score(value: float, mu: float, sigma: float, sigma_min: float) -> float:
    """§3.1: Z = (X − μ) / max(σ, σmin) — the σmin floor keeps tiny history
    swings from exploding Z into huge score moves."""
    scale = max(sigma, sigma_min)
    if scale <= 0:
        return 0.0
    return (value - mu) / scale


def subscore(z: float, higher_is_better: bool = True) -> float:
    """§4/§5 mapping: clip(75 ± 25 × Z, 0, 100)."""
    signed = z if higher_is_better else -z
    return float(np.clip(RECOVERY_SCORE_CENTER + RECOVERY_SCORE_SCALE * signed, 0.0, 100.0))


def k_sleep(tsleep_h: float, tneed_h: float) -> float:
    """§6.2: Ksleep = min(1, Tsleep / Tneed) ** 0.8 — a *multiplier*, so sleep
    shortfall can never be offset by high physiological scores."""
    if tsleep_h <= 0:
        return 0.0
    if tneed_h <= 0:
        return 1.0
    return min(1.0, tsleep_h / tneed_h) ** RECOVERY_SLEEP_K_EXP


def sleep_debt_update(prev_debt_h: float, tneed_h: float, tsleep_h: float) -> float:
    """§6.3: D_t = max(0, 0.70 × D_{t-1} + Tneed − Tsleep). Oversleeping pays
    the debt down; the result is what the *next* night's Kdebt reads."""
    return max(0.0, RECOVERY_DEBT_DECAY * prev_debt_h + tneed_h - tsleep_h)


def k_debt(debt_h: float) -> float:
    """§6.3: Kdebt = max(0.85, exp(−0.03 × D_{t-1})) — the *previous* night's
    debt, so tonight's own shortfall is not double-counted."""
    return max(RECOVERY_DEBT_K_FLOOR, math.exp(-RECOVERY_DEBT_RATE * debt_h))


def continuity_score(durations_s: list[float]) -> float | None:
    """§5.2: C = Σdⱼ² / Σdⱼ over low-LF/HF episode lengths (dⱼ in minutes) —
    a duration-weighted mean segment length. One 180-min block and thirty 6-min
    blocks both total 180 min but give C = 180 vs C = 6. ``None`` when there is
    no episode time at all; 0.0 is never produced here (the caller passes the
    list only when valid frequency time exists)."""
    total_s = sum(durations_s)
    if total_s <= 0:
        return None
    minutes = [d / 60.0 for d in durations_s]
    return sum(d * d for d in minutes) / sum(minutes)


def weighted_mix(parts: list[tuple[float, float | None]]) -> float | None:
    """Weighted mean over the *available* (weight, value) parts, weights
    renormalised across them; ``None`` when nothing is available. The doc always
    assumes every component present; this is the graceful fallback when one
    metric's value or baseline is missing (e.g. no sleep-HR history yet)."""
    avail = [(w, v) for w, v in parts if v is not None]
    if not avail:
        return None
    tw = sum(w for w, _ in avail)
    return sum(w * v for w, v in avail) / tw


def assemble_score(
    s_phys: float | None,
    s_process: float | None,
    trend_delta: float,
    ksleep: float,
    kdebt: float,
) -> int | None:
    """§8: Sbase = 0.70·Sphys + 0.30·Sprocess (Sbase = Sphys when the
    frequency module is unavailable), then (Sbase + Δtrend) × Ksleep × Kdebt,
    clipped to 0-100 and rounded half-up. ``None`` when Sphys is missing."""
    if s_phys is None:
        return None
    if s_process is None:
        s_base = s_phys
    else:
        s_base = (
            RECOVERY_BASE_PHYS_WEIGHT * s_phys
            + RECOVERY_BASE_PROCESS_WEIGHT * s_process
        )
    final = (s_base + trend_delta) * ksleep * kdebt
    return round_half_up(float(np.clip(final, 0.0, 100.0)))


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------


@dataclass
class RecoveryResult:
    """One night's recovery computation. ``score is None`` means "not scored"
    (§8: never substitute 0) with ``reason`` saying why; the per-night raw
    values and the debt are still returned so the stage can store them and the
    debt chain can advance."""

    # per-night raw values (feed the 28-night baselines)
    lnrssd_val: float | None = None
    sleep_hr: float | None = None
    rest_ratio: float | None = None
    continuity: float | None = None
    high_ratio: float | None = None
    tsleep_h: float | None = None
    debt_h: float | None = None  # D_t stored for the next night
    # §10 quality gates
    time_coverage: float | None = None
    freq_coverage: float | None = None
    # display extras
    trestorative_min: float | None = None  # Trestorative, minutes
    # score decomposition (§4-§8)
    score: int | None = None
    s_phys: float | None = None
    s_process: float | None = None
    s_base: float | None = None
    trend_delta: float | None = None
    k_sleep: float | None = None
    k_debt: float | None = None
    baseline_nights: int = 0
    confidence: str | None = None  # None | "trial" | "formal" (§3.3)
    reason: str = "ok"


# ---------------------------------------------------------------------------
# Night aggregation — sleep interval ∩ central-1-minute windows (§5, §10)
# ---------------------------------------------------------------------------


def _central_overlap_s(w: WindowMetric, bed: datetime, wake: datetime) -> float:
    """Seconds of the window's central minute (§5: 每窗只计中心 1 分钟) that
    fall inside the sleep interval, capped at 60 s."""
    mid = w.window_start + (w.window_end - w.window_start) / 2
    lo = max(mid - timedelta(seconds=RECOVERY_CENTRAL_MINUTE_S / 2), bed)
    hi = min(mid + timedelta(seconds=RECOVERY_CENTRAL_MINUTE_S / 2), wake)
    if hi <= lo:
        return 0.0
    return min((hi - lo).total_seconds(), RECOVERY_CENTRAL_MINUTE_S)


def _main_sleep_record(session: Session, device_id: int, night: date) -> Sleep | None:
    """The night's main ``Sleep`` record — the longest-sleep one (a daytime nap
    folded into the same night must not shadow the overnight). ``None`` when
    the night has not settled: §10 forbids scoring without a determinable sleep
    start/end."""
    night_start = datetime(night.year, night.month, night.day, NIGHT_START_HOUR)
    rows = session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .where(col(Sleep.time) >= night_start)
        .where(col(Sleep.time) < night_start + timedelta(days=1))
    ).all()
    if not rows:
        return None
    return max(rows, key=lambda r: r.total_sleep_seconds)


def _sleep_interval(rec: Sleep) -> tuple[datetime, datetime]:
    """``[bedtime, waketime]``: ``Sleep.time`` is the settlement moment,
    bedtime = time − sleep_onset_time, waketime = time − awake_time."""
    bed = rec.time - timedelta(seconds=rec.sleep_onset_time)
    wake = rec.time - timedelta(seconds=rec.awake_time)
    return bed, wake


def night_sleep_start(
    session: Session, device_id: int, night: date
) -> datetime | None:
    """The night's sleep onset (bedtime), or ``None`` when undeterminable.

    Bedtime = ``Sleep.time − sleep_onset_time`` off the night's main ``Sleep``
    record (:func:`_main_sleep_record`) — the same interval the score is built
    over (§5/§10). ``None`` when the night has no settled ``Sleep`` record: §10
    forbids asserting a sleep start/end without one, so the API surfaces null
    rather than a guess.
    """
    rec = _main_sleep_record(session, device_id, night)
    if rec is None:
        return None
    bed, _wake = _sleep_interval(rec)
    return bed


def _low_ratio_episodes(windows: list[WindowMetric], ov: list[float]) -> list[float]:
    """§5.2 episode lengths (seconds) of consecutive low-LF/HF windows inside
    the sleep interval. Awake windows, time gaps > 1.8× the median step and any
    non-low state all break an episode."""
    starts = [w.window_start for w in windows]
    diffs = [
        (b - a).total_seconds() for a, b in pairwise(starts) if b > a
    ]
    step_s = float(np.median(diffs)) if diffs else 60.0

    episodes: list[float] = []
    cur = 0.0
    prev_low = False
    prev_start: datetime | None = None
    for w, o in zip(windows, ov):
        low = (
            w.state == WindowState.PARASYMPATHETIC and o > 0 and w.is_sleep is not False
        )
        if low:
            gapped = (
                prev_low
                and prev_start is not None
                and (w.window_start - prev_start).total_seconds()
                > _GAP_TOLERANCE * step_s
            )
            if not prev_low or gapped:
                if cur > 0:
                    episodes.append(cur)
                cur = 0.0
            cur += o
            prev_start = w.window_start
        else:
            if cur > 0:
                episodes.append(cur)
            cur = 0.0
            prev_start = None
        prev_low = low
    if cur > 0:
        episodes.append(cur)
    return episodes


def _aggregate_night(
    session: Session, device_id: int, rec: Sleep, windows: list[WindowMetric]
) -> dict:
    """Per-night aggregates over the settled sleep interval.

    Time accounting (§5/§10): each 5-min window represents its central 1 minute;
    a window contributes the overlap seconds of that minute with
    ``[bedtime, waketime]`` (max 60 s). Awake windows inside the interval
    (``is_sleep`` False = majority-awake PPI) are excluded — 清醒时间不计.

    Returns: ``lnrssd_val`` (§4.1 overlap-weighted mean ln RMSSD), ``sleep_hr``
    (§4.2), ``rest_ratio``/``high_ratio``/``continuity`` (§5.1-5.3),
    ``time_coverage``/``freq_coverage`` (§10), ``trestorative_min``,
    ``tvalid_s``.
    """
    bed, wake = _sleep_interval(rec)
    total_sleep_s = float(rec.total_sleep_seconds)

    # §4.2 mean sleep HR from per-beat PPI labelled sleep inside the interval.
    hrs = session.exec(
        select(PPI.hr)
        .where(PPI.device_id == device_id)
        .where(col(PPI.time) >= bed)
        .where(col(PPI.time) < wake)
        .where(PPI.activity.in_(_SLEEP_ACTIVITIES))
    ).all()
    hr_vals = [float(h) for h in hrs if h and h > 0]
    sleep_hr = float(np.mean(hr_vals)) if hr_vals else None

    # Window pass: overlap-weighted time accumulation.
    ov = [_central_overlap_s(w, bed, wake) for w in windows]
    lnrssd_num = lnrssd_den = 0.0
    time_valid_s = freq_valid_s = tvalid_s = 0.0
    trestorative_s = tsympathetic_s = 0.0
    for w, o in zip(windows, ov):
        if o <= 0:
            continue  # outside the sleep interval
        if w.is_sleep is False:
            continue  # awake inside the interval — excluded (§10)
        if w.ln_rmssd is not None:
            # §4.1: partial overlap weights the window's ln RMSSD. lnRMSSD and
            # HR ride the same PPI stream, so a scored window is HR-valid too.
            lnrssd_num += o * w.ln_rmssd
            lnrssd_den += o
            time_valid_s += o
        if w.lf_hf is not None:
            freq_valid_s += o
            tvalid_s += o  # §5.1: valid frequency-domain sleep time
            if w.state == WindowState.PARASYMPATHETIC:
                trestorative_s += o
            elif w.state == WindowState.SYMPATHETIC:
                tsympathetic_s += o

    lnrssd_val = lnrssd_num / lnrssd_den if lnrssd_den > 0 else None

    # §5.1/§5.3 ratios against Tvalid; §5.2 continuity over the episodes.
    # A night with valid frequency time but no restorative episodes scores
    # C = 0.0 (penalised against the baseline), not "component missing".
    rest_ratio = trestorative_s / tvalid_s if tvalid_s > 0 else None
    high_ratio = tsympathetic_s / tvalid_s if tvalid_s > 0 else None
    if tvalid_s > 0:
        episodes = _low_ratio_episodes(windows, ov)
        cont = continuity_score(episodes) if episodes else 0.0
    else:
        cont = None

    def _coverage(valid_s: float) -> float | None:
        if total_sleep_s <= 0:
            return None
        return min(1.0, valid_s / total_sleep_s)

    return {
        "lnrssd_val": lnrssd_val,
        "sleep_hr": sleep_hr,
        "rest_ratio": rest_ratio,
        "high_ratio": high_ratio,
        "continuity": cont,
        "time_coverage": _coverage(time_valid_s),
        "freq_coverage": _coverage(freq_valid_s),
        "trestorative_min": trestorative_s / 60.0 if tvalid_s > 0 else None,
        "tvalid_s": tvalid_s,
    }


# ---------------------------------------------------------------------------
# One night's score
# ---------------------------------------------------------------------------


def _target_hours(device: Device | None) -> float:
    """§6.1 Tneed: user-set sleep target, default 8 h for adults when unset."""
    if device is not None and device.sleep_target_hours:
        return float(device.sleep_target_hours)
    return DEFAULT_SLEEP_TARGET_H


def _trend_delta(history: list[DailySummary], target_date: date) -> float:
    """§7: Δtrend = clip[5 × (Z_V,7 − Z_R,7), −15, +5] — short window D−7..D−1
    (per-night means) vs long window D−35..D−8 (median + MAD scale), over
    records carrying BOTH valid sleep lnRMSSD and resting HR. 0.0 when either
    window lacks qualifying records (no correction)."""
    short: list[DailySummary] = []
    long: list[DailySummary] = []
    for h in history:
        age = (target_date - h.summary_date).days
        if h.recovery_lnrssd_val is None or h.rest_heart_rate_val is None:
            continue  # 需同时具备有效睡眠 HRV 和静息心率
        if 1 <= age <= RECOVERY_TREND_SHORT_DAYS:
            short.append(h)
        elif RECOVERY_TREND_SHORT_DAYS < age <= (
            RECOVERY_TREND_SHORT_DAYS + RECOVERY_TREND_LONG_DAYS
        ):
            long.append(h)
    if not short or not long:
        return 0.0

    def _z(short_vals: list[float], long_vals: list[float], sigma_min: float) -> float:
        base = mad_baseline(long_vals)
        if base is None:
            return 0.0
        mu, sigma = base
        return z_score(float(np.mean(short_vals)), mu, sigma, sigma_min)

    zv = _z(
        [float(h.recovery_lnrssd_val) for h in short],
        [float(h.recovery_lnrssd_val) for h in long],
        RECOVERY_SIGMA_MIN_LNRSSD,
    )
    zr = _z(
        [float(h.rest_heart_rate_val) for h in short],
        [float(h.rest_heart_rate_val) for h in long],
        RECOVERY_SIGMA_MIN_HR,
    )
    return float(
        np.clip(RECOVERY_TREND_GAIN * (zv - zr), RECOVERY_TREND_MIN, RECOVERY_TREND_MAX)
    )


def compute_recovery(
    session: Session,
    device_id: int,
    target_date: date,
    device: Device | None = None,
    debt_prev_h: float = 0.0,
) -> RecoveryResult:
    """Full recovery computation for the night keyed to ``target_date``.

    ``debt_prev_h`` is D_{t-1} from the caller's chronological debt replay
    (§6.3: the score uses the previous night's debt). ``device`` may be passed
    by the caller to avoid a re-query.
    """
    res = RecoveryResult()

    rec = _main_sleep_record(session, device_id, target_date)
    if rec is None:
        res.reason = "no_sleep_record"  # §10: 无法确定睡眠起止 → 不出分
        return res

    bed, wake = _sleep_interval(rec)
    if wake <= bed:
        res.reason = "degenerate_sleep_interval"
        return res

    tsleep_h = rec.total_sleep_seconds / 3600.0
    res.tsleep_h = tsleep_h
    tneed_h = _target_hours(device)

    # §6.3 debt: D_t for storage / the next night (Kdebt itself reads D_{t-1}).
    res.debt_h = sleep_debt_update(debt_prev_h, tneed_h, tsleep_h)

    if tsleep_h <= 0:
        res.reason = "no_sleep_duration"
        return res

    # Windows are keyed by night (night_key folds the 00:00–07:59 tail back to
    # the previous date), but the Sleep record keys by its *settle* moment. A
    # night settling at/after NIGHT_START_HOUR therefore keys to the wake-day
    # while the bulk of its sleep windows key to the previous night — selecting
    # by ``night_date == target_date`` would read the *following* night's
    # windows and collapse coverage to the post-08:00 sliver (the 2026-12-18
    # C7:2C:06:26:6E:79 outage: 12% coverage, every night rejected as
    # low_time_coverage). Select by overlap with the settled sleep interval
    # instead; ``_central_overlap_s`` does the exact per-window accounting and
    # drops windows whose central minute misses the interval.
    windows = list(
        session.exec(
            select(WindowMetric)
            .where(WindowMetric.device_id == device_id)
            .where(col(WindowMetric.window_start) < wake)
            .where(col(WindowMetric.window_end) > bed)
            .order_by(col(WindowMetric.window_start).asc())
        ).all()
    )
    if not windows:
        res.reason = "no_windows"
        return res

    agg = _aggregate_night(session, device_id, rec, windows)
    res.lnrssd_val = agg["lnrssd_val"]
    res.sleep_hr = agg["sleep_hr"]
    res.rest_ratio = agg["rest_ratio"]
    res.continuity = agg["continuity"]
    res.high_ratio = agg["high_ratio"]
    res.time_coverage = agg["time_coverage"]
    res.freq_coverage = agg["freq_coverage"]
    res.trestorative_min = agg["trestorative_min"]

    # --- history & baselines (§3, always excluding the night itself) ---
    # 35 days back covers both the 28-night baseline and the D−35 trend window.
    history_start = target_date - timedelta(
        days=max(RECOVERY_BASELINE_DAYS, RECOVERY_TREND_SHORT_DAYS + RECOVERY_TREND_LONG_DAYS)
    )
    history = list(
        session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(col(DailySummary.summary_date) >= history_start)
            .where(col(DailySummary.summary_date) < target_date)
            .order_by(col(DailySummary.summary_date).desc())
        ).all()
    )
    baseline_cut = target_date - timedelta(days=RECOVERY_BASELINE_DAYS)
    in_window = [h for h in history if h.summary_date >= baseline_cut]

    def _baseline(attr: str) -> tuple[float, float] | None:
        vals = [float(getattr(h, attr)) for h in in_window if getattr(h, attr) is not None]
        return mad_baseline(vals)

    res.baseline_nights = sum(1 for h in in_window if h.recovery_lnrssd_val is not None)
    base_lnrssd = _baseline("recovery_lnrssd_val")
    base_sleep_hr = _baseline("recovery_sleep_hr_val")
    base_ratio = _baseline("recovery_rest_ratio_val")
    base_cont = _baseline("recovery_continuity_val")
    base_high = _baseline("recovery_high_ratio_val")

    # --- §3.3 maturity tiers ---
    if res.baseline_nights < RECOVERY_MIN_NIGHTS:
        res.reason = "baseline_building"  # 1-6 夜: 积累数据, 暂不评分
        return res
    res.confidence = "trial" if res.baseline_nights < RECOVERY_TRIAL_NIGHTS else "formal"

    # --- §10 quality gates ---
    if res.time_coverage is not None and res.time_coverage < RECOVERY_COVERAGE_MIN:
        res.reason = "low_time_coverage"  # 核心生理数据 < 70% → 不出分
        return res
    if res.lnrssd_val is None and res.sleep_hr is None:
        res.reason = "no_core_physiology"
        return res

    # --- §4 physiological recovery level ---
    s_hrv = s_hr = None
    if res.lnrssd_val is not None and base_lnrssd is not None:
        mu, sigma = base_lnrssd
        s_hrv = subscore(z_score(res.lnrssd_val, mu, sigma, RECOVERY_SIGMA_MIN_LNRSSD))
    if res.sleep_hr is not None and base_sleep_hr is not None:
        mu, sigma = base_sleep_hr
        s_hr = subscore(
            z_score(res.sleep_hr, mu, sigma, RECOVERY_SIGMA_MIN_HR),
            higher_is_better=False,
        )
    res.s_phys = weighted_mix(
        [(RECOVERY_PHYS_HRV_WEIGHT, s_hrv), (RECOVERY_PHYS_HR_WEIGHT, s_hr)]
    )

    # --- §5 night recovery process (dropped when frequency data is
    # insufficient — §10: Sbase falls back to Sphys) ---
    freq_ok = (
        res.freq_coverage is not None
        and res.freq_coverage >= RECOVERY_COVERAGE_MIN
        and res.rest_ratio is not None
    )
    if freq_ok:
        s_ratio = s_cont = s_high = None
        if base_ratio is not None:
            mu, sigma = base_ratio
            s_ratio = subscore(z_score(res.rest_ratio, mu, sigma, RECOVERY_SIGMA_MIN_RATIO))
        if res.continuity is not None and base_cont is not None:
            mu, sigma = base_cont
            s_cont = subscore(
                z_score(res.continuity, mu, sigma, RECOVERY_SIGMA_MIN_CONTINUITY)
            )
        if res.high_ratio is not None and base_high is not None:
            mu, sigma = base_high
            s_high = subscore(
                z_score(res.high_ratio, mu, sigma, RECOVERY_SIGMA_MIN_RATIO),
                higher_is_better=False,
            )
        res.s_process = weighted_mix(
            [
                (RECOVERY_PROCESS_RATIO_WEIGHT, s_ratio),
                (RECOVERY_PROCESS_CONTINUITY_WEIGHT, s_cont),
                (RECOVERY_PROCESS_HIGH_WEIGHT, s_high),
            ]
        )

    # --- §7 multi-day trend correction ---
    res.trend_delta = _trend_delta(history, target_date)

    # --- §6 sleep corrections + §8 final assembly ---
    res.k_sleep = k_sleep(tsleep_h, tneed_h)
    res.k_debt = k_debt(debt_prev_h)
    res.score = assemble_score(
        res.s_phys, res.s_process, res.trend_delta, res.k_sleep, res.k_debt
    )
    if res.score is None:
        res.reason = "no_physiology_score"
    else:
        res.s_base = (
            res.s_phys
            if res.s_process is None
            else RECOVERY_BASE_PHYS_WEIGHT * res.s_phys
            + RECOVERY_BASE_PROCESS_WEIGHT * res.s_process
        )
    return res


# ---------------------------------------------------------------------------
# Worker stage
# ---------------------------------------------------------------------------


def process_recovery_scores(device_id: int) -> int:
    """Recompute recovery for settled nights that are new or stale.

    Candidate = a night with a ``Sleep`` record and an existing ``DailySummary``
    row whose ``recovery_computed_at`` is older than the night's ``Sleep.time``
    or latest ``window_end`` (or unset). Nights are processed chronologically
    so the §6.3 debt chain replays in order; the chain state advances through
    *every* night with a Sleep record (candidates or not). Returns the number
    of nights written. Idempotent: re-running without new data writes nothing.
    """
    with Session(engine) as session:
        device = session.exec(select(Device).where(Device.id == device_id)).first()
        if device is None:
            return 0

        # Sleep records keyed by night (a property, not a column — re-key here).
        sleep_rows = session.exec(
            select(Sleep)
            .where(Sleep.device_id == device_id)
            .order_by(col(Sleep.time).asc())
        ).all()
        nights: dict[date, Sleep] = {}
        for r in sleep_rows:
            night = r.night_date
            cur = nights.get(night)
            if cur is None or r.total_sleep_seconds > cur.total_sleep_seconds:
                nights[night] = r
        if not nights:
            return 0

        # Latest window_end per night, for the staleness guard.
        latest_end: dict[date, datetime] = {}
        for night, end in session.exec(
            select(WindowMetric.night_date, func.max(WindowMetric.window_end))
            .where(WindowMetric.device_id == device_id)
            .group_by(WindowMetric.night_date)
        ).all():
            if end is not None:
                latest_end[night] = end

        summaries = {
            s.summary_date: s
            for s in session.exec(
                select(DailySummary).where(DailySummary.device_id == device_id)
            ).all()
        }

        def _stale(night: date, summary: DailySummary, rec: Sleep) -> bool:
            if summary.recovery_computed_at is None:
                return True
            ts = summary.recovery_computed_at
            if rec.time > ts:
                return True
            end = latest_end.get(night)
            return end is not None and end > ts

        candidates = {
            night
            for night, rec in nights.items()
            if (s := summaries.get(night)) is not None and _stale(night, s, rec)
        }
        if not candidates:
            return 0

        tneed_h = _target_hours(device)
        written = 0
        debt = 0.0
        for night in sorted(nights):  # chronological: the debt chain replays in order
            rec = nights[night]
            if night in candidates:
                result = compute_recovery(
                    session, device_id, night, device, debt_prev_h=debt
                )
                _store(session, summaries[night], result, night)
                if result.debt_h is not None:
                    debt = result.debt_h
                written += 1
            else:
                # Advance the chain without a full compute.
                debt = sleep_debt_update(
                    debt, tneed_h, rec.total_sleep_seconds / 3600.0
                )
        return written


def _store(
    session: Session, summary: DailySummary, res: RecoveryResult, night: date
) -> None:
    """Write one night's recovery outputs onto its DailySummary row. Score
    decomposition stays ``None`` when unscored — the raw per-night values,
    coverages and debt are always stored so baselines and the chain advance."""
    summary.recovery_lnrssd_val = res.lnrssd_val
    summary.recovery_sleep_hr_val = res.sleep_hr
    summary.recovery_rest_ratio_val = res.rest_ratio
    summary.recovery_continuity_val = res.continuity
    summary.recovery_high_ratio_val = res.high_ratio
    summary.recovery_tsleep_h = res.tsleep_h
    summary.sleep_debt_h = res.debt_h
    summary.recovery_time_coverage = res.time_coverage
    summary.recovery_freq_coverage = res.freq_coverage
    summary.recovery_baseline_nights = res.baseline_nights
    # Display fields the sleep page reads — real Trestorative values replace
    # the old hardcoded placeholder.
    summary.recovery_sleep_percentage = (
        round(res.rest_ratio * 100) if res.rest_ratio is not None else None
    )
    summary.recovery_sleep_duration_min = (
        round(res.trestorative_min) if res.trestorative_min is not None else None
    )
    summary.recovery_score = res.score
    summary.recovery_base_score = res.s_base
    summary.recovery_phys_score = res.s_phys
    summary.recovery_process_score = res.s_process
    summary.recovery_trend_delta = res.trend_delta
    summary.recovery_k_sleep = res.k_sleep
    summary.recovery_k_debt = res.k_debt
    summary.recovery_confidence = res.confidence
    summary.recovery_computed_at = datetime.now()
    session.add(summary)
    session.commit()
    if res.score is None:
        logger.debug("recovery night %s not scored: %s", night, res.reason)
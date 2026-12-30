from __future__ import annotations

from datetime import date, datetime, timedelta

# ---------------------------------------------------------------------------
# Night boundary / load-day boundary
#
# NIGHT_START_HOUR (8) is the *fallback* load-day boundary (docs/cross-day-update
# .docx §3): when the user's wake time is unknown (all-nighter, device off /
# disconnected, sleep detection failed), the day re-accumulates at 08:00. It is
# also the settle-window anchor for matching Sleep records to nights.
#
# The *primary* boundary is dynamic: the actual wake-up time of the night's main
# sleep (docs §2). A load day runs [wake_D, wake_{D+1}); midnight only rolls the
# calendar label (§1). Resolution lives in :mod:`newboom.dayboundary`. Nightly
# WindowMetric buckets still key by the fixed 08:00 fold (``night_key``) — read
# surfaces select windows by [bed, wake] overlap instead, so the fold only affects
# nightly smoothing groups, never a served curve.
#
# Per-device timezone offset (e.g. "08:00") lives on Device.tz; it is not a
# global because different devices may report local time in different zones.
# A night-shift user may override the fallback hour per device
# (Device.fallback_wake_hour, docs §3).
# ---------------------------------------------------------------------------
NIGHT_START_HOUR = 8

# --- Dynamic load-day boundary (docs/cross-day-update.docx) ----------------

# A settled Sleep record only anchors a load-day boundary / night report when it
# is a *main* sleep: at least this much total sleep. Shorter settled records are
# naps (午睡/补觉, docs §5): recorded separately, never a reset point (§2).
MAIN_SLEEP_MIN_SECONDS = 2 * 3600

# "Still asleep at 08:00 → keep waiting for wake-up" (docs §2): the fallback does
# not fire while the most recent PPI (within this recency) reports a sleep
# activity state. Stale PPI (device disconnected) means "unknown" → fallback.
STILL_ASLEEP_RECENCY_S = 30 * 60

# Cap on the keep-waiting exception: a night that passes without a settled main
# record resets at the fallback hour anyway, so multi-day unrecognized-sleep
# streaks still re-accumulate daily at 08:00 (docs §3), even if PPI keeps
# reporting sleep states.
STILL_ASLEEP_MAX_WAIT_H = 30.0

# --- Sport-session detection (docs §6, provisional until a product spec) ----
# A session is a run of exercise minutes (MinuteMetric.tss_delta > 0 — HR above
# the 45%-HRR load threshold) with at most this many idle minutes between them,
# as long as the whole run lasts at least this many minutes. Sessions are
# contiguous MinuteMetric spans, so one crossing midnight stays one record.
SPORT_SESSION_GAP_MIN = 3
SPORT_SESSION_MIN_MIN = 10

# Late-backfill / clock-skew tolerance: incoming PPI older than the device's
# newest PPI by more than this is a clock jump (docs §7); the minute-metric
# cursor is rolled back so the re-covered range is reprocessed idempotently.
CLOCK_SKEW_TOLERANCE_S = 10 * 60

# Lookback caps for the re-key / late-data / finalize passes (days). A re-key
# rebuild or a late-sync summary backfill never scans further back than this,
# so a long-offline backlog cannot stall one worker cycle; older history keeps
# its existing keying until an offline reprocess touches it.
REKEY_LOOKBACK_DAYS = 35

# Rolling window the sport-session stage re-detects when new minutes exist.
SPORT_SESSION_WINDOW_DAYS = 7


def night_key(dt: datetime, night_start_hour: int = NIGHT_START_HOUR) -> date:
    """Local date a night's windows/record are keyed to.

    Windows in the early morning (``hour < night_start_hour``) belong to the
    night that started the previous evening and are keyed to that previous
    date; all other windows key to their own calendar date. With the default
    (``8``) the 00:00–07:59 tail folds to the previous date; ``0`` disables the
    fold and keys every window to its own calendar date.
    """
    if dt.hour < night_start_hour:
        return dt.date() - timedelta(days=1)
    return dt.date()


# ---------------------------------------------------------------------------
# Energy store dynamics (boom.calculation.md §8)
# ---------------------------------------------------------------------------
# Sigmoid constants: recalibrated for the continuous pressure trajectory P(t)
# (cross-day doc §4). The §8 values (m=125, s=45) were calibrated for the
# day-cumulative totalLoad (which reaches ~100-300/day); the decaying pressure
# state P(t) saturates ~10x lower (~10-100 on a normal-to-active day), so
# keeping them left P deep in the sigmoid's flat lower tail — sigmoid(P) ≈ 0.05-0.15
# and energy never drained (stuck ~95-100 all day). _sigmoid() normalizes S(0)=0
# so the zero-load rule still holds.
SIGMOID_M = 30.0  # Sigmoid midpoint m
SIGMOID_S = 20.0  # Sigmoid scale s
ENERGY_K = 0.5  # Consumption coefficient k
TAU_BASE = 1.5  # Recovery time constant (hours) when F_d >= F_avg - F_std
TAU_LOW = 3.0  # Recovery time constant (hours) when F_d < F_avg - F_std
ENERGY_FLOOR = -0.1  # Internal F lower bound (retains over-draw info)
ENERGY_CEIL = 1.0  # Internal F upper bound
FIRST_ENERGY = 1.0  # E_1 at first enablement


# ---------------------------------------------------------------------------
# Training load (boom.calculation.md §7)
# ---------------------------------------------------------------------------
LOAD_THRESHOLD_FRAC = 0.45  # 45% of HRR separates S1 (non-exercise) from tss
S1_COEF = 0.6  # Non-exercise load coefficient
TSS_MALE_COEF = 0.4
TSS_MALE_EXP = 1.92
TSS_FEMALE_COEF = 0.5  # Female tss coefficient override
TSS_FEMALE_EXP = 1.64  # Female tss exponent override
TSS_DIV = 60.0  # Per-minute normalisation divisor


# ---------------------------------------------------------------------------
# Training Stress Balance / acute-chronic load
#
# TSB = ATL - CTL (acute 7-day minus chronic 42-day EMA). Positive => recent
# load above baseline. Sign is a product decision (spec does not fix it); it
# also flips the supercompensation-window interpretation.
# ---------------------------------------------------------------------------
ATL_WINDOW = 7.0
CTL_WINDOW = 42.0
ATL_DEFAULT = 37.0  # Seed when no history
CTL_DEFAULT = 54.0  # Seed when no history


# ---------------------------------------------------------------------------
# Heart-rate defaults
# ---------------------------------------------------------------------------
DEFAULT_HR_MAX = 190.0  # Fallback HR_max when no age and no observed HR
HR_MAX_FROM_AGE = 220.0  # HR_max = HR_MAX_FROM_AGE - age when age is known
DEFAULT_HR_REST = 60.0


# ---------------------------------------------------------------------------
# Heart-rate zones as HRR fractions (pending spec loadZones definitions)
# ---------------------------------------------------------------------------
ZONE_FRACTIONS: tuple[float, ...] = (0.5, 0.6, 0.7, 0.85)


# ---------------------------------------------------------------------------
# RMSSD segment trend thresholds
# ---------------------------------------------------------------------------
TREND_DELTA = 0.05
TREND_SLOPE = 0.03


# ---------------------------------------------------------------------------
# Status score (boom.calculation.md §1-§6)
#
# The base-score and sleep-score 4x4 weight grid is implemented below.
# Implemented: formal deduction/bonus (§3-§4), SpO2-dependent deltas, the
# per-hour dynamic correction (§5, process_hourly_status), and post-wake
# morning HRV (§6). The recovery score is a separate algorithm — see
# :mod:`newboom.boom_recovery` (docs/BOOM_恢复分数计算说明_完整版.docx).
# ---------------------------------------------------------------------------
STATUS_BASE = 50  # Numerator for both base and sleep score (score = 50 / weight)
STATUS_SLEEP_DEFAULT = 50  # Temp-mode sleep_score default
STATUS_LOAD_DEFAULT = 65  # UI load_score default
STATUS_TEMP_FIRST_DAY = 60  # Temporary status T_1 on the first valid day

# Non-exercise / non-sleep HR classification (boom §5 baseline; gap item 5).
# "Non-exercise" HR is ambiguous, so the definition is a switchable strategy
# that can be overridden to try variants:
#   "threshold" -- waking minute with HR < LOAD_THRESHOLD_FRAC*HRR + HR_rest
#                  and activity is not sleep (reuses the S1 load signal).
#   "activity"  -- PPI.activity in {RELAXED, LOW_ACTIVITY} (non-sport, awake).
NON_SPORT_STRATEGY = "threshold"

# Readiness chart source (boom §2.2 "取每天最高的状态值"). Per-day value:
#   "hourly" (default) -- the day's max intraday hourly status
#                        (HourlyStatus.current_status).
#   "daily"            -- the frozen daily status (DailySummary.status_score).
# No fallback: a day with no data from the selected source is omitted.
READINESS_GRANULARITY = "hourly"

# Staleness window (boom carry-forward strategy, read-time only).
#
# A current-card value (``/go``, ``/status``, ``/energy_status``, ``/load_status``,
# ``/superrecovery``, ``/body_metrics``) is flagged ``stale`` when the most recent
# day it came from is older than this many days (device-local). The value is still
# returned ("mark, don't cap"); the flag lets the UI dim/label it.
#
# A trend point (``/readiness``, ``/energy_trend``, ``/load_trend``, ``/sport_load``,
# ``/atlctl``, ``/body_metrics`` trend) with no real value for a day carries the
# last real value forward (LOCF) only across a gap <= this many days, marked
# ``carried``; a gap larger than this is left as a real hole (never fabricated,
# never zeroed). Both live at the read layer: no carried value is ever written
# back into a DailySummary / baseline / energy recursion.
STALE_WINDOW_DAYS = 7

# 4x4 status weight grid (identical for the base-score §1 and sleep-score §2
# lookups). Rows/cols are 1-indexed severity bands 1..4 (0-indexed here);
# lower band = better = lower weight = higher score (50 / weight).
STATUS_WEIGHT_MATRIX: tuple[tuple[float, ...], ...] = (
    (1.0, 1.5, 2.0, 2.5),
    (1.5, 2.0, 2.5, 3.0),
    (2.0, 2.5, 3.0, 3.5),
    (2.5, 3.0, 3.5, 4.0),
)


# ---------------------------------------------------------------------------
# PPI cleaning (boom.calculation.md §4)
# ---------------------------------------------------------------------------
# Left-context overlap for the local-median PPI cleaner. The ±5-sample median
# has no context across the ≤5000-sample batch boundary, so each batch is
# prefixed with this many already-cleaned PPI; ≥5 fully covers the window (P1-4).
CLEAN_CONTEXT = 6

# Window-validity gate (boom.calculation.md §4): a window is scored for RMSSD /
# frequency-domain HRV only when at least WINDOW_MIN_VALID_RATIO of its PPIs are
# valid AND it holds more than WINDOW_MIN_VALID_COUNT of them. The ratio guards
# quality (rejects garbage-dominated windows); the count guards statistical
# power (too few valid PPIs -> unstable RMSSD / FFT). Both must hold.
WINDOW_MIN_VALID_RATIO = 0.40  # window valid fraction; >= this
WINDOW_MIN_VALID_COUNT = 5  # strictly more valid PPIs than this (> 5 == >= 6)


# ---------------------------------------------------------------------------
# Recovery score (docs/BOOM_恢复分数计算说明_完整版.docx)
#
# Recovery = clip[(Sbase + Δtrend) × Ksleep × Kdebt, 0, 100], rounded
# half-up. Sbase = 0.70 × Sphys + 0.30 × Sprocess; the frequency-process
# module drops out (Sbase = Sphys) when frequency-domain coverage is too low.
# All weights / mappings below follow the doc's section numbers.
# ---------------------------------------------------------------------------

# §3 personal dynamic baseline: rolling window of qualified prior nights,
# μ = median, MAD = median(|X − μ|), σ = 1.4826 × MAD, Z = (X − μ) / max(σ, σmin).
RECOVERY_BASELINE_DAYS = 28  # §3.1: 此前 28 个自然日, 不含当晚
RECOVERY_MAD_SCALE = 1.4826  # §3.1: MAD -> σ consistency constant

# §3.1 σmin — variability floors so tiny history swings don't explode Z. The
# doc leaves these "待实测校准"; these are engineering defaults per metric.
RECOVERY_SIGMA_MIN_LNRSSD = 0.05  # ln(RMSSD) units
RECOVERY_SIGMA_MIN_HR = 2.0  # bpm (sleep HR and resting HR share the floor)
RECOVERY_SIGMA_MIN_RATIO = 0.05  # restorative / high LF-HF fractions
RECOVERY_SIGMA_MIN_CONTINUITY = 10.0  # continuity C, minutes

# §3.3 maturity tiers by qualified baseline nights:
#   < 7 accumulating (no score) · 7-13 low-confidence trial · >= 14 formal.
RECOVERY_MIN_NIGHTS = 7
RECOVERY_TRIAL_NIGHTS = 14
# §4 physiological recovery level (70% of base): Sphys = w_hrv × SHRV + w_hr × SHR
RECOVERY_BASE_PHYS_WEIGHT = 0.70  # §8: Sbase = 0.70 × Sphys + 0.30 × Sprocess
RECOVERY_BASE_PROCESS_WEIGHT = 0.30
RECOVERY_PHYS_HRV_WEIGHT = 0.55  # §4.3
RECOVERY_PHYS_HR_WEIGHT = 0.45

# §5 night recovery process (30% of base):
# Sprocess = w_ratio × Sratio + w_cont × Scontinuity + w_high × Shigh
RECOVERY_PROCESS_RATIO_WEIGHT = 0.65  # §5.4
RECOVERY_PROCESS_CONTINUITY_WEIGHT = 0.20
RECOVERY_PROCESS_HIGH_WEIGHT = 0.15

# Sub-score mapping: clip(75 ± 25 × Z, 0, 100) — ±1σ moves the score 25 points.
RECOVERY_SCORE_CENTER = 75.0
RECOVERY_SCORE_SCALE = 25.0

# §6.2 sleep-sufficiency coefficient: Ksleep = min(1, Tsleep / Tneed) ** 0.8
RECOVERY_SLEEP_K_EXP = 0.8
DEFAULT_SLEEP_TARGET_H = 8.0  # §6.1: adult default when Tneed is unset

# §6.3 cumulative sleep debt (hours): D_t = max(0, decay × D_{t-1} + Tneed − Tsleep)
# and Kdebt = max(floor, exp(−rate × D_{t-1})) — the score uses the *previous*
# night's D so tonight's shortfall is not double-counted. The chain is replayed
# statelessly from the Sleep records, so no per-day debt state is ever trusted.
RECOVERY_DEBT_DECAY = 0.70
RECOVERY_DEBT_RATE = 0.03
RECOVERY_DEBT_K_FLOOR = 0.85

# §7 multi-day trend correction: short window D-7..D-1 vs long window D-35..D-8,
# Δtrend = clip(gain × (Z_V,7 − Z_R,7), min, max) — additive, applied before the
# multiplicative sleep corrections.
RECOVERY_TREND_SHORT_DAYS = 7
RECOVERY_TREND_LONG_DAYS = 28
RECOVERY_TREND_GAIN = 5.0
RECOVERY_TREND_MIN = -15.0
RECOVERY_TREND_MAX = 5.0

# §10 data-quality gates, independent of the score: coverage = valid sleep
# seconds / confirmed sleep seconds, per domain. < min => module unscored (time
# domain) or dropped (frequency domain => Sbase = Sphys); [min, good) still
# computes but is flagged low-confidence via the stored coverage ratios.
RECOVERY_COVERAGE_GOOD = 0.90
RECOVERY_COVERAGE_MIN = 0.70

# §5.1/§5.2 episode geometry: each 5-min window represents its central 1 minute
# (60 s of clock time); when accumulating sleep time a window contributes the
# overlap seconds of that central minute with the sleep interval (max 60 s).
RECOVERY_CENTRAL_MINUTE_S = 60.0

# §9 建议的产品展示分档 — display only, never a training-intensity rule.
# Canonical source for the band label: the API (``boom/recovery.py``) and the
# dashboard (``dashboard/metrics.py``) both render through ``recovery_band`` so
# the two surfaces cannot drift. Ordered best → worst by lower threshold.
RECOVERY_BANDS: tuple[tuple[int, str], ...] = (
    (90, "恢复非常充分"),
    (75, "恢复良好"),
    (60, "恢复一般"),
    (40, "恢复不足"),
    (0, "恢复明显受限"),
)


def recovery_band(score: int | None) -> str:
    """§9 display-band label for a recovery score; ``""`` when unscored."""
    if score is None:
        return ""
    for threshold, label in RECOVERY_BANDS:
        if score >= threshold:
            return label
    return RECOVERY_BANDS[-1][1]

from datetime import date, datetime, timedelta
from enum import IntEnum, StrEnum
from typing import Optional

import numpy as np
from sqlalchemy.orm import Mapped
from sqlmodel import (
    Field,
    Relationship,
    SQLModel,
    UniqueConstraint,
)
from sqlmodel.main import NaiveDatetime


class Device(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    mac: str = Field(index=True, unique=True)
    created_at: NaiveDatetime = Field(default_factory=datetime.now)
    tz: str | None = Field(
        default=None, description="Device local offset, e.g. '08:00'"
    )
    is_female: bool = Field(
        default=False, description="Selects the female tss load formula"
    )
    age: int | None = Field(
        default=None, description="User age; HR_max = 220 - age when set"
    )
    sleep_target_hours: float | None = Field(
        default=None,
        description="User-set sleep need Tneed in hours (recovery doc §6.1); "
        "None falls back to DEFAULT_SLEEP_TARGET_H (8h)",
    )
    fallback_wake_hour: int | None = Field(
        default=None,
        description="Device-local hour (0-23) of the user-set backup load-day "
        "boundary for long-term night-shift users (cross-day doc §3); None falls "
        "back to config.NIGHT_START_HOUR (08:00)",
    )
    ppi: Mapped[list["PPI"]] = Relationship(back_populates="device")
    sleep: Mapped[list["Sleep"]] = Relationship(back_populates="device")
    window_metrics: Mapped[list["WindowMetric"]] = Relationship(back_populates="device")
    progress: Mapped[Optional["Progress"]] = Relationship(
        back_populates="device", sa_relationship_kwargs={"uselist": False}
    )
    rmssd_segments: Mapped[list["RmssdSegment"]] = Relationship(back_populates="device")
    daily_summary: Mapped[list["DailySummary"]] = Relationship(back_populates="device")
    minute_metrics: Mapped[list["MinuteMetric"]] = Relationship(back_populates="device")
    hourly_status: Mapped[list["HourlyStatus"]] = Relationship(back_populates="device")
    wake_confirmations: Mapped[list["WakeConfirmation"]] = Relationship(
        back_populates="device"
    )
    sport_sessions: Mapped[list["SportSession"]] = Relationship(back_populates="device")
    coach_conversations: Mapped[list["Conversation"]] = Relationship(
        back_populates="device"
    )
    layer_freshness: Mapped[list["LayerFreshness"]] = Relationship(
        back_populates="device"
    )
    data_gaps: Mapped[list["DataGap"]] = Relationship(back_populates="device")
    reconciliations: Mapped[list["Reconciliation"]] = Relationship(
        back_populates="device"
    )


class ActivityState(IntEnum):
    DEEP_SLEEP = 0
    LIGHT_SLEEP = 1
    OTHER_SLEEP = 2
    RELAXED = 3
    LOW_ACTIVITY = 4
    HIGH_ACTIVITY = 5
    EXCITED = 6
    STRESSED = 7

    @property
    def is_sleep(self) -> bool:
        return self in {
            ActivityState.DEEP_SLEEP,
            ActivityState.LIGHT_SLEEP,
            ActivityState.OTHER_SLEEP,
        }


class PPI(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    time: NaiveDatetime = Field(index=True)
    hr: int = Field()
    spo2: int = Field()
    ppi: int = Field()
    ppi_clean: float | None = Field(default=None)
    fresh: bool = Field(default=True, index=True)
    activity: ActivityState = Field()
    # Daily-cumulative activity counters (new-interface-1.md §1): every per-second
    # row carries the same day's running total, so consumers take the day's last
    # value. Both are device-raw: ``calorie`` is ×100 (42350 = 423.50 kcal).
    # NULL = the row predates the fields (or old firmware didn't send them).
    steps: int | None = Field(default=None)
    calorie: int | None = Field(default=None)
    device_id: int = Field(foreign_key="device.id")
    device: Device = Relationship(back_populates="ppi")
    __table_args__ = (UniqueConstraint("device_id", "time", name="uix_device_time"),)


class Sleep(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    timezone: str = Field()
    time: NaiveDatetime = Field(index=True)
    sleep_onset_time: int = Field()
    awake_time: int = Field()
    light_sleep_period: int = Field()
    deep_sleep_period: int = Field()
    other_sleep_period: int = Field()
    heart_rate_rest: int = Field()
    fresh: bool = Field(default=True, index=True)
    device_id: int = Field(foreign_key="device.id")
    device: Device = Relationship(back_populates="sleep")
    __table_args__ = (UniqueConstraint("device_id", "time", name="uix_device_time"),)

    @property
    def night_date(self) -> date:
        """The date this sleep is attributed to: its **final wake-up date**
        (cross-day doc §5 「睡眠数据归属于最终起床的日期」).

        ``time`` is the settle moment (lands at wake-up); wake = ``time −
        awake_time``. Attributing to the wake date (not the settle-moment
        ``night_key`` fold) makes attribution independent of the 08:00 fallback
        hour: a 23:00→05:00 sleep and a 23:00→10:00 sleep both key to their own
        wake day, and the load day they open starts at that wake (§2).
        """
        wake = self.time - timedelta(seconds=self.awake_time)
        return wake.date()

    @property
    def wake_time(self) -> datetime:
        """The final wake-up moment: ``time − awake_time`` (boom §3.2)."""
        return self.time - timedelta(seconds=self.awake_time)

    @property
    def total_sleep_seconds(self) -> int:
        """Night's total in-bed sleep (light + deep + other), in seconds.

        This is the canonical "total sleep" the sleep endpoints and the daily
        summary use; when a night has several ``Sleep`` records (e.g. a main
        overnight plus a daytime nap that ``night_key`` folds into the same
        date), the record with the largest value is treated as the night's
        sleep.
        """
        return (
            self.light_sleep_period
            + self.deep_sleep_period
            + self.other_sleep_period
        )

    @property
    def duration_hours(self) -> int:
        return int(self.total_sleep_seconds / 3600)


class Task(StrEnum):
    WINDOW_METRIC = "WindowMetric"
    MINUTE_METRIC = "MinuteMetric"
    DAILY_SUMMARY = "DailySummary"
    # Watermark for the load-day re-key stage: ``end_time`` holds the newest
    # main-sleep wake (or manual wake confirmation) whose affected minutes have
    # already been re-keyed. A newer settled wake / confirmation triggers a
    # rebuild of the minutes processed under the old (provisional) boundary.
    REKEY = "Rekey"
    # Watermark for the sport-session detection stage (newest MinuteMetric ts
    # scanned into sessions).
    SPORT_SESSION = "SportSession"


class Progress(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id")
    device: Device = Relationship(back_populates="progress")
    task: Task
    end_time: NaiveDatetime | None = Field(
        default=None, description="Tracks up to where window metrics were computed"
    )
    __table_args__ = (UniqueConstraint("device_id", "task", name="uix_device_task"),)


class WakeConfirmation(SQLModel, table=True):
    """A user-confirmed wake-up time for a night (cross-day doc §3).

    When the device cannot determine the wake time (all-nighter, device off /
    disconnected, sleep-detection failure), the user may confirm the actual
    wake-up time manually; the load day then re-accumulates from that moment
    instead of the 08:00 fallback. If an accurate ``Sleep`` record for the same
    night arrives later, the real record wins (``dayboundary`` resolution) and
    the affected minutes are re-keyed. ``wake_time`` is the confirmed wake
    moment; ``confirmed_at`` is when the user confirmed it.
    """

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="wake_confirmations")
    wake_time: NaiveDatetime = Field(index=True, description="Confirmed wake moment")
    note: str | None = Field(default=None, description="Optional user note")
    confirmed_at: NaiveDatetime = Field(default_factory=datetime.now)
    __table_args__ = (
        UniqueConstraint("device_id", "wake_time", name="uix_device_wake_time"),
    )


class SportSession(SQLModel, table=True):
    """One continuous exercise session (cross-day doc §6).

    Detected from contiguous ``MinuteMetric`` exercise minutes (``tss_delta >
    0``) with a small idle-gap tolerance; a session that crosses midnight (or
    the load-day boundary) stays ONE record — the per-minute load deltas already
    attribute each minute's load to its own day cycle, so nothing is double-
    counted or lost when the session spans a boundary. Provisional detector
    (config.SPORT_SESSION_*); a product spec may refine the thresholds.
    """

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="sport_sessions")
    start: NaiveDatetime = Field(index=True, description="Session start minute")
    end: NaiveDatetime = Field(description="Session end (last active minute + 1min)")
    minutes: int = Field(default=0, description="Active (exercise) minutes")
    total_load: float = Field(default=0.0, description="Σ load_delta over the session")
    total_tss: float = Field(default=0.0, description="Σ tss_delta over the session")
    peak_hr: float | None = Field(default=None, description="Max minute HR")
    updated_at: NaiveDatetime = Field(default_factory=datetime.now)
    __table_args__ = (
        UniqueConstraint("device_id", "start", name="uix_device_sport_start"),
    )


class WindowState(StrEnum):
    SYMPATHETIC = "sympathetic"
    PARASYMPATHETIC = "parasympathetic"
    TRANSITION = "transition"
    INVALID = "invalid"

    @staticmethod
    def from_float(value: float) -> "WindowState":
        if not np.isfinite(value):
            return WindowState.INVALID
        if value >= 2.5:
            return WindowState.SYMPATHETIC
        if value <= 1.5:
            return WindowState.PARASYMPATHETIC
        return WindowState.TRANSITION


class WindowMetric(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="window_metrics")
    night_date: date = Field(
        index=True, description="The calendar date or night session identifier"
    )
    window_start: NaiveDatetime = Field(index=True)
    window_end: NaiveDatetime = Field()
    window_mid_h: float = Field(description="Hours from start of night")

    # Quality control
    valid_ratio: float = Field()

    # Time-domain HRV
    rmssd_ms: float | None = Field(default=None)
    ln_rmssd: float | None = Field(default=None)

    # Frequency-domain HRV. Only lf_hf drives the ribbon WindowState classification
    # in the algorithm; lf/hf/hf_nu are retained for the (out-of-scope) UI /
    # autonomic-structure layer, matching the recovery reference (F-13).
    lf: float | None = Field(default=None)
    hf: float | None = Field(default=None)
    lf_hf: float | None = Field(default=None)
    hf_nu: float | None = Field(default=None)

    # Ribbon state classification ('sympathetic', 'parasympathetic', 'transition', 'invalid')
    state: WindowState | None = Field(default=None)
    is_sleep: bool | None = Field(
        default=None,
        description="True when the window's majority PPI activity state is sleep",
    )

    fresh: bool = Field(default=True, index=True)
    __table_args__ = (
        UniqueConstraint("device_id", "window_start", name="uix_device_window_start"),
    )


class TrendType(StrEnum):
    RISING = "rising"
    FALLING = "falling"
    STABLE = "stable"

    @staticmethod
    def from_float(delta: float, slope: float) -> "TrendType":
        if delta > 0.05 and slope > 0.03:
            return TrendType.RISING
        if delta < -0.05 and slope < -0.03:
            return TrendType.FALLING
        return TrendType.STABLE


class RmssdSegment(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="rmssd_segments")

    night_date: date = Field(index=True, description="Night session date")
    segment_id: int = Field(
        description="Sequence number of the segment in the night (1, 2, 3...)"
    )

    # Timing
    start_h: float = Field(description="Start time in hours from night start")
    end_h: float = Field(description="End time in hours from night start")
    duration_min: float = Field(description="Segment duration in minutes")
    window_count: int = Field(description="Number of windows contained in this segment")

    # Trend classification
    trend_type: TrendType = Field(description="rising, falling, or stable")

    # Linear fit metrics
    lnrmssd_start: float
    lnrmssd_end: float
    lnrmssd_fitted_start: float
    lnrmssd_fitted_end: float
    lnrmssd_delta: float = Field(description="Fitted end - fitted start")
    lnrmssd_slope_per_h: float = Field(description="Slope per hour")

    # Volatility and Error
    segment_volatility: float = Field(description="Std dev of residuals")
    segment_sse: float = Field(description="Sum of squared errors")


class DailySummary(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="daily_summary")

    summary_date: date = Field(
        index=True, description="Calendar date for this daily summary"
    )

    # --- Baselines (7-Day Rolling) ---

    hrv_night_avg: float | None = None
    hrv_night_std: float | None = None
    hrv_morning_avg: float | None = None
    hrv_morning_std: float | None = None
    bed_time_avg: float | None = Field(
        None, description="Average initial sleep time in hours from midnight"
    )
    rest_heart_rate_avg: float | None = None
    rest_heart_rate_std: float | None = None
    non_sport_sleep_hr_avg: float | None = None
    non_sport_sleep_hr_std: float | None = None
    # Per-day raw metric values (today's measurement), kept separate from the
    # 7-day rolling baselines above. Spec §基准值 defines the *_avg/*_std
    # fields as the 7-day rolling statistics; the per-day value feeds the
    # rolling window and the §6 day-over-day deltas (P0-1).
    hrv_night_val: float | None = Field(
        default=None, description="Today's sleep-period RMSSD mean"
    )
    hrv_morning_val: float | None = Field(
        default=None, description="Today's post-wake morning RMSSD mean"
    )
    rest_heart_rate_val: float | None = Field(
        default=None, description="Today's sleep-derived resting HR"
    )
    non_sport_sleep_hr_val: float | None = Field(
        default=None, description="Today's non-exercise/non-sleep HR mean"
    )
    bed_time_val: float | None = Field(
        default=None, description="Tonight's bedtime in hours from midnight"
    )
    hr_max: float = Field(default=190.0, description="Dynamic maximum heart rate")
    spo2_night_avg: float | None = Field(
        default=None,
        description="Night SpO2 mean from PPI.spo2 (0 = not reported, filtered out)",
    )
    spo2_night_min: float | None = Field(
        default=None,
        description="Night SpO2 min from PPI.spo2 (0 = not reported, filtered out)",
    )

    # --- Health Status Scores ---
    status_score: int | None = Field(
        None, description="Final morning status score (30–90 or 0–100)"
    )
    base_score: int | None = Field(50, description="Base score before adjustments")
    sleep_score: int | None = Field(
        None,
        description="Sleep duration/onset score component; None = unscored — a "
        "night with no settled Sleep record gets no sleep score (cross-day doc "
        "§5). The old default of 50 silently fabricated a score for data-less "
        "nights (SQLModel applies the column default when None is stored).",
    )
    is_temporary_algorithm: bool = Field(
        default=True, description="True if using first-7-days fallback rule"
    )
    status_morning: int | None = Field(
        default=None, description="Frozen morning status score (hourly restart point)"
    )
    status_current: int | None = Field(
        default=None, description="Latest hourly-adjusted status score"
    )
    deduction_points: int = Field(
        default=0, description="Formal status deduction total (-5/-10 tiers)"
    )
    bonus_points: int = Field(
        default=0, description="Formal status bonus total (+5/+10 tiers)"
    )

    # --- Energy Store State ---
    energy_start_e: float = Field(
        default=1.0, description="Morning starting energy E_d (0 to 1)"
    )
    energy_end_f: float | None = Field(
        default=None,
        description="Day-end remaining energy F_d; None when the day is incomplete",
    )
    body_state_modifier_t: float = Field(
        default=1.0, description="Body state adjustment factor T_d"
    )
    total_load: float | None = Field(
        default=None,
        description="Day's own accumulated total load (S1 + tss); filled at close-the-day finalize",
    )
    total_tss: float | None = Field(
        default=None,
        description="Day's own accumulated tss; filled at close-the-day finalize",
    )
    energy_incomplete: bool = Field(
        default=False,
        description="True when the day's F_d could not be finalized from complete data",
    )
    last_valid_energy_ts: NaiveDatetime | None = Field(
        default=None, description="Timestamp of the last valid energy point"
    )

    # --- v1.0 UI Breakdown Fields ---
    load_score: int | None = Field(
        default=None, description="Load status percentage 0-100"
    )
    sleep_quality: int | None = Field(
        default=None, description="Sleep quality percentage 0-100"
    )
    recovery_sleep_percentage: int | None = Field(default=None)
    recovery_sleep_duration_min: int | None = Field(default=None)

    # --- Recovery score (docs/BOOM_恢复分数计算说明_完整版.docx) ---
    # Per-night raw values feeding the 28-day rolling baselines (§3), one row
    # per night, always excluding the night itself when read back.
    recovery_lnrssd_val: float | None = Field(
        default=None,
        description="§4.1 Vt: overlap-weighted night mean of per-window ln(RMSSD)",
    )
    recovery_sleep_hr_val: float | None = Field(
        default=None, description="§4.2 mean sleep heart rate during the sleep interval"
    )
    recovery_rest_ratio_val: float | None = Field(
        default=None, description="§5.1 Rrestorative: Trestorative / Tvalid (0-1)"
    )
    recovery_continuity_val: float | None = Field(
        default=None,
        description="§5.2 C = Σdⱼ²/Σdⱼ over low-LF/HF episodes, minutes",
    )
    recovery_high_ratio_val: float | None = Field(
        default=None, description="§5.3 Rhigh: high-LF/HF time / Tvalid (0-1)"
    )
    recovery_tsleep_h: float | None = Field(
        default=None, description="§6.2 Tsleep: the night's confirmed sleep, hours"
    )
    # Score outputs (§8). score is null when data is insufficient — never 0.
    recovery_score: int | None = Field(
        default=None, description="§8 final recovery score 0-100 (half-up rounded); "
        "None = not scored (insufficient data / baseline building)"
    )
    recovery_base_score: float | None = Field(
        default=None, description="§8 Sbase (full precision)"
    )
    recovery_phys_score: float | None = Field(
        default=None, description="§4.3 Sphys = 0.55 SHRV + 0.45 SHR"
    )
    recovery_process_score: float | None = Field(
        default=None, description="§5.4 Sprocess = 0.65/0.20/0.15 mix"
    )
    recovery_trend_delta: float | None = Field(
        default=None, description="§7 Δtrend, clipped to [-15, +5]"
    )
    recovery_k_sleep: float | None = Field(default=None, description="§6.2 Ksleep")
    recovery_k_debt: float | None = Field(default=None, description="§6.3 Kdebt")
    sleep_debt_h: float | None = Field(
        default=None,
        description="§6.3 D_t stored for the next night: max(0, 0.70 D_{t-1} + "
        "Tneed - Tsleep); the score itself uses D_{t-1}",
    )
    recovery_time_coverage: float | None = Field(
        default=None, description="§10 time-domain coverage (HR + lnRMSSD valid "
        "sleep seconds / confirmed sleep seconds, 0-1)"
    )
    recovery_freq_coverage: float | None = Field(
        default=None, description="§10 frequency-domain coverage (LF/HF valid "
        "sleep seconds / confirmed sleep seconds, 0-1)"
    )
    recovery_baseline_nights: int | None = Field(
        default=None,
        description="§3.3 qualified nights (lnRMSSD present) in the 28-day window",
    )
    recovery_confidence: str | None = Field(
        default=None,
        description="§3.3 maturity: None = accumulating (no score), 'trial' "
        "(7-13 nights), 'formal' (>= 14 nights)",
    )
    recovery_computed_at: NaiveDatetime | None = Field(
        default=None,
        description="When the recovery stage last computed this night; the stage "
        "recomputes when the night's Sleep record or latest window is newer",
    )

    # --- Training Load & Supercompensation (TSB/ATL/CTL) ---
    atl: float | None = Field(default=None, description="Short-term load")
    ctl: float | None = Field(default=None, description="Long-term load")
    tsb: float | None = Field(default=None, description="Training stress balance")
    # --- Autonomic state balance (recovery reference recovery_v06.py) ---
    sympathetic_pct: float | None = Field(
        default=None,
        description="% of non-invalid night windows classified sympathetic",
    )
    parasympathetic_pct: float | None = Field(
        default=None,
        description="% of non-invalid night windows classified parasympathetic",
    )
    transition_pct: float | None = Field(
        default=None, description="% of non-invalid night windows classified transition"
    )

    # --- Coaching & Recommendations ---
    boom_go_text: str | None = Field(default=None)
    supercomp_time: str | None = Field(default=None)
    training_suggestion: str | None = Field(default=None)
    training_duration: str | None = Field(default=None)
    training_target: str | None = Field(default=None)

    __table_args__ = (
        UniqueConstraint("device_id", "summary_date", name="uix_device_summary_date"),
    )


class MinuteMetric(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="minute_metrics")

    timestamp: NaiveDatetime = Field(index=True, description="Exact minute timestamp")
    night_date: date = Field(index=True, description="Associated night session date")

    heart_rate: float = Field(description="1-minute average heart rate")
    s1_load: float = Field(default=0.0, description="Cumulative non-movement load S1")
    tss_load: float = Field(default=0.0, description="Cumulative workout load tss")
    total_load: float = Field(default=0.0, description="S1 + tss")
    load_delta: float = Field(
        default=0.0, description="This minute's total load increment (S1 + tss)"
    )
    tss_delta: float = Field(default=0.0, description="This minute's tss increment")
    total_energy: int = Field(
        default=100, description="Product-facing energy score (0-100)"
    )
    energy_pressure: float | None = Field(
        default=None,
        description="Continuous load-pressure state P(t) behind ``total_energy`` "
        "(cross-day doc §4: energy is computed continuously, never reset at a day "
        "boundary). P evolves per minute as P ← P·exp(−Δt/τ) + load_delta and is "
        "seeded from the previous stored minute, so the trajectory runs through "
        "day boundaries. NULL on rows written before the column existed.",
    )
    # --- Additional Load Page Requirements ---
    heart_rate_zone: int | None = Field(default=0, description="HR Zone 0 to 5")
    steps: int | None = Field(default=0, description="Steps accumulated this minute")
    calories: float | None = Field(
        default=0.0, description="Calories burned this minute"
    )
    __table_args__ = (
        UniqueConstraint("device_id", "timestamp", name="uix_device_minute_timestamp"),
    )


class HourlyStatus(SQLModel, table=True):
    """Per-hour dynamic status snapshot (boom §5 / temporary §6.3).

    Restart from the frozen morning status each hour; no carry-over of the
    previous hour's penalty. `hour_start` is the local hour bucket.
    """

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="hourly_status")

    hour_start: NaiveDatetime = Field(index=True, description="Local hour bucket start")
    morning_status: int = Field(
        description="Frozen morning status score (restart point)"
    )
    current_status: int = Field(
        description="Score after this hour's dynamic adjustment"
    )

    # Time-in-zone counts in hours (formal §5). 0 for the temporary path.
    t1: float = Field(default=0.0, description="Hours HR below the RHR baseline")
    t2: float = Field(default=0.0, description="Hours HR above the RHR baseline")
    t3: float = Field(default=0.0, description="Hours HR below baseline - std")
    t4: float = Field(default=0.0, description="Hours HR above baseline + std")

    hr_5min_avg: float | None = Field(
        default=None, description="5-min avg non-exercise/non-sleep HR (temporary path)"
    )
    is_sleep_or_exercise: bool = Field(
        default=False, description="True when the hour ends in sleep or exercise"
    )
    is_temporary: bool = Field(
        default=True, description="True if using first-7-days fallback rule"
    )
    __table_args__ = (
        UniqueConstraint("device_id", "hour_start", name="uix_device_hourly_hour"),
    )


class QuestionnaireAnswer(SQLModel, table=True):
    """§9.2 问卷提交: one row per submitted question/answer pair, with the
    submit time.

    ``user_type`` / ``question`` / ``selected`` mirror the §9.2 request body
    (``userType`` and each ``answers[]`` pair); ``created_at`` is the submit
    timestamp. The submission is device-less — the request carries no device.
    """

    id: int | None = Field(default=None, primary_key=True)

    user_type: str = Field(description="User type value: beginner/serious/professional")
    question: str = Field(description="Submitted question text")
    selected: str = Field(description="Selected option value")
    created_at: NaiveDatetime = Field(default_factory=datetime.now)


class Conversation(SQLModel, table=True):
    """§11 BOOM_COACH conversation — one device's chat thread.

    ``id`` is the public conversation id the client uses (§11.1–§11.10);
    ``device_id`` scopes the thread to a device (the coach is device-scoped,
    so each device sees only its own history). ``title`` defaults to the
    spec's "新对话" and is meant to be AI-renamed after the first exchange.
    ``messages`` is the ordered list of turns in the thread.
    """

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="coach_conversations")
    title: str = Field(default="新对话", unique=True, description="对话标题")
    created_at: NaiveDatetime = Field(default_factory=datetime.now)
    updated_at: NaiveDatetime = Field(default_factory=datetime.now)
    messages: Mapped[list["Message"]] = Relationship(back_populates="conversation")


class Message(SQLModel, table=True):
    """§11 BOOM_COACH message — one user or AI turn within a conversation.

    Linked to its conversation by ``conversation_id`` (the conversation's
    public ``id`` that the client uses — §11.2/§11.6/§11.7 reference the
    conversation by this id) as a foreign key to ``conversation.id`` via the
    ``conversation`` relationship. ``role`` is ``user`` / ``ai``; ``type`` is
    ``text`` / ``voice``; ``audio_url`` / ``transcript`` are the voice-message
    fields (§11.9); ``feedback`` is the §11.11 like/dislike.
    """

    id: int | None = Field(default=None, primary_key=True)
    conversation_id: int = Field(
        foreign_key="conversation.id", index=True, description="Conversation id"
    )
    conversation: Conversation = Relationship(back_populates="messages")
    role: str = Field(description="user / ai")
    type: str = Field(default="text", description="text / voice")
    content: str = Field(default="")
    audio_url: str | None = Field(default=None, description="语音URL(仅语音消息)")
    transcript: str | None = Field(default=None, description="语音转文本(仅语音消息)")
    feedback: str | None = Field(default=None, description="like / dislike (§11.11)")
    created_at: NaiveDatetime = Field(default_factory=datetime.now)


# ---------------------------------------------------------------------------
# Pipeline progress / data-health reporting read-models.
#
# These are written by the worker's diagnostic stage (``record_diagnostics`` in
# compute.py) at the end of every pipeline pass and are consumed by reporting /
# the dashboard, NOT read back by the pipeline. ``Progress`` remains the
# load-bearing operational cursor (read to resume, written to advance); the
# three tables below are derived, so a stale or failed diagnostic can only make
# a report look laggy — it can never skew processing.
# ---------------------------------------------------------------------------


class Layer(StrEnum):
    """A pipeline layer, ordered raw → derived, for ``LayerFreshness``."""

    RAW_PPI = "raw_ppi"
    CLEANED_PPI = "cleaned_ppi"
    WINDOW_METRIC = "window_metric"
    MINUTE_METRIC = "minute_metric"
    HOURLY_STATUS = "hourly_status"
    DAILY_SUMMARY = "daily_summary"


class LayerFreshness(SQLModel, table=True):
    """Q1–Q4: the most-recent data time, row count, and lag back to *now* for
    each pipeline layer, one upserted row per (device, layer). ``CLEANED_PPI``
    is distinct from ``RAW_PPI`` so a lagging cleaner shows up as raw-fresh but
    cleaned-stale. A reporting read-model, derived from the layers above."""

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="layer_freshness")

    layer: Layer = Field(index=True)
    latest_data_time: NaiveDatetime | None = Field(
        default=None, description="Max time observed in this layer; NULL if empty"
    )
    row_count: int = Field(default=0)
    lag_s: float | None = Field(
        default=None, description="now - latest_data_time in seconds; NULL if empty"
    )
    last_scan_at: NaiveDatetime = Field(default_factory=datetime.now)
    __table_args__ = (UniqueConstraint("device_id", "layer", name="uix_device_layer"),)


class DataGap(SQLModel, table=True):
    """Q5: raw-PPI coverage of a calendar day vs a full day (``FULL_DAY_S``).

    The current in-progress day is upserted every cycle; a day flips
    ``is_closed`` and becomes immutable once it elapses. ``gap_pct`` /
    ``coverage_pct`` are meaningful for closed days only — a closed day should
    read ~100% coverage when the feed had no holes.
    """

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="data_gaps")

    gap_date: date = Field(
        index=True,
        description="Calendar day (date(time)) the coverage is measured over",
    )
    expected_s: int = Field(default=86400, description="Seconds in a full day")
    actual_s: int = Field(default=0, description="PPI rows observed that day")
    gap_s: int = Field(default=0, description="max(expected_s - actual_s, 0)")
    gap_pct: float = Field(
        default=0.0, description="100 * (expected_s - actual_s) / expected_s"
    )
    coverage_pct: float = Field(default=0.0, description="100 * actual_s / expected_s")
    is_closed: bool = Field(
        default=False,
        description="True once the day has elapsed; closed rows are immutable",
    )
    computed_at: NaiveDatetime = Field(default_factory=datetime.now)
    __table_args__ = (
        UniqueConstraint("device_id", "gap_date", name="uix_device_gap_date"),
    )


class ReconCheck(StrEnum):
    """A raw-PPI-vs-Sleep reconciliation check (Q6)."""

    DEEP_SLEEP = "deep_sleep"
    LIGHT_SLEEP = "light_sleep"
    OTHER_SLEEP = "other_sleep"
    AWAKE = "awake"
    TOTAL_COVERAGE = "total_coverage"


class ReconVerdict(StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


class Reconciliation(SQLModel, table=True):
    """Q6: does the raw PPI activity distribution match the Sleep summary, per
    (device, night)?

    ``expected`` comes from the ``Sleep`` record (``*_period`` / ``awake_time``,
    in seconds); ``observed`` is the count of raw PPI rows in that state over
    the same window — 1 PPI row ≈ 1 second, so the two are directly comparable.
    ``night_date`` is the calendar day of the Sleep record, matching the
    dashboard's ``date(time)`` PPI bucketing; a night straddling midnight is
    therefore compared per calendar day, not the folded ``night_key`` window.
    """

    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    device: Device = Relationship(back_populates="reconciliations")

    night_date: date = Field(index=True, description="Calendar day of the Sleep record")
    check: ReconCheck = Field(index=True)
    expected: float | None = Field(
        default=None, description="From Sleep.*_period / awake_time (s)"
    )
    observed: float | None = Field(
        default=None, description="Raw PPI rows in the state (≈ s)"
    )
    delta: float | None = Field(default=None, description="observed - expected")
    verdict: ReconVerdict = Field(default=ReconVerdict.PASS)
    detail: str | None = Field(
        default=None, description="Tolerance band + observed/expected"
    )
    computed_at: NaiveDatetime = Field(default_factory=datetime.now)
    __table_args__ = (
        UniqueConstraint(
            "device_id", "night_date", "check", name="uix_device_night_check"
        ),
    )

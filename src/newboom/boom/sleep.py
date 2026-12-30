"""3.x 睡眠页面 — GET /devices/{address}/sleep_*."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime, timedelta

import numpy as np
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from newboom.boom.nights import (
    nap_records,
    night_record,
    night_records,
    record_bounds,
    resolve_target,
)
from newboom.boom.schemas import BoomResponse, DatePoint, StaleFields, TimePoint
from newboom.boom.staleness import locf, mark_stale
from newboom.config import STALE_WINDOW_DAYS
from newboom.database import get_session
from newboom.model import PPI, DailySummary, Device, MinuteMetric, Sleep, WindowMetric

router = APIRouter(tags=["睡眠"])


class SleepStatusData(StaleFields):
    totalSleep: int = Field(default=0, description="总睡眠值 0-100")
    sleepProgress: int = Field(default=0, description="睡眠进度百分比 0-100")
    sleepDuration: str = Field(default="", description="睡眠时长，如 8小时10分钟")
    sleepQuality: int = Field(default=0, description="睡眠质量百分比 0-100")
    suggestedSleepDuration: str = Field(default="", description="建议睡眠时长，如 9:00")
    recoverySleepPercentage: int = Field(default=0, description="恢复性睡眠当日占比")
    recoverySleepDuration: str = Field(
        default="", description="恢复性睡眠总时长，如 4小时50分"
    )
    avgRecoverySleepPercentage: str = Field(
        default="", description="恢复性睡眠平均占比，如 52%"
    )
    avgRecoverySleepDuration: str = Field(
        default="", description="恢复性睡眠平均时长，如 4小时30分"
    )
    sleepStatus: str = Field(
        default="settled",
        description="夜次状态（cross-day doc §5 区分，不得统一当作没睡）："
        "settled=已结算主睡眠 | in_progress=夜次未结束/等待结算 | "
        "all_nighter=通宵未睡（有佩戴数据、无睡眠状态） | "
        "no_data=无监测数据（未佩戴/未同步/设备断电，暂无法进一步区分） | "
        "incomplete=有睡眠数据但未结算（睡眠识别失败/待同步）",
    )


class TimeOfDayPoint(BaseModel):
    """Date -> ``HH:mm`` (bedtime / waketime series)."""

    date: str = Field(..., description="日期 YYYY-MM-DD")
    value: str = Field(..., description="时间 HH:mm")


class SleepModeData(BaseModel):
    bedtimes: list[TimeOfDayPoint] = Field(
        default_factory=list, description="每日入睡时间"
    )
    wakeTimes: list[TimeOfDayPoint] = Field(
        default_factory=list, description="每日醒来时间"
    )
    avgBedtime: str = Field(default="", description="平均入睡时间 HH:mm")
    avgWakeTime: str = Field(default="", description="平均醒来时间 HH:mm")


# --- helpers ---------------------------------------------------------------


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _resolve_range(start_date: str | None, end_date: str | None) -> tuple[date, date]:
    """Optional date-range params → ``(start, end)``: missing end = today,
    missing start = end − 6 days (the v1.0 default 7-day window), swapped if
    reversed."""
    end = _parse_date(end_date) if end_date else datetime.now().date()
    start = _parse_date(start_date) if start_date else end - timedelta(days=6)
    if end < start:
        start, end = end, start
    return start, end


def _sleep_duration_hours(rec: Sleep) -> float:
    """Total sleep for a night (light + deep + other) in hours."""
    return (
        rec.light_sleep_period + rec.deep_sleep_period + rec.other_sleep_period
    ) / 3600.0


def _hours_minutes(total_minutes: float, unit: str) -> str:
    """``X小时Y<unit>`` from a minute count (total rounded; ``Y`` < 60)."""
    whole = round(total_minutes)
    hours, minutes = divmod(whole, 60)
    return f"{hours}小时{minutes}{unit}"


def _duration_hhmm(hours: float) -> str:
    """Sleep duration as ``H:MM`` (e.g. 9.0h -> ``9:00``, 9.5h -> ``9:30``)."""
    total_minutes = round(hours * 60)
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}:{minutes:02d}"


def _hhmm_from_hours(hours: float) -> str:
    """``HH:mm`` clock time from hours-from-midnight (wraps at 24h)."""
    total_minutes = round(hours * 60) % (24 * 60)
    h, m = divmod(total_minutes, 60)
    return f"{h:02d}:{m:02d}"


def _circular_mean_hhmm(hours: list[float]) -> str:
    """Circular mean of times-of-day as ``HH:mm``.

    A time-of-day average must treat 24h as a circle: an arithmetic mean of
    the hour values is pulled across midnight by a late reading (e.g. a 23:50
    bedtime would drag the mean to ~04:00 instead of ~01:00). ``hours`` are
    hours-from-midnight; ``[]`` yields ``""``.
    """
    if not hours:
        return ""
    scale = 2 * math.pi / 24.0
    sx = sum(math.cos(scale * h) for h in hours)
    sy = sum(math.sin(scale * h) for h in hours)
    mean = math.atan2(sy, sx) / scale
    return _hhmm_from_hours(mean % 24.0)


def _format_pct(value: float) -> str:
    return f"{round(value)}%"


def _night_sleep_records(
    session: Session, device_id: int, start: date, end: date
) -> dict[date, Sleep]:
    """One ``Sleep`` record per night keyed to its ``night_date`` in
    ``[start, end]`` — the night's *main* sleep, i.e. the settled record with
    the longest total sleep (light + deep + other).

    Delegates to :func:`newboom.boom.nights.night_records`: nights are matched
    on the ``Sleep.time`` settle window ``[start 08:00, end+1 08:00)`` and
    re-keyed in Python. A night can hold several records — e.g. a main overnight
    plus a daytime nap that ``night_key`` folds into the same date — so the
    longest-sleep record wins, not the most recent one (a later nap or partial
    capture would otherwise shadow the real night). Degenerate (``wake <= bed``)
    or zero-total records — firmware artifacts — are excluded so they can
    neither shadow a real night nor inflate the trailing windows.
    """
    return night_records(session, device_id, start, end)


def _sleep_window(
    session: Session, device_id: int, night: date
) -> tuple[datetime, datetime] | None:
    """``[bedtime, waketime]`` for a night from its main ``Sleep`` record.

    ``Sleep.time`` is the settlement moment; bedtime = ``time - sleep_onset_time``
    seconds, waketime = ``time - awake_time`` seconds (boom §3.2; the example
    night settles at 07:30 with onset 25200s / awake 1800s -> 00:30 -> 07:00).
    A night can hold several records, so the one with the longest total sleep is
    used (the main overnight, not a later nap or partial capture); degenerate /
    zero-total records are excluded (see :mod:`newboom.boom.nights`).
    ``None`` when the night has no settled ``Sleep`` record.
    """
    rec = night_record(session, device_id, night)
    if rec is None:
        return None
    return record_bounds(rec)


def _sleep_metric_points(
    session: Session, device_id: int, night: date, metric: str
) -> list[TimePoint]:
    """Intraday ``metric`` points over a night's sleep, as ``HH:mm`` values.

    * ``heartRate`` -> 1-min heart rate (``MinuteMetric.heart_rate``) bounded to
      the ``[bedtime, waketime]`` window.
    * ``hrv`` -> sleep-window RMSSD (``WindowMetric.rmssd_ms`` with
      ``is_sleep``) of the night.
    * ``oxygen`` -> SpO2 (``PPI.spo2``) bounded to the window; ``spo2`` is the
      device-raw value (×10, ``950`` = 95.0%), divided by 10 to a percentage, and
      ``spo2 == 0`` (not reported) is skipped.

    ``heartRate`` / ``oxygen`` need the sleep window, so a missing ``Sleep``
    record yields ``[]``; an unknown metric yields ``[]``.
    """
    if metric == "hrv":
        # Overlap with the night's [bed, wake] (cross-day doc §5: one complete
        # sleep record across midnight) — never the night_date bucket, which
        # the 08:00 fold splits across two dates. Falls back to the bucket for
        # nights without a settled record.
        rec = night_record(session, device_id, night)
        bounds = record_bounds(rec) if rec is not None else None
        if bounds is not None:
            bed, wake = bounds
            wrows: Sequence[WindowMetric] = session.exec(
                select(WindowMetric)
                .where(WindowMetric.device_id == device_id)
                .where(col(WindowMetric.window_start) < wake)
                .where(col(WindowMetric.window_end) > bed)
                .where(col(WindowMetric.rmssd_ms).isnot(None))
                .where(col(WindowMetric.is_sleep).is_(True))
                .order_by(col(WindowMetric.window_start).asc())
            ).all()
        else:
            wrows = session.exec(
                select(WindowMetric)
                .where(WindowMetric.device_id == device_id)
                .where(WindowMetric.night_date == night)
                .where(col(WindowMetric.rmssd_ms).isnot(None))
                .where(col(WindowMetric.is_sleep).is_(True))
                .order_by(col(WindowMetric.window_start).asc())
            ).all()

        return [
            TimePoint(
                time=w.window_start.strftime("%H:%M"),
                value=round(w.rmssd_ms, 1) if w.rmssd_ms is not None else 0,
            )
            for w in wrows
        ]

    window = _sleep_window(session, device_id, night)
    if window is None:
        return []
    bed, wake = window

    if metric == "heartRate":
        # Select by [bed, wake) timestamp overlap — never by the night_date
        # bucket (audit H2): under load-day keying the night's minutes are
        # keyed to the PREVIOUS load day (bed→wake spans the wake boundary),
        # so equality on the wake-date night key reaches none of them and the
        # sleep-page curve came back empty for every normal night. The oxygen
        # branch below selects the same way over raw PPI.
        mrows = session.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == device_id)
            .where(col(MinuteMetric.timestamp) >= bed)
            .where(col(MinuteMetric.timestamp) < wake)
            .order_by(col(MinuteMetric.timestamp).asc())
        ).all()
        return [
            TimePoint(time=m.timestamp.strftime("%H:%M"), value=round(m.heart_rate))
            for m in mrows
        ]

    if metric == "oxygen":
        # Bounded to the night's [bed, wake): the unbounded scan materialized
        # every spo2>0 PPI row of the device per request (~1M rows on a live
        # device — audit M7). The endpoint already knows the window.
        rows = session.exec(
            select(PPI)
            .where(PPI.device_id == device_id)
            .where(col(PPI.spo2) > 0)
            .where(col(PPI.time) >= bed)
            .where(col(PPI.time) < wake)
            .order_by(col(PPI.time).asc())
        ).all()
        return [
            TimePoint(time=p.time.strftime("%H:%M"), value=round(p.spo2 / 10))
            for p in rows
        ]

    return []


def _night_sleep_status(
    session: Session, device_id: int, night: date, rec: Sleep | None, now: datetime | None = None
) -> str:
    """Classify the target night for ``sleep_status.sleepStatus`` (cross-day doc
    §5: 「用户通宵未睡、未佩戴设备、设备数据缺失，需要分别区分，不能统一判断用户
    没有睡觉」).

    * ``settled``     — a main ``Sleep`` record settled for the night.
    * ``in_progress`` — the night's detection window (``[night−1 12:00,
      night+1 12:00)``) has not elapsed yet: the user may still be asleep or
      not yet in bed; nothing to conclude.
    * ``no_data``     — window elapsed, no PPI at all: device off / not worn /
      never synced. (Not-worn vs unsynced cannot be split without a device-side
      wear signal — both are "no monitoring data", never "slept zero".)
    * ``all_nighter`` — window elapsed, PPI present but no sleep activity state
      in it: worn, awake through the night.
    * ``incomplete``  — window elapsed, sleep-state PPI present but no settled
      record: sleep detection failed or the summary has not synced yet.
    """
    if rec is not None:
        return "settled"
    now = now or datetime.now()
    win_start = datetime(night.year, night.month, night.day) - timedelta(hours=12)
    win_end = win_start + timedelta(days=2)
    if now < win_end:
        return "in_progress"
    activities = session.exec(
        select(PPI.activity)
        .where(PPI.device_id == device_id)
        .where(col(PPI.time) >= win_start)
        .where(col(PPI.time) < win_end)
    ).all()
    if not activities:
        return "no_data"
    if any(a.is_sleep for a in activities):
        return "incomplete"
    return "all_nighter"


def _sleep_trend(
    session: Session, device_id: int, start: date, end: date
) -> list[DatePoint]:
    """Per-day sleep duration in hours (LOCF-filled, marked ``carried``).
    Fetches nights from ``start - STALE_WINDOW_DAYS`` so :func:`locf` can seed a
    leading carry, then clips back to ``[start, end]``; a night with no
    ``Sleep`` record is carried from the last real one across a gap <= the
    window, else omitted."""
    recs = _night_sleep_records(
        session, device_id, start - timedelta(days=STALE_WINDOW_DAYS), end
    )
    real = [
        DatePoint(
            date=night.isoformat(),
            value=round(_sleep_duration_hours(recs[night]), 1),
        )
        for night in sorted(recs)
    ]
    return locf(real, start, end)


# --- endpoints -------------------------------------------------------------


@router.get(
    "/devices/{address}/sleep_status", response_model=BoomResponse[SleepStatusData]
)
async def get_sleep_status(
    address: str,
    date: str | None = Query(
        None, description="查询夜次日期 YYYY-MM-DD，不传默认最新已结算夜次"
    ),
    session: Session = Depends(get_session),
) -> BoomResponse[SleepStatusData]:
    """3.1 获取睡眠页面基础数据.

    Resolves one night (``date=``, default: the latest settled night — the
    night of the most recent settled ``Sleep`` record; the same target
    resolution ``recovery_status`` uses, via
    :func:`newboom.boom.nights.resolve_target`) and describes it with every
    field on that one period:

    * ``sleepDuration`` / ``totalSleep`` / ``sleepProgress`` / ``sleepQuality``
      come from the night's main ``Sleep`` record — duration = light + deep +
      other; quality = ``clip(100 × total / 8h)`` (the formula the daily
      summary stores). Record-anchored: the card is never blank while a night
      is settled, and never carries an older night forward.
    * ``recoverySleepPercentage`` / ``recoverySleepDuration`` come from that
      night's own ``DailySummary`` row (written by the recovery stage for the
      same night); ``avgRecoverySleep*`` averages those rows over the trailing
      7 settled nights ``[N-6, N]``.
    * ``suggestedSleepDuration`` is ``max(8h, avg + std)`` over the trailing
      7 settled nights' durations — the same night list the averages use.

    A night without a settled record yields empty record fields (no
    carry-forward) and a ``sleepStatus`` explaining *why* (cross-day doc §5:
    settled / in_progress / all_nighter / no_data / incomplete — never a
    blanket "did not sleep"); ``BoomResponse`` carries no error field, so a
    missing device / night is a zeroed payload.

    ``asOf`` / ``stale`` label the report's night date (cross-day doc §5:
    「新的睡眠报告生成之前，保留上一次的睡眠报告，并注明日期」— the default
    target is the latest settled night, so the previous report stays visible
    with its date until a new one settles).
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        # Audit M6: the zeroed default claimed sleepStatus="settled" /
        # stale=False for a device that does not exist, while every sibling
        # card endpoint marks this branch stale=True. No data is "no_data",
        # never "settled".
        return BoomResponse(
            code=0, data=SleepStatusData(sleepStatus="no_data", stale=True)
        )

    device_id = device.id if device.id is not None else -1
    resolved = resolve_target(session, device_id, date)
    rec, summary, night = resolved.rec, resolved.summary, resolved.night

    # --- record-anchored: duration + quality from the night's own record ---
    sleep_duration = ""
    total_sleep = 0
    if rec is not None:
        total_sec = rec.total_sleep_seconds
        sleep_duration = _hours_minutes(total_sec / 60.0, "分钟")
        total_sleep = int(np.clip(100.0 * total_sec / (8 * 3600), 0, 100))

    # --- trailing 7 settled nights: suggested duration ---
    suggested_duration = ""
    if night is not None:
        recs = night_records(session, device_id, night - timedelta(days=6), night)
        durations = [_sleep_duration_hours(r) for r in recs.values()]
        if durations:
            avg = float(np.mean(durations))
            std = float(np.std(durations)) if len(durations) > 1 else 0.0
            suggested_duration = _duration_hhmm(max(8.0, avg + std))

    # --- row-anchored recovery fields: the night's own summary row ---
    recovery_pct = (summary.recovery_sleep_percentage or 0) if summary else 0
    recovery_duration = ""
    if summary is not None and summary.recovery_sleep_duration_min is not None:
        recovery_duration = _hours_minutes(summary.recovery_sleep_duration_min, "分")

    avg_recovery_pct = ""
    avg_recovery_dur = ""
    if night is not None:
        window_start = night - timedelta(days=6)
        summaries = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(DailySummary.summary_date >= window_start)
            .where(DailySummary.summary_date <= night)
        ).all()
        pcts = [
            s.recovery_sleep_percentage
            for s in summaries
            if s.recovery_sleep_percentage is not None
        ]
        rec_mins = [
            s.recovery_sleep_duration_min
            for s in summaries
            if s.recovery_sleep_duration_min is not None
        ]
        avg_recovery_pct = _format_pct(float(np.mean(pcts))) if pcts else ""
        avg_recovery_dur = (
            _hours_minutes(float(np.mean(rec_mins)), "分") if rec_mins else ""
        )

    as_of, stale = (
        mark_stale(night, device=device) if night is not None else (None, True)
    )
    return BoomResponse(
        code=0,
        data=SleepStatusData(
            totalSleep=total_sleep,
            sleepProgress=total_sleep,
            sleepQuality=total_sleep,
            sleepDuration=sleep_duration,
            suggestedSleepDuration=suggested_duration,
            recoverySleepPercentage=recovery_pct,
            recoverySleepDuration=recovery_duration,
            avgRecoverySleepPercentage=avg_recovery_pct,
            avgRecoverySleepDuration=avg_recovery_dur,
            sleepStatus=_night_sleep_status(session, device_id, night, rec)
            if night is not None
            else "no_data",
            asOf=as_of,
            stale=stale,
        ),
    )


@router.get(
    "/devices/{address}/sleep_metric", response_model=BoomResponse[list[TimePoint]]
)
async def get_sleep_metric(
    address: str,
    date: str = Query(..., description="查询日期 YYYY-MM-DD"),
    metric: str = Query(..., description="指标类型：heartRate/hrv/oxygen"),
    session: Session = Depends(get_session),
) -> BoomResponse[list[TimePoint]]:
    """3.2 获取睡眠期间数据.

    Returns the requested metric (``heartRate`` / ``hrv`` / ``oxygen``) over the
    night of ``date`` as intraday ``HH:mm`` points (see :func:`_sleep_metric_points`).
    A missing device yields ``[]``.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=[])
    night = _parse_date(date)
    return BoomResponse(
        code=0,
        data=_sleep_metric_points(
            session, device.id if device.id is not None else -1, night, metric
        ),
    )


@router.get(
    "/devices/{address}/sleep_trend", response_model=BoomResponse[list[DatePoint]]
)
async def get_sleep_trend(
    address: str,
    startDate: str | None = Query(None, description="开始日期 YYYY-MM-DD，默认结束日期前7天"),
    endDate: str | None = Query(None, description="结束日期 YYYY-MM-DD，默认今天"),
    session: Session = Depends(get_session),
) -> BoomResponse[list[DatePoint]]:
    """3.3 获取睡眠时长趋势数据（value 为小时数）.

    Per-day total sleep in hours over ``[startDate, endDate]`` (default: the 7
    days up to today); a night with no ``Sleep`` record is carried from the
    last real value across a gap <= ``STALE_WINDOW_DAYS`` (marked ``carried``),
    else omitted. A missing device yields ``[]``.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=[])

    start, end = _resolve_range(startDate, endDate)
    return BoomResponse(
        code=0,
        data=_sleep_trend(
            session, device.id if device.id is not None else -1, start, end
        ),
    )


@router.get("/devices/{address}/sleep_mode", response_model=BoomResponse[SleepModeData])
async def get_sleep_mode(
    address: str,
    startDate: str | None = Query(None, description="开始日期 YYYY-MM-DD，默认结束日期前7天"),
    endDate: str | None = Query(None, description="结束日期 YYYY-MM-DD，默认今天"),
    session: Session = Depends(get_session),
) -> BoomResponse[SleepModeData]:
    """3.4 获取睡眠模式数据.

    Per-night bedtime / waketime (``HH:mm``) from each night's ``Sleep`` record
    (bedtime = ``time - sleep_onset_time``, waketime = ``time - awake_time``);
    ``avgBedtime`` / ``avgWakeTime`` are the circular mean over the range (see
    :func:`_circular_mean_hhmm`). Nights without a ``Sleep`` record are omitted.
    A missing device yields an empty ``SleepModeData``.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=SleepModeData())

    start, end = _resolve_range(startDate, endDate)

    recs = _night_sleep_records(
        session, device.id if device.id is not None else -1, start, end
    )
    bedtimes: list[TimeOfDayPoint] = []
    wake_times: list[TimeOfDayPoint] = []
    bed_hours: list[float] = []
    wake_hours: list[float] = []
    for night in sorted(recs):
        rec = recs[night]
        bed = rec.time - timedelta(seconds=rec.sleep_onset_time)
        wake = rec.time - timedelta(seconds=rec.awake_time)
        bedtimes.append(
            TimeOfDayPoint(date=night.isoformat(), value=bed.strftime("%H:%M"))
        )
        wake_times.append(
            TimeOfDayPoint(date=night.isoformat(), value=wake.strftime("%H:%M"))
        )
        bed_hours.append(bed.hour + bed.minute / 60.0)
        wake_hours.append(wake.hour + wake.minute / 60.0)

    return BoomResponse(
        code=0,
        data=SleepModeData(
            bedtimes=bedtimes,
            wakeTimes=wake_times,
            avgBedtime=_circular_mean_hhmm(bed_hours),
            avgWakeTime=_circular_mean_hhmm(wake_hours),
        ),
    )


class NapRecord(BaseModel):
    """One separately-recorded nap / 补觉 (cross-day doc §5: 「午睡、补觉单独
    记录」) — a settled ``Sleep`` record below ``MAIN_SLEEP_MIN_SECONDS``. It
    never keys a night and never resets the load day; its load still flows
    through the per-minute curve into energy/recovery like any activity."""

    date: str = Field(..., description="醒来日期 YYYY-MM-DD（归属日）")
    bedtime: str = Field(..., description="入睡时刻 HH:mm")
    waketime: str = Field(..., description="醒来时刻 HH:mm")
    durationMin: int = Field(..., description="睡眠时长（分钟）")
    type: str = Field(default="nap", description="记录类型，恒为 nap")


@router.get("/devices/{address}/sleep_naps", response_model=BoomResponse[list[NapRecord]])
async def get_sleep_naps(
    address: str,
    startDate: str = Query(..., description="开始日期 YYYY-MM-DD"),
    endDate: str = Query(..., description="结束日期 YYYY-MM-DD"),
    session: Session = Depends(get_session),
) -> BoomResponse[list[NapRecord]]:
    """3.5 获取午睡/补觉记录（cross-day doc §5 新增）.

    Settled sub-threshold ``Sleep`` records whose wake falls in
    ``[startDate, endDate]``, chronological. A missing device yields ``[]``.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=[])

    start = _parse_date(startDate)
    end = _parse_date(endDate)
    if end < start:
        start, end = end, start
    recs = nap_records(session, device.id if device.id is not None else -1, start, end)
    return BoomResponse(
        code=0,
        data=[
            NapRecord(
                date=r.night_date.isoformat(),
                bedtime=(r.time - timedelta(seconds=r.sleep_onset_time)).strftime("%H:%M"),
                waketime=(r.time - timedelta(seconds=r.awake_time)).strftime("%H:%M"),
                durationMin=round(r.total_sleep_seconds / 60.0),
            )
            for r in recs
        ],
    )

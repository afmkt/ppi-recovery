"""2.x 状态页面 — GET /devices/{address}/{status,readiness}."""

from __future__ import annotations

from datetime import date, time, timedelta
from datetime import datetime as _dt

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlmodel import Session, col, select

from newboom.boom.schemas import BoomResponse, DatePoint, StaleFields, TimePoint
from newboom.boom.nights import night_record, record_bounds
from newboom.boom.staleness import current_resting_hr, locf, mark_stale
from newboom.config import READINESS_GRANULARITY, STALE_WINDOW_DAYS
from newboom.database import get_session
from newboom.dayboundary import resolve_request_day
from newboom.model import DailySummary, Device, HourlyStatus, WindowMetric

router = APIRouter(tags=["状态"])


class StatusData(StaleFields):
    totalStatus: int = Field(default=0, description="综合状态值 0-100")
    statusProgress: int = Field(default=0, description="状态进度百分比 0-100")
    hrv: int = Field(default=0, description="心率变异性 ms(夜间rmssd均值)")
    restingHeartRate: int = Field(default=0, description="静息心率 bpm")
    hrvData: list[TimePoint] = Field(
        default_factory=list, description="当日HRV变化数据"
    )


def _parse_date(value: str) -> date:
    return _dt.strptime(value, "%Y-%m-%d").date()


def _hrv_data_for_day(session: Session, device_id: int, day: date) -> list[TimePoint]:
    """That night's 5-min RMSSD windows as intraday HH:mm points.

    Selection is by **overlap with the night's ``[bed, wake]`` interval** (the
    main settled ``Sleep`` record attributed to ``day``, cross-day doc §5) —
    never by the ``WindowMetric.night_date`` bucket: the 08:00 fold splits a
    straddling night's windows across two dates, so a bucket-keyed curve
    renders half the night or the wrong day (the live-regression fixed in
    :mod:`newboom.boom.recovery_structure`). Without a settled record, falls
    back to the night_date bucket (best effort, legacy devices).
    """
    rec = night_record(session, device_id, day)
    bounds = record_bounds(rec) if rec is not None else None
    if bounds is not None:
        bed, wake = bounds
        rows = session.exec(
            select(WindowMetric)
            .where(WindowMetric.device_id == device_id)
            .where(col(WindowMetric.window_start) < wake)
            .where(col(WindowMetric.window_end) > bed)
            .where(col(WindowMetric.rmssd_ms).isnot(None))
            .order_by(col(WindowMetric.window_start).asc())
        ).all()
    else:
        rows = session.exec(
            select(WindowMetric)
            .where(WindowMetric.device_id == device_id)
            .where(WindowMetric.night_date == day)
            .where(col(WindowMetric.rmssd_ms).isnot(None))
            .order_by(col(WindowMetric.window_start).asc())
        ).all()
    return [
        TimePoint(
            time=w.window_start.strftime("%H:%M"),
            value=round(w.rmssd_ms) if w.rmssd_ms is not None else 0,
        )
        for w in rows
    ]


@router.get("/devices/{address}/status", response_model=BoomResponse[StatusData])
async def get_status(
    address: str,
    date: str | None = Query(None, description="查询日期 YYYY-MM-DD，不传默认当天"),
    session: Session = Depends(get_session),
) -> BoomResponse[StatusData]:
    """2.1 获取状态页面基础数据.

    Reads the precomputed ``DailySummary`` for the day: the overall
    status (``status_current`` — the latest hourly-adjusted value, frozen
    to ``status_score`` for a closed day) drives ``totalStatus`` /
    ``statusProgress``; ``hrv`` is the night RMSSD mean
    (``hrv_night_val``) and ``restingHeartRate`` the current resting HR via
    :func:`newboom.boom.staleness.current_resting_hr` (today's
    ``rest_heart_rate_val``, else the 7-day ``rest_heart_rate_avg`` baseline,
    else the no-data ``0``). ``hrvData`` is that night's 5-min RMSSD
    windows. Day resolution follows the load-day rule (cross-day doc §1/§7,
    see :func:`newboom.dayboundary.resolve_request_day`): with no ``date`` the
    current load day is served (at 00:30 that is still the previous, still-
    accumulating day); an explicit calendar-today inside the pre-wake window is
    clamped to it. A missing device / day yields a zeroed payload
    (``BoomResponse`` carries no error field).
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=StatusData(asOf=None, stale=True))

    target = resolve_request_day(session, device, date)
    summary = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device.id)
        .where(DailySummary.summary_date == target)
    ).first()
    if summary is None:
        # Fall back to the latest summary day so a stale device still marks age.
        summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device.id)
            .order_by(col(DailySummary.summary_date).desc())
        ).first()
    if summary is None:
        return BoomResponse(code=0, data=StatusData(asOf=None, stale=True))

    as_of, stale = mark_stale(summary.summary_date, device=device)
    total_status = (
        summary.status_current
        if summary.status_current is not None
        else (summary.status_score or 0)
    )
    hrv = round(summary.hrv_night_val) if summary.hrv_night_val is not None else 0
    rhr = current_resting_hr(summary)
    hrv_data = _hrv_data_for_day(
        session, device.id if device.id is not None else -1, summary.summary_date
    )
    return BoomResponse(
        code=0,
        data=StatusData(
            totalStatus=total_status,
            statusProgress=total_status,
            hrv=hrv,
            restingHeartRate=rhr,
            hrvData=hrv_data,
            asOf=as_of,
            stale=stale,
        ),
    )


def _daily_readiness(
    session: Session, device_id: int, start: date, end: date
) -> list[DatePoint]:
    """Per-day frozen status (``DailySummary.status_score``). Fetches from
    ``start - STALE_WINDOW_DAYS`` so :func:`locf` can seed a leading carry; the
    caller clips back to ``[start, end]``. Days with no summary or null status
    contribute no real point."""
    rows = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(DailySummary.summary_date >= start - timedelta(days=STALE_WINDOW_DAYS))
        .where(DailySummary.summary_date <= end)
        .where(col(DailySummary.status_score).isnot(None))
        .order_by(col(DailySummary.summary_date).asc())
    ).all()
    return [
        DatePoint(date=r.summary_date.isoformat(), value=r.status_score or 0)
        for r in rows
    ]


def _hourly_readiness(
    session: Session, device_id: int, start: date, end: date
) -> list[DatePoint]:
    """Per-day max intraday hourly status (``HourlyStatus.current_status``).

    Each day's value is the highest status snapshot that day (boom §2.2 "取每天
    最高的状态值"). Fetches from ``start - STALE_WINDOW_DAYS`` so :func:`locf`
    can seed a leading carry; the caller clips back to ``[start, end]``. Days
    with no hourly snapshot contribute no real point.
    """
    start_dt = _dt.combine(start, time.min) - timedelta(days=STALE_WINDOW_DAYS)
    end_dt = _dt.combine(end, time.min) + timedelta(days=1)
    rows = session.exec(
        select(HourlyStatus)
        .where(HourlyStatus.device_id == device_id)
        .where(HourlyStatus.hour_start >= start_dt)
        .where(HourlyStatus.hour_start < end_dt)
        .where(col(HourlyStatus.current_status).isnot(None))
        .order_by(col(HourlyStatus.hour_start).asc())
    ).all()
    best: dict[date, int] = {}
    for r in rows:
        day = r.hour_start.date()
        value = r.current_status or 0
        best[day] = max(best.get(day, value), value)
    return [DatePoint(date=day.isoformat(), value=best[day]) for day in sorted(best)]


def _hourly_readiness_window(
    session: Session, device_id: int, start: _dt, end: _dt
) -> list[DatePoint]:
    """Rolling-window body-state trend (cross-day doc §4): hourly
    ``HourlyStatus.current_status`` points as intraday ``ts`` values over
    ``[start, end]`` — the state evolves continuously, no day-boundary reset
    of the displayed series."""
    rows = session.exec(
        select(HourlyStatus)
        .where(HourlyStatus.device_id == device_id)
        .where(col(HourlyStatus.hour_start) >= start)
        .where(col(HourlyStatus.hour_start) < end)
        .where(col(HourlyStatus.current_status).isnot(None))
        .order_by(col(HourlyStatus.hour_start).asc())
    ).all()
    return [
        DatePoint(
            date=r.hour_start.date().isoformat(),
            ts=r.hour_start.strftime("%Y-%m-%dT%H:00"),
            value=r.current_status or 0,
        )
        for r in rows
    ]


@router.get(
    "/devices/{address}/readiness",
    response_model=BoomResponse[list[DatePoint]],
)
async def get_readiness(
    address: str,
    startDate: str | None = Query(None, description="开始日期 YYYY-MM-DD，与 endDate 均不传时默认滚动近24小时"),
    endDate: str | None = Query(None, description="结束日期 YYYY-MM-DD"),
    session: Session = Depends(get_session),
) -> BoomResponse[list[DatePoint]]:
    """2.2 获取训练准备度数据（用状态值替代）.

    Two modes (cross-day doc §4: trends default to the rolling last 24 h, with
    date-range history still supported):

    * **Rolling window** (no dates): hourly intraday status points (``ts``)
      over ``[now − 24h, now]`` — the body-state curve, continuous.
    * **Date range**: per-day readiness. The readiness chart substitutes the
      status value (boom §2.2 "取每天最高的状态值").
      ``READINESS_GRANULARITY`` selects the per-day source: ``"hourly"``
      (default) takes each day's max intraday hourly status; ``"daily"`` takes
      the frozen daily status. No fallback *between* sources, but *within* the
      selected source a day with no real value is carried from the last real
      value across a gap <= ``STALE_WINDOW_DAYS`` (LOCF, marked ``carried``); a
      larger gap is left as a real hole.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=[])

    if startDate is None and endDate is None:
        now = _dt.now()
        points = _hourly_readiness_window(
            session,
            device.id if device.id is not None else -1,
            now - timedelta(hours=24),
            now,
        )
        return BoomResponse(code=0, data=points)

    end = _parse_date(endDate) if endDate else _dt.now().date()
    start = _parse_date(startDate) if startDate else end - timedelta(days=6)
    if end < start:
        start, end = end, start

    if READINESS_GRANULARITY == "daily":
        points = _daily_readiness(
            session, device.id if device.id is not None else -1, start, end
        )
    else:
        points = _hourly_readiness(
            session, device.id if device.id is not None else -1, start, end
        )
    # LOCF: fill a day the source lacks with the last real value across a gap
    # <= STALE_WINDOW_DAYS (marked ``carried``); a larger gap is left a real hole.
    return BoomResponse(code=0, data=locf(points, start, end))

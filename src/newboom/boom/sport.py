"""6.x 运动记录 — GET /devices/{address}/sport_sessions (cross-day doc §6).

One continuous exercise session = one record, even when it crosses midnight or
the load-day boundary (「这3个小时应该是一条完整的运动记录，不能因为跨越凌晨0点
而拆分」). Sessions are detected from the per-minute load curve (contiguous
``MinuteMetric`` exercise minutes, ``tss_delta > 0`` = HR above the 45%-HRR
threshold, small idle-gap tolerance — config ``SPORT_SESSION_*``); each minute's
load delta was already attributed to its own day cycle at compute time, so a
session spanning a boundary keeps one complete record while its load lands in
the right cycles without double-counting (「各时段产生的负荷分别计入对应周期」).

The detector is provisional until a product spec defines sport sessions
properly; the endpoint shape (start/end/duration/load) is the minimum the doc
needs for a complete cross-day record.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from newboom.boom.schemas import BoomResponse
from newboom.database import get_session
from newboom.dayboundary import resolve_load_day
from newboom.model import Device, SportSession

router = APIRouter(tags=["运动记录"])


class SportSessionData(BaseModel):
    start: str = Field(..., description="开始时刻 YYYY-MM-DD HH:MM:SS")
    end: str = Field(..., description="结束时刻 YYYY-MM-DD HH:MM:SS")
    durationMin: int = Field(..., description="运动时长（分钟，按活跃分钟计）")
    totalLoad: float = Field(..., description="本次运动总负荷（S1+tss 增量累计）")
    totalTss: float = Field(..., description="本次运动 tss 累计")
    peakHr: int | None = Field(default=None, description="峰值心率 bpm")
    crossDay: bool = Field(
        default=False,
        description="True 当记录跨越日历日/负荷日边界（仍为一条完整记录，cross-day doc §6）",
    )


def _crosses_load_or_calendar_day(
    session: Session, device: Device, s: SportSession
) -> bool:
    """True when the record spans a calendar-day OR load-day boundary
    (SportSessionData.crossDay description, cross-day doc §6). The load-day
    check resolves both moments against the wake-anchored axis: a 05:00–09:00
    ride on a day whose wake boundary is 06:30 crosses the load-day boundary
    while staying inside one calendar day (audit L11) — the calendar-only
    comparison under-reported exactly that case.
    """
    last = s.end - timedelta(minutes=1)
    if s.start.date() != last.date():
        return True
    return resolve_load_day(session, device, s.start).day != resolve_load_day(
        session, device, last
    ).day



def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


@router.get(
    "/devices/{address}/sport_sessions",
    response_model=BoomResponse[list[SportSessionData]],
)
async def get_sport_sessions(
    address: str,
    startDate: str | None = Query(None, description="开始日期 YYYY-MM-DD，默认近7天"),
    endDate: str | None = Query(None, description="结束日期 YYYY-MM-DD，默认今天"),
    session: Session = Depends(get_session),
) -> BoomResponse[list[SportSessionData]]:
    """6.3 获取运动记录（完整跨日会话）.

    Sessions starting in ``[startDate, endDate]`` (default: the last 7 days),
    chronological. A missing device yields ``[]``.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=[])

    end = _parse_date(endDate) if endDate else datetime.now().date()
    start = _parse_date(startDate) if startDate else end - timedelta(days=6)
    if end < start:
        start, end = end, start

    rows = session.exec(
        select(SportSession)
        .where(SportSession.device_id == device.id if device.id is not None else -1)
        .where(col(SportSession.start) >= datetime(start.year, start.month, start.day))
        .where(col(SportSession.start) < datetime(end.year, end.month, end.day) + timedelta(days=1))
        .order_by(col(SportSession.start).asc())
    ).all()
    return BoomResponse(
        code=0,
        data=[
            SportSessionData(
                start=s.start.strftime("%Y-%m-%d %H:%M:%S"),
                end=s.end.strftime("%Y-%m-%d %H:%M:%S"),
                durationMin=s.minutes,
                totalLoad=round(s.total_load, 1),
                totalTss=round(s.total_tss, 1),
                peakHr=round(s.peak_hr) if s.peak_hr is not None else None,
                crossDay=_crosses_load_or_calendar_day(session, device, s),
            )
            for s in rows
        ],
    )
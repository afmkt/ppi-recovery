"""4.x 储能页面 — GET /devices/{address}/energy_*."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlmodel import Session, col, select

from newboom.boom.schemas import BoomResponse, DatePoint, StaleFields, TimePoint
from newboom.boom.staleness import locf, mark_stale
from newboom.config import FIRST_ENERGY, STALE_WINDOW_DAYS
from newboom.database import get_session
from newboom.dayboundary import resolve_request_day
from newboom.model import DailySummary, Device, MinuteMetric

router = APIRouter(tags=["储能"])


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


class EnergyStatusData(StaleFields):
    totalEnergy: int = Field(default=0, description="总储能值 0-100")
    energyProgress: int = Field(default=0, description="储能进度百分比 0-100")
    totalCharge: int = Field(default=0, description="总充能值")
    totalConsume: int = Field(default=0, description="总耗能值")
    energyIncomplete: bool = Field(
        default=False,
        description="True 当该日数据缺失、储能值无法完成计算（cross-day doc §7："
        "数据缺失与实际数值为 0 必须区分；此标记而非以 0 代替）",
    )
    energyChartData: list[TimePoint] = Field(
        default_factory=list, description="当日能量曲线数据"
    )


def _charge_consume(e_d: float, f_d: float) -> tuple[int, int]:
    """Provisional §4.1 ``totalCharge`` / ``totalConsume`` from the day's
    energy (``E_d`` / ``F_d``). The spec names these
    (总充能值 / 总耗能值) but gives no formula, so the mapping is isolated
    here for easy change: for now ``totalCharge`` is the morning starting
    energy ``E_d`` and ``totalConsume`` is the day's consumption
    ``E_d - F_d``, both as 0-100 product scores.
    """
    charge = round(100 * max(0.0, min(1.0, e_d)))
    consume = round(100 * max(0.0, min(1.0, e_d - f_d)))
    return charge, consume


def _energy_chart_data(session: Session, device_id: int, day: date) -> list[TimePoint]:
    """That night's per-minute energy as intraday HH:mm points.

    One point per ``MinuteMetric.total_energy`` (the F_(d,t) product score),
    keyed by ``night_date`` (~08:00→08:00), ordered chronologically.
    """
    rows = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(MinuteMetric.night_date == day)
        .order_by(col(MinuteMetric.timestamp).asc())
    ).all()
    return [
        TimePoint(
            time=m.timestamp.strftime("%H:%M"),
            value=m.total_energy,
        )
        for m in rows
    ]


@router.get(
    "/devices/{address}/energy_status",
    response_model=BoomResponse[EnergyStatusData],
)
async def get_energy_status(
    address: str,
    date: str | None = Query(None, description="查询日期 YYYY-MM-DD，不传默认当天"),
    session: Session = Depends(get_session),
) -> BoomResponse[EnergyStatusData]:
    """4.1 获取储能页面基础数据.

    Reads the precomputed ``DailySummary`` for the day.
    ``totalEnergy`` / ``energyProgress`` is the day-end remaining energy
    ``F_d`` (``energy_end_f``); an incomplete day (``F_d`` not finalized)
    retains the last valid minute energy (spec §8 "保留最近一次有效
    totalEnergy") and is flagged ``energyIncomplete`` (cross-day doc §7:
    missing data is marked, never shown as a real 0). ``totalCharge`` /
    ``totalConsume`` come from :func:`_charge_consume`; ``energyChartData`` is
    the day's per-minute energy curve — one continuous trajectory across day
    boundaries (cross-day doc §4: no nightly rebase). A missing device / day
    yields a zeroed payload with ``asOf=None`` / ``stale=True``. With a
    summary, ``asOf`` is its ``summary_date`` and ``stale`` True when older
    than ``STALE_WINDOW_DAYS``.

    Day resolution follows the load-day rule (cross-day doc §1/§7, see
    :func:`newboom.dayboundary.resolve_request_day`): no ``date`` serves the
    current load day; an explicit calendar-today inside the pre-wake window is
    clamped to it.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=EnergyStatusData(asOf=None, stale=True))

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
        return BoomResponse(code=0, data=EnergyStatusData(asOf=None, stale=True))

    as_of, stale = mark_stale(summary.summary_date, device=device)
    chart = _energy_chart_data(
        session, device.id if device.id else -1, summary.summary_date
    )
    e_d = summary.energy_start_e if summary.energy_start_e is not None else FIRST_ENERGY
    f_d = summary.energy_end_f
    if f_d is None:
        f_d = chart[-1].value / 100.0 if chart else e_d

    total_energy = round(100 * max(0.0, min(1.0, f_d)))
    charge, consume = _charge_consume(e_d, f_d)
    return BoomResponse(
        code=0,
        data=EnergyStatusData(
            totalEnergy=total_energy,
            energyProgress=total_energy,
            totalCharge=charge,
            totalConsume=consume,
            energyIncomplete=bool(summary.energy_incomplete),
            energyChartData=chart,
            asOf=as_of,
            stale=stale,
        ),
    )


def _energy_trend(
    session: Session, device_id: int, start: date, end: date
) -> list[DatePoint]:
    """Per-day body energy ``F_d`` (LOCF-filled, marked ``carried``). Fetches
    from ``start - STALE_WINDOW_DAYS`` so :func:`locf` can seed a leading carry,
    then clips back to ``[start, end]``; a day the source lacks is carried from
    the last real ``energy_end_f`` across a gap <= the window, else omitted."""
    rows = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(DailySummary.summary_date >= start - timedelta(days=STALE_WINDOW_DAYS))
        .where(DailySummary.summary_date <= end)
        .where(col(DailySummary.energy_end_f).isnot(None))
        .order_by(col(DailySummary.summary_date).asc())
    ).all()
    real = [
        DatePoint(
            date=r.summary_date.isoformat(),
            value=round(
                100
                * max(
                    0.0, min(1.0, r.energy_end_f if r.energy_end_f is not None else 1.0)
                )
            ),
        )
        for r in rows
    ]
    return locf(real, start, end)


@router.get(
    "/devices/{address}/energy_trend",
    response_model=BoomResponse[list[DatePoint]],
)
async def get_energy_trend(
    address: str,
    startDate: str | None = Query(None, description="开始日期 YYYY-MM-DD，与 endDate 均不传时默认滚动近24小时"),
    endDate: str | None = Query(None, description="结束日期 YYYY-MM-DD"),
    session: Session = Depends(get_session),
) -> BoomResponse[list[DatePoint]]:
    """4.2 获取身体储能趋势数据.

    Two modes (cross-day doc §4: 「趋势图默认展示从当前时间往前推24小时的数据，
    同时支持用户按日期查看历史数据」):

    * **Rolling window** (no ``startDate``/``endDate``): hourly ``total_energy``
      means over ``[now − 24h, now]`` as intraday points (``ts`` =
      ``YYYY-MM-DDTHH:00``) — the continuous energy trajectory, never reset.
    * **Date range** (explicit dates): per-day body energy ``F_d``
      (``energy_end_f``, 0-100); a day without a finalized energy is carried
      from the last real value across a gap <= ``STALE_WINDOW_DAYS`` (marked
      ``carried``), else omitted.

    A missing device yields ``[]``.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=[])

    if startDate is None and endDate is None:
        now = datetime.now()
        start = now - timedelta(hours=24)
        rows = session.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == device.id if device.id else -1)
            .where(col(MinuteMetric.timestamp) >= start)
            .where(col(MinuteMetric.timestamp) <= now)
            .order_by(col(MinuteMetric.timestamp).asc())
        ).all()
        by_hour: dict[datetime, list[int]] = {}
        for m in rows:
            hour = m.timestamp.replace(minute=0, second=0, microsecond=0)
            by_hour.setdefault(hour, []).append(m.total_energy)
        points = [
            DatePoint(
                date=hour.date().isoformat(),
                ts=hour.strftime("%Y-%m-%dT%H:00"),
                value=round(sum(vals) / len(vals)),
            )
            for hour, vals in sorted(by_hour.items())
        ]
        return BoomResponse(code=0, data=points)

    end = _parse_date(endDate) if endDate else date.today()
    start = _parse_date(startDate) if startDate else end - timedelta(days=6)
    if end < start:
        start, end = end, start
    points = _energy_trend(session, device.id if device.id else -1, start, end)
    return BoomResponse(code=0, data=points)

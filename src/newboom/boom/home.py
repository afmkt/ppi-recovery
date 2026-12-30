"""1.1 获取首页训练状态 — GET /devices/{address}/go."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from newboom.boom.load import day_total_load
from newboom.boom.schemas import BoomResponse, StaleFields
from newboom.boom.staleness import current_resting_hr, mark_stale
from newboom.database import get_session
from newboom.dayboundary import resolve_load_day
from newboom.model import DailySummary, Device, MinuteMetric

router = APIRouter(tags=["首页"])


class HealthStatus(BaseModel):
    status: int = Field(default=0, description="综合状态百分比 0-100")
    sleep: int = Field(default=0, description="睡眠状态百分比 0-100")
    load: int = Field(default=0, description="当日累计总负荷（= 负荷页 totalLoad）")


class HealthCardValues(BaseModel):
    heartRate: int = Field(default=0, description="当前心率 bpm")
    restingHeartRate: int = Field(default=0, description="静息心率 bpm")
    oxygen: int = Field(default=0, description="血氧饱和度 %")
    hrv: int = Field(default=0, description="心率变异性 ms(上一次设备传输）")


class GoDetails(BaseModel):
    supercompensationTime: str = Field(default="", description="超量恢复时间段")
    suggestion: str = Field(default="", description="训练建议（可选）")
    duration: str = Field(default="", description="建议时长（可选）")
    target: str = Field(default="", description="训练目标（可选）")


class GoData(StaleFields):
    healthStatus: HealthStatus = Field(default_factory=lambda d: HealthStatus(**d))
    boomGoText: str = Field(default="", description="BOOM GO 模块文案")
    energyPercentage: int = Field(default=0, description="储能环形图百分比 0-100")
    energyIncomplete: bool = Field(
        default=False,
        description="True 当日能量无法定稿（无有效分钟数据，环形图非真实值）——与 "
        "/energy_status 的 energyIncomplete 同源，首页与详情页一致（audit L2）",
    )
    healthCardValues: HealthCardValues = Field(
        default_factory=lambda d: HealthCardValues(**d)
    )
    details: GoDetails = Field(default_factory=lambda d: GoDetails(**d))


# --- helpers ---------------------------------------------------------------


def _latest_summary(session: Session, device_id: int) -> DailySummary | None:
    """The device's **current load day** summary (cross-day doc §1/§7): the day
    whose wake-anchored boundary contains *now* — at 00:30, while the user is
    still in the previous night's cycle, that is yesterday, so the home card
    keeps showing the day that is still accumulating instead of flipping to an
    empty calendar-today bucket (the home/detail inconsistency the doc fixes).
    Falls back to the most recent summary row when the current load day has no
    row yet (stale devices, first minutes of a new day), so ``asOf``/``stale``
    keep marking the value's real age. §1.1 has no ``date`` parameter."""
    device = session.exec(select(Device).where(Device.id == device_id)).first()
    current = resolve_load_day(session, device, datetime.now())
    summary = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .where(DailySummary.summary_date == current.day)
    ).first()
    if summary is not None:
        return summary
    return session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .order_by(col(DailySummary.summary_date).desc())
    ).first()


def _latest_heart_rate(session: Session, device_id: int) -> int:
    """The most recent 1-min heart rate as the 'current' HR card value; ``0``
    when the device has no ``MinuteMetric`` yet (mirrors body_metrics §7.1)."""
    row = session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .order_by(col(MinuteMetric.timestamp).desc())
    ).first()
    return round(row.heart_rate) if row and row.heart_rate is not None else 0


def _energy_percentage(session: Session, device_id: int, summary: DailySummary) -> int:
    """Day-end remaining energy ``F_d`` as a 0-100 ring value, mirroring energy
    §4.1 ``totalEnergy``: the finalized ``energy_end_f`` when the day is closed,
    else the last valid per-minute energy for the day, else the morning ``E_d``."""
    f_d = summary.energy_end_f
    if f_d is None:
        last = session.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == device_id)
            .where(MinuteMetric.night_date == summary.summary_date)
            .order_by(col(MinuteMetric.timestamp).desc())
        ).first()
        f_d = last.total_energy / 100.0 if last else summary.energy_start_e
    return round(100 * max(0.0, min(1.0, f_d)))


@router.get("/devices/{address}/go", response_model=BoomResponse[GoData])
async def get_home(
    address: str,
    session: Session = Depends(get_session),
) -> BoomResponse[GoData]:
    """1.1 获取首页训练状态.

    Assembles the home dashboard from the device's **current load day** summary
    (cross-day doc §1/§7: the wake-anchored day containing *now* — at 00:30 the
    previous, still-accumulating day — so home and the detail pages never drift
    apart after midnight; falls back to the latest row when the current day has
    none, with ``asOf``/``stale`` marking the real age):

    * ``healthStatus.status`` — the overall status: ``status_current`` (the
      latest hourly-adjusted value), else the frozen ``status_score`` — the same
      source as status §2.1 ``totalStatus``.
    * ``healthStatus.sleep`` — ``sleep_quality`` (= sleep §3.1 ``totalSleep``).
    * ``healthStatus.load`` — the day's actual accumulated total load
      (= load §5.1 ``totalLoad``; the finalized day total, or the last
      minute's cumulative load for the in-progress day — *not* ``load_score``,
      a fixed 65 status default in the first-7-days temporary mode).
    * ``boomGoText`` — the day's coaching text (``boom_go_text``).
    * ``energyPercentage`` — day-end energy ``F_d`` as a 0-100 ring
      (= energy §4.1 ``totalEnergy``; :func:`_energy_percentage`).
    * ``healthCardValues`` — ``heartRate`` the most recent 1-min HR
      (``MinuteMetric``), ``restingHeartRate`` the current resting HR via
      :func:`newboom.boom.staleness.current_resting_hr` (today's
      ``rest_heart_rate_val``, else the 7-day ``rest_heart_rate_avg`` baseline,
      else the no-data ``0`` — never a stale ``0`` when a value exists),
      ``oxygen`` the night SpO2 mean ``spo2_night_avg`` ÷10 (device-raw ×10,
      same as body_metrics §7.1 ``bloodOxygen``), ``hrv`` the night RMSSD mean
      ``hrv_night_val``.
    * ``details`` — the supercompensation recommendation (``supercomp_time`` /
      ``training_suggestion`` / ``training_duration`` / ``training_target``).

    A missing device or a device with no ``DailySummary`` yields a zeroed
    ``GoData`` (``BoomResponse`` carries no error field) with ``asOf=None`` /
    ``stale=True`` so the client can tell "no data" from a real zero. With a
    summary present, ``asOf`` is its ``summary_date`` and ``stale`` is True when
    that day is older than ``STALE_WINDOW_DAYS`` (device-local).
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=GoData(asOf=None, stale=True))

    device_id = device.id if device.id is not None else -1
    summary = _latest_summary(session, device_id)
    if summary is None:
        # No data at all -> zeroed values, but mark it so the UI knows it is
        # "no data" rather than a real zero.
        return BoomResponse(code=0, data=GoData(asOf=None, stale=True))

    as_of, stale = mark_stale(summary.summary_date, device=device)
    status = (
        summary.status_current
        if summary.status_current is not None
        else (summary.status_score or 0)
    )
    rhr = current_resting_hr(summary)
    oxygen = (
        round(summary.spo2_night_avg / 10) if summary.spo2_night_avg is not None else 0
    )
    hrv = round(summary.hrv_night_val) if summary.hrv_night_val is not None else 0

    return BoomResponse(
        code=0,
        data=GoData(
            healthStatus=HealthStatus(
                status=status,
                sleep=summary.sleep_quality or 0,
                load=day_total_load(session, device_id, summary),
            ),
            boomGoText=summary.boom_go_text or "",
            asOf=as_of,
            stale=stale,
            energyPercentage=_energy_percentage(session, device_id, summary),
            energyIncomplete=bool(summary.energy_incomplete),
            healthCardValues=HealthCardValues(
                heartRate=_latest_heart_rate(session, device_id),
                restingHeartRate=rhr,
                oxygen=oxygen,
                hrv=hrv,
            ),
            details=GoDetails(
                supercompensationTime=summary.supercomp_time or "",
                suggestion=summary.training_suggestion or "",
                duration=summary.training_duration or "",
                target=summary.training_target or "",
            ),
        ),
    )

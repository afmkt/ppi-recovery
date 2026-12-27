"""Cross-day boundary controls — wake confirmation / fallback time / day info.

Endpoints added for docs/cross-day-update.docx §3:

* ``POST /devices/{address}/wake_confirm`` — the user manually confirms the
  actual wake-up time when the device could not determine it (all-nighter,
  device off/disconnected, sleep-detection failure). The load day then
  re-accumulates from the confirmed moment instead of the 08:00 fallback; when
  an accurate ``Sleep`` record for the same night arrives later, the record
  wins and the worker's re-key stage recalculates from it (§3 「如果后续获取到
  了准确的睡眠数据，需要按照真实起床时间重新计算」).
* ``POST /devices/{address}/fallback_time`` — long-term night-shift users set
  their own backup boundary hour (§3 「长期上夜班的用户，可以自行设置备用时间」).
* ``GET  /devices/{address}/day_boundary`` — the currently resolved load-day
  boundary (day label, start, source, still-asleep flag) so the app can label
  the day correctly at midnight (§1 「凌晨0点只更新日历日期」) and explain
  why a reset happens when it does.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from newboom.boom.schemas import BoomMessage, BoomResponse
from newboom.database import get_session
from newboom.dayboundary import (
    fallback_hour,
    request_rekey,
    resolve_boundary,
    still_asleep,
)
from newboom.model import Device, WakeConfirmation

router = APIRouter(tags=["跨日边界"])

_TIME_FMT = "%Y-%m-%d %H:%M:%S"


class WakeConfirmRequest(BaseModel):
    wakeTime: str = Field(
        ..., description="确认的起床时刻 YYYY-MM-DD HH:MM:SS（设备本地时间）"
    )
    note: str | None = Field(default=None, description="可选备注")


class FallbackTimeRequest(BaseModel):
    hour: int = Field(..., ge=0, le=23, description="备用日界小时 0-23（设备本地）")


class DayBoundaryData(BaseModel):
    day: str = Field(..., description="当前负荷日 YYYY-MM-DD（凌晨0点不变，起床/备用时间才翻页）")
    start: str = Field(..., description="当前负荷日的起始时刻（起床/确认/备用时间）")
    source: str = Field(
        ..., description="边界来源：wake=真实起床 | manual=手动确认 | fallback=备用时间(默认08:00)"
    )
    calendarDate: str = Field(..., description="当前日历日期（凌晨0点只更新此值）")
    sleeping: bool = Field(default=False, description="最近数据呈睡眠状态（08:00 仍在睡则等待起床，不重置）")
    fallbackHour: int = Field(..., description="生效的备用日界小时")


@router.post("/devices/{address}/wake_confirm", response_model=BoomMessage)
async def confirm_wake(
    address: str,
    req: WakeConfirmRequest,
    session: Session = Depends(get_session),
) -> BoomMessage:
    """§3 手动确认起床时间.

    Upserts a ``WakeConfirmation`` on ``(device, wake_time)`` (idempotent) and
    rewinds the re-key watermark so the worker recalculates the affected days
    from the confirmed wake within one cycle. An accurate Sleep record for the
    same night supersedes the confirmation when it settles (real data wins).
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomMessage(code=1, msg="device not found")
    try:
        wake = datetime.strptime(req.wakeTime, _TIME_FMT)
    except ValueError:
        return BoomMessage(code=1, msg="wakeTime must be YYYY-MM-DD HH:MM:SS")

    existing = session.exec(
        select(WakeConfirmation)
        .where(WakeConfirmation.device_id == device.id)
        .where(col(WakeConfirmation.wake_time) == wake)
    ).first()
    if existing is None:
        session.add(
            WakeConfirmation(
                device_id=device.id or 0, wake_time=wake, note=req.note
            )
        )
    elif req.note is not None:
        existing.note = req.note
        session.add(existing)
    session.commit()
    # Recalculate from the confirmed wake (the re-key stage runs on the next
    # worker cycle; calling it here too would duplicate work for no benefit).
    request_rekey(session, device.id or 0)
    return BoomMessage(code=0, msg="")


@router.post("/devices/{address}/fallback_time", response_model=BoomMessage)
async def set_fallback_time(
    address: str,
    req: FallbackTimeRequest,
    session: Session = Depends(get_session),
) -> BoomMessage:
    """§3 设置备用日界时间（长期夜班用户）.

    Sets ``Device.fallback_wake_hour`` — the hour at which the load day
    re-accumulates when the wake time is unknown. ``None``-equivalent behaviour
    (the global 08:00 default) is restored by passing the default hour.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomMessage(code=1, msg="device not found")
    device.fallback_wake_hour = req.hour
    session.add(device)
    session.commit()
    # The boundary moved: recalculate recent days under the new fallback hour.
    request_rekey(session, device.id or 0)
    return BoomMessage(code=0, msg="")


@router.get(
    "/devices/{address}/day_boundary", response_model=BoomResponse[DayBoundaryData]
)
async def get_day_boundary(
    address: str,
    session: Session = Depends(get_session),
) -> BoomResponse[DayBoundaryData]:
    """当前负荷日边界（§1/§2/§3 的运行时视图）.

    ``day`` only changes when the boundary passes (wake / manual confirm /
    fallback hour) — at midnight ``calendarDate`` rolls but ``day`` does not,
    which is exactly the §1 rule the app needs to label the day correctly.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=1, data=None)
    now = datetime.now()
    b = resolve_boundary(session, device, now)
    device_id = device.id if device.id is not None else -1
    return BoomResponse(
        code=0,
        data=DayBoundaryData(
            day=b.day.isoformat(),
            start=b.start.strftime(_TIME_FMT),
            source=b.source,
            calendarDate=now.date().isoformat(),
            sleeping=still_asleep(session, device_id, now),
            fallbackHour=fallback_hour(device),
        ),
    )
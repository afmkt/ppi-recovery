from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, col, select

from newboom.config import CLOCK_SKEW_TOLERANCE_S
from newboom.database import get_session, run_write
from newboom.dayboundary import request_rekey
from newboom.model import PPI, ActivityState, Device, Progress, Sleep, Task
from newboom.schema import ApiResponse
from newboom.storage import list_uploaded_files, load_data_from_file, save_data_to_file

logger = logging.getLogger("newboom.upload")


def midnight_days_ago(days: int) -> datetime:
    """Naive local midnight a specified number of days ago (matches local storage)."""
    now = datetime.now()
    days_ago = now - timedelta(days=days)
    return days_ago.replace(hour=0, minute=0, second=0, microsecond=0)


def clock_skew_guard(session: Session, device_id: int, times: list[datetime]) -> None:
    """Cross-day doc §7: 「用户跨时区旅行、修改手机时间，不能造成数据重复、丢失或
    重复重置」+ late-sync recovery.

    Two cases, one mechanism — roll the event-time cursors (``MINUTE_METRIC``,
    ``SPORT_SESSION``) back so the re-covered range is reprocessed (the
    per-minute stage upserts by timestamp, so reprocessing neither duplicates
    nor loses rows):

    * **Clock jump backwards** (incoming PPI older than the device's newest PPI
      by more than ``CLOCK_SKEW_TOLERANCE_S``): without the rollback the cursor
      (``PPI.time > end_time``) would silently skip the re-covered data until
      the clock climbs back past it — data loss.
    * **Late sync** (device offline for days, then a burst of older data): the
      same rollback reprocesses the whole arrived range by actual event time,
      and the re-key/finalize stages rebuild the affected days' summaries.

    The guard compares against the newest stored PPI *before* this batch's rows
    are inserted, and only ever moves the cursor backwards.
    """
    if not times:
        return
    min_t = min(times)
    latest = session.exec(
        select(PPI.time)
        .where(PPI.device_id == device_id)
        .order_by(col(PPI.time).desc())
        .limit(1)
    ).first()
    if latest is None or min_t >= latest - timedelta(seconds=CLOCK_SKEW_TOLERANCE_S):
        return
    logger.warning(
        "clock skew / late sync for device %s: incoming PPI from %s is older than "
        "stored newest %s; rolling the MinuteMetric cursor back to reprocess",
        device_id,
        min_t,
        latest,
    )
    # Both event-time cursors must move back together: MINUTE_METRIC
    # (re-bucket + continuous energy trajectory) and SPORT_SESSION — sessions
    # in the re-covered range would otherwise never be detected, since that
    # cursor only ever moves forward (audit M3).
    for task in (Task.MINUTE_METRIC, Task.SPORT_SESSION):
        progress = session.exec(
            select(Progress)
            .where(Progress.device_id == device_id)
            .where(Progress.task == task)
        ).first()
        if progress is not None and (
            progress.end_time is None
            or min_t - timedelta(seconds=1) < progress.end_time
        ):
            progress.end_time = min_t - timedelta(seconds=1)
            session.add(progress)


router = APIRouter()

"""
{
	"device": "BOOM-0001",
	"address": "AA:BB:CC:DD:EE:FF",
	"timezone": "08:00",
	"datas": [
        { 
            "time": "2026-10-08 02:13:07", 
            "hr": 62, 
            "spo2": 950, 
            "ppi": 980, 
            "activity": 1,
            "steps": 8312,
            "calorie": 42350
        }
    ]
}

see docs/new-interface-1.md for the new interface design

``steps`` / ``calorie`` are optional daily-cumulative device-raw counters
(``calorie`` ×100: 42350 = 423.50 kcal); rows without them (old firmware)
store NULL.
"""


class PPIRow(BaseModel):
    time: str
    hr: int
    spo2: int
    ppi: int
    activity: ActivityState
    # Daily-cumulative, device raw (new-interface-1.md §1). Optional so an
    # old-firmware payload without the fields still validates; stored as NULL.
    steps: int | None = None
    calorie: int | None = None


class PPIUploadRequest(BaseModel):
    device: str
    address: str
    timezone: str
    datas: list[PPIRow]


@router.get("/ppi", response_model=ApiResponse)
async def get_ppi(
    start: datetime | None = None,
    end: datetime | None = None,
    skip: int = Query(
        default=0, ge=0, description="Number of records to skip (for pagination)"
    ),
    limit: int = Query(
        default=1000, ge=1, le=10000, description="Max number of records to return"
    ),
    session: Session = Depends(get_session),
):
    """
    Endpoint to retrieve PPI data within a specified time range.
    """

    query = select(PPI)
    if not start:
        start = midnight_days_ago(7)
    if start:
        query = query.where(PPI.time >= start)
    if end:
        query = query.where(PPI.time <= end)
    query = query.order_by(col(PPI.time))
    query = query.offset(skip).limit(limit)
    ppi_data = session.exec(query).all()

    return ApiResponse(
        ok=True,
        data=[ppi.model_dump() for ppi in ppi_data],
    )


@router.post("/ppi", response_model=ApiResponse)
async def upload_ppi(
    ppi_data: PPIUploadRequest, session: Session = Depends(get_session)
):
    # The file write is idempotent (hash-named) and independent of the DB, so it
    # happens once, outside the retried unit.
    filename = save_data_to_file(ppi_data.model_dump(), "ppi", ppi_data.device)

    # One atomic, retryable unit: the device create/update and the PPI upserts
    # commit together. PPI inserts are upserts on (device_id, time), so a retry
    # after a transient lock neither duplicates nor loses rows.
    def _upsert(s: Session) -> int:
        device = s.exec(select(Device).where(Device.mac == ppi_data.address)).first()
        if not device:
            device = Device(
                name=ppi_data.device, mac=ppi_data.address, tz=ppi_data.timezone
            )
            s.add(device)
        elif device.tz != ppi_data.timezone:
            device.tz = ppi_data.timezone
            s.add(device)
        s.flush()  # assign device.id for the upserts below
        assert device.id is not None
        device_id = device.id
        clock_skew_guard(
            s, device_id, [datetime.strptime(row.time, "%Y-%m-%d %H:%M:%S") for row in ppi_data.datas]
        )
        for row in ppi_data.datas:
            local_time = datetime.strptime(row.time, "%Y-%m-%d %H:%M:%S")
            stmt = (
                insert(PPI)
                .values(
                    time=local_time,
                    hr=row.hr,
                    spo2=row.spo2,
                    ppi=row.ppi,
                    activity=row.activity,
                    steps=row.steps,
                    calorie=row.calorie,
                    device_id=device_id,
                )
                .on_conflict_do_update(
                    index_elements=["device_id", "time"],
                    set_={
                        "hr": row.hr,
                        "spo2": row.spo2,
                        "ppi": row.ppi,
                        "activity": row.activity,
                        "steps": row.steps,
                        "calorie": row.calorie,
                        "fresh": True,
                    },
                )
            )
            s.execute(stmt)
        s.commit()
        return device_id

    device_id = run_write(session, _upsert)
    return ApiResponse(
        ok=True,
        message="PPI data uploaded successfully",
        file=filename,
        device_id=device_id,
        processed=len(ppi_data.datas),
    )


"""
{
	"device": "BOOM-0001",
	"address": "AA:BB:CC:DD:EE:FF",
	"timezone": "08:00",
	"datas": [
		{
			"time": "2026-10-08 07:30:00",
			"sleepOnsetTime": 25200,
			"awakeTime": 1800,
			"lightSleepPeriod": 14400,
			"deepSleepPeriod": 7200,
			"otherSleepPeriod": 1800,
			"heartRateRest": 55
		}
	]
}

see docs/new-interface.md for the new interface design
"""


class SleepRow(BaseModel):
    time: str
    sleepOnsetTime: int
    awakeTime: int
    lightSleepPeriod: int
    deepSleepPeriod: int
    otherSleepPeriod: int
    heartRateRest: int


class SleepUploadRequest(BaseModel):
    device: str
    address: str
    timezone: str
    datas: list[SleepRow]


@router.get("/sleep", response_model=ApiResponse)
async def get_sleep(
    start: datetime | None = None,
    end: datetime | None = None,
    skip: int = Query(
        default=0, ge=0, description="Number of records to skip (for pagination)"
    ),
    limit: int = Query(
        default=1000, ge=1, le=10000, description="Max number of records to return"
    ),
    session: Session = Depends(get_session),
):
    """
    Endpoint to retrieve Sleep data within a specified time range.
    """

    query = select(Sleep)
    if not start:
        start = midnight_days_ago(7)
    if start:
        query = query.where(Sleep.time >= start)
    if end:
        query = query.where(Sleep.time <= end)
    query = query.order_by(col(Sleep.time))
    query = query.offset(skip).limit(limit)
    sleep_data = session.exec(query).all()

    return ApiResponse(
        ok=True,
        data=[sleep.model_dump() for sleep in sleep_data],
    )


@router.post("/sleep", response_model=ApiResponse)
async def upload_sleep(
    sleep_data: SleepUploadRequest, session: Session = Depends(get_session)
):
    # The file write is idempotent (hash-named) and independent of the DB, so it
    # happens once, outside the retried unit.
    filename = save_data_to_file(sleep_data.model_dump(), "sleep", sleep_data.device)

    # One atomic, retryable unit: the device create/update and the Sleep upserts
    # commit together. Sleep inserts are upserts on (device_id, time), so a retry
    # after a transient lock neither duplicates nor loses rows.
    def _upsert(s: Session) -> int:
        device = s.exec(select(Device).where(Device.mac == sleep_data.address)).first()
        if not device:
            device = Device(
                name=sleep_data.device, mac=sleep_data.address, tz=sleep_data.timezone
            )
            s.add(device)
        elif device.tz != sleep_data.timezone:
            device.tz = sleep_data.timezone
            s.add(device)
        s.flush()  # assign device.id for the upserts below
        assert device.id is not None
        device_id = device.id
        for row in sleep_data.datas:
            local_time = datetime.strptime(row.time, "%Y-%m-%d %H:%M:%S")
            stmt = (
                insert(Sleep)
                .values(
                    time=local_time,
                    timezone=sleep_data.timezone,
                    sleep_onset_time=row.sleepOnsetTime,
                    awake_time=row.awakeTime,
                    light_sleep_period=row.lightSleepPeriod,
                    deep_sleep_period=row.deepSleepPeriod,
                    other_sleep_period=row.otherSleepPeriod,
                    heart_rate_rest=row.heartRateRest,
                    device_id=device_id,
                )
                .on_conflict_do_update(
                    index_elements=["device_id", "time"],
                    set_={
                        "timezone": sleep_data.timezone,
                        "sleep_onset_time": row.sleepOnsetTime,
                        "awake_time": row.awakeTime,
                        "light_sleep_period": row.lightSleepPeriod,
                        "deep_sleep_period": row.deepSleepPeriod,
                        "other_sleep_period": row.otherSleepPeriod,
                        "heart_rate_rest": row.heartRateRest,
                        "fresh": True,
                    },
                )
            )
            s.execute(stmt)
        s.commit()
        # Cross-day doc §3: a newly settled / corrected main sleep means the
        # minutes keyed under the provisional boundary must be re-keyed from the
        # real wake time — rewind the re-key watermark for the worker stage.
        request_rekey(s, device_id)

        return device_id

    device_id = run_write(session, _upsert)
    return ApiResponse(
        ok=True,
        message="Sleep data uploaded successfully",
        device_id=device_id,
        processed=len(sleep_data.datas),
        file=filename,
    )


@router.get("/file/{file_path:path}", response_model=ApiResponse)
async def get_uploaded_file(file_path: str):
    """
    Endpoint to retrieve the uploaded file.
    """
    content = load_data_from_file(file_path)
    return ApiResponse(
        ok=True,
        file=file_path,
        data=content,
    )


@router.get("/file", response_model=ApiResponse)
async def list_uploaded_files_api(start: date | None = None, end: date | None = None):
    """
    Endpoint to list all uploaded files.
    """

    files = list_uploaded_files(start=start, end=end)
    return ApiResponse(
        ok=True,
        data=files,
    )

"""恢复分数页面 — GET /devices/{address}/recovery_status,
GET /devices/{address}/recovery_structure,
POST /devices/{address}/sleep_target.

Reads the precomputed recovery fields off ``DailySummary`` (written nightly by
:mod:`newboom.boom_recovery` once the night settles at wake-up) and maps the
score onto the doc §9 display bands. ``score`` is ``None`` — never 0 — when the
night has insufficient data (§8/§10); ``confidence`` / ``baselineNights`` /
coverage ratios tell the UI why.

``recovery_structure`` (and the same payload nested as ``structure`` on the
card) serves the 夜间自主状态 chart of docs/recovery_status_ui.pdf — the docx
§11 "Recovery Process" output on a minute-to-hour scale. It is computed at read
time from ``WindowMetric`` rows (:mod:`newboom.boom.recovery_structure`), so a
night that has not settled yet still charts while its score stays ``null``.
"""

from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from newboom.boom.recovery_structure import (
    NightStructure,
    latest_window_night,
    load_night_structure,
)
from newboom.boom.schemas import BoomMessage, BoomResponse, StaleFields
from newboom.boom.staleness import mark_stale
from newboom.boom_recovery import night_sleep_start
from newboom.config import (
    DEFAULT_SLEEP_TARGET_H,
    RECOVERY_COVERAGE_GOOD,
    RECOVERY_COVERAGE_MIN,
    recovery_band,
)
from newboom.database import get_session
from newboom.model import DailySummary, Device

router = APIRouter(tags=["恢复分数"])


class RecoveryStatusData(StaleFields):
    """恢复分数卡片载荷（分值为 null 时表示暂不评分，不得显示为 0）."""

    score: int | None = Field(
        default=None, description="恢复分数 0-100；null = 数据不足暂不评分"
    )
    band: str = Field(
        default="", description="§9 展示分档：恢复非常充分/恢复良好/恢复一般/恢复不足/恢复明显受限"
    )
    baseScore: float | None = Field(default=None, description="基础恢复分 Sbase")
    physScore: float | None = Field(default=None, description="生理恢复水平 Sphys")
    processScore: float | None = Field(default=None, description="夜间恢复过程 Sprocess")
    trendDelta: float | None = Field(
        default=None, description="多日趋势修正 Δtrend，[-15, +5]"
    )
    kSleep: float | None = Field(default=None, description="睡眠充足度系数 Ksleep")
    kDebt: float | None = Field(default=None, description="历史睡眠缺口系数 Kdebt")
    sleepDebtH: float | None = Field(
        default=None, description="累计睡眠缺口 D（小时），当晚更新后、供次日使用"
    )
    tsleepH: float | None = Field(default=None, description="当晚实际睡眠时长 Tsleep（小时）")
    sleepStart: str | None = Field(
        default=None,
        description="该夜入睡时刻（bedtime = Sleep.time − sleepOnsetTime，取当晚主睡眠记录），"
        "设备本地时间 YYYY-MM-DD HH:MM:SS；null = 该夜无已结算睡眠记录，无法确定入睡时刻"
        "（与 structure.timeBase.recordStart 的记录起点不同）",
    )
    sleepTargetH: float = Field(
        default=DEFAULT_SLEEP_TARGET_H, description="个人睡眠需求 Tneed（小时）"
    )
    timeCoverage: float | None = Field(
        default=None, description="时域数据覆盖率 0-100（%）"
    )
    freqCoverage: float | None = Field(
        default=None, description="频域数据覆盖率 0-100（%）"
    )
    lowCoverage: bool = Field(
        default=False,
        description="§10: True 当覆盖率落在 [70%, 90%) —— 仍参与计算但降低数据置信度",
    )
    baselineNights: int | None = Field(
        default=None, description="基线窗口内的合格夜数（28 天内）"
    )
    confidence: str | None = Field(
        default=None,
        description="基线成熟度：null = 积累期（暂不评分），trial = 试算（7-13 夜），"
        "formal = 正式（≥14 夜）",
    )
    structure: NightStructure | None = Field(
        default=None,
        description="夜间自主结构图表数据（docs/recovery_status_ui.pdf：LF/HF 曲线 + 色带片段 "
        "+ restorative_sleep_min 汇总）；null = 该夜无窗口数据。与评分独立：未结算的夜可以有"
        "图表而 score 仍为 null。与 /recovery_structure 返回同一载荷",
    )


# ``recovery_band`` is imported from config (the canonical §9 band source,
# shared with the dashboard) and stays importable from this module for callers.


def _coverage_pct(value: float | None) -> float | None:
    return round(value * 100, 2) if value is not None else None


def _sleep_start_str(session: Session, device_id: int, night: date) -> str | None:
    """该夜入睡时刻字符串（与 structure.timeBase.recordStart 同格式）；无法确定时 None."""
    bed = night_sleep_start(session, device_id, night)
    return bed.strftime("%Y-%m-%d %H:%M:%S") if bed is not None else None


def _low_coverage(*coverages: float | None) -> bool:
    """§10: a coverage in [COVERAGE_MIN, COVERAGE_GOOD) still computes but is
    flagged as reduced-confidence. Below MIN the module is already dropped (or
    the night unscored), which the null score / null sub-scores express."""
    return any(
        c is not None and RECOVERY_COVERAGE_MIN <= c < RECOVERY_COVERAGE_GOOD
        for c in coverages
    )


@router.get(
    "/devices/{address}/recovery_status",
    response_model=BoomResponse[RecoveryStatusData],
)
async def get_recovery_status(
    address: str,
    date: str | None = Query(None, description="查询日期 YYYY-MM-DD，不传默认最新"),
    session: Session = Depends(get_session),
) -> BoomResponse[RecoveryStatusData]:
    """恢复分数页面基础数据.

    Reads the target day's (default: latest) ``DailySummary`` recovery fields.
    A missing device / day, or a night the recovery stage has not scored yet,
    yields ``score=null`` with ``asOf`` / ``stale`` marked per the usual
    current-card contract — the UI must render "暂不评分", never 0.

    ``structure`` carries the night's chart payload (docs/recovery_status_ui.pdf)
    for the same night as the card: the summary's night when a ``DailySummary``
    exists, otherwise the latest night with window data — chart availability is
    independent of scoring, so an unsettled night charts while the score waits.

    ``sleepStart`` answers "when did the night's sleep begin": the bedtime off
    the night's main ``Sleep`` record (``Sleep.time − sleepOnsetTime``), the same
    interval the score is built over. It is ``null`` when the night has no
    settled ``Sleep`` record — distinct from ``structure.timeBase.recordStart``,
    which is merely when the recording started (often the 08:00 night boundary).
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(
            code=0,
            data=RecoveryStatusData(
                asOf=None, stale=True, sleepTargetH=DEFAULT_SLEEP_TARGET_H
            ),
        )

    if date:
        target = datetime.strptime(date, "%Y-%m-%d").date()
        summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device.id)
            .where(DailySummary.summary_date == target)
        ).first()
    else:
        summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device.id)
            .order_by(col(DailySummary.summary_date).desc())
        ).first()

    tneed = (
        float(device.sleep_target_hours)
        if device.sleep_target_hours
        else DEFAULT_SLEEP_TARGET_H
    )
    if summary is None:
        as_of, stale = mark_stale(None, device=device)
        # 未结算的夜（尚无 DailySummary）仍已有窗口数据：图表照常展示。
        night = latest_window_night(session, device.id)
        structure = (
            load_night_structure(session, device.id, night, tz=device.tz)
            if night is not None
            else None
        )
        sleep_start = (
            _sleep_start_str(session, device.id, night) if night is not None else None
        )
        return BoomResponse(
            code=0,
            data=RecoveryStatusData(
                asOf=as_of,
                stale=stale,
                sleepTargetH=tneed,
                structure=structure,
                sleepStart=sleep_start,
            ),
        )

    as_of, stale = mark_stale(summary.summary_date, device=device)
    structure = load_night_structure(
        session, device.id, summary.summary_date, tz=device.tz
    )
    sleep_start = _sleep_start_str(session, device.id, summary.summary_date)
    return BoomResponse(
        code=0,
        data=RecoveryStatusData(
            structure=structure,
            sleepStart=sleep_start,
            score=summary.recovery_score,
            band=recovery_band(summary.recovery_score),
            baseScore=summary.recovery_base_score,
            physScore=summary.recovery_phys_score,
            processScore=summary.recovery_process_score,
            trendDelta=summary.recovery_trend_delta,
            kSleep=summary.recovery_k_sleep,
            kDebt=summary.recovery_k_debt,
            sleepDebtH=summary.sleep_debt_h,
            tsleepH=summary.recovery_tsleep_h,
            sleepTargetH=tneed,
            timeCoverage=_coverage_pct(summary.recovery_time_coverage),
            freqCoverage=_coverage_pct(summary.recovery_freq_coverage),
            lowCoverage=_low_coverage(
                summary.recovery_time_coverage, summary.recovery_freq_coverage
            ),
            baselineNights=summary.recovery_baseline_nights,
            confidence=summary.recovery_confidence,
            asOf=as_of,
            stale=stale,
        ),
    )


@router.get(
    "/devices/{address}/recovery_structure",
    response_model=BoomResponse[NightStructure],
)
async def get_recovery_structure(
    address: str,
    date: str | None = Query(
        None, description="查询夜次日期 YYYY-MM-DD，不传默认最近一个有窗口数据的夜次"
    ),
    session: Session = Depends(get_session),
) -> BoomResponse[NightStructure]:
    """夜间自主状态图表数据（docs/recovery_status_ui.pdf）.

    LF/HF 曲线（原始 + 9 点居中中位数）、合并色带片段与整晚汇总（含
    ``restorativeSleepMin``），由该夜 ``WindowMetric`` 行在读取时计算
    （:mod:`newboom.boom.recovery_structure`）。统计口径为整段夜间记录
    （PDF §04），与评分侧 ``recovery_sleep_duration_min``（睡眠区间口径）
    有意不同。设备或夜次无窗口数据时 ``data`` 为 null；与评分卡片不同，
    未结算的夜（尚无 ``DailySummary``）也可以出图。
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomResponse(code=0, data=None)

    if date:
        night = datetime.strptime(date, "%Y-%m-%d").date()
    else:
        night = latest_window_night(session, device.id)
    structure = (
        load_night_structure(session, device.id, night, tz=device.tz)
        if night is not None
        else None
    )
    return BoomResponse(code=0, data=structure)


class SleepTargetRequest(BaseModel):
    hours: float = Field(..., gt=0, le=24, description="个人睡眠需求 Tneed，单位小时")


@router.post("/devices/{address}/sleep_target", response_model=BoomMessage)
async def set_sleep_target(
    address: str,
    body: SleepTargetRequest,
    session: Session = Depends(get_session),
) -> BoomMessage:
    """§6.1 设置个人睡眠需求 Tneed（未设置时按 8 小时计算）.

    Persists ``Device.sleep_target_hours``; subsequent recovery computations
    (and the debt chain replay) use it in place of the 8-hour default. Stored
    values apply to the whole replayed debt chain — the doc gives no
    retroactivity rule, so the current target is simply the current target.
    """
    device = session.exec(select(Device).where(Device.mac == address)).first()
    if device is None:
        return BoomMessage(code=1, msg=f"device not found: {address}")
    device.sleep_target_hours = float(body.hours)
    session.add(device)
    session.commit()
    return BoomMessage(code=0, msg="")
"""Recovery-structure payload — the 夜间自主状态 chart of
``docs/recovery_status_ui.pdf``: per-window LF/HF curve, merged colour-band
segments and the one-night summary (incl. ``restorative_sleep_min``).

Computed **at read time** from the persisted ``WindowMetric`` rows (no episodes
table), sharing the smoothing kernel and the segment-merging rules with the
write-time pipeline via :mod:`newboom.night_structure` — the same maths the
offline reference ``docs/recovery_v06.py`` produced
``night_structure_summary.csv`` / ``autonomic_state_episodes.csv`` from.

Two surfaces serve this one payload (both in :mod:`newboom.boom.recovery`):
``GET /devices/{address}/recovery_structure`` and the nested ``structure``
field of ``GET /devices/{address}/recovery_status``.

Statistical basis: the night's **sleep interval** ``[bed, wake]`` off its main
``Sleep`` record — the same interval the recovery score is built over, so the
card's curve, segments and ``restorativeSleepMin`` describe exactly the night
the score describes. This replaces the former whole-record basis (PDF §04
统计边界: windows keyed by ``WindowMetric.night_date``): the 08:00 fold splits
nights that straddle it across buckets, so the keyed windows were not the
night being scored (live regression: device C7:2C:06:26:6E:79's chart rendered
the wake day's daytime). Windows are selected by overlap with the interval —
the same rule the scoring side uses. ``restorativeSleepMin`` and the score-side
``DailySummary.recovery_sleep_duration_min`` now share the interval; their
algorithms still differ (LF/HF band classification vs rest-ratio accounting),
so the two numbers can still differ, but they are no longer on different
periods.
"""

from __future__ import annotations

from datetime import date

import numpy as np
from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from newboom.boom.nights import record_bounds
from newboom.model import Sleep, WindowMetric, WindowState
from newboom.night_structure import merge_state_segments, smooth_lf_hf_median

# Fixed key order for the per-state maps in the summary.
_STATE_ORDER = (
    WindowState.PARASYMPATHETIC,
    WindowState.TRANSITION,
    WindowState.SYMPATHETIC,
)


class StructureTimeBase(BaseModel):
    """Axis basis: relative minutes plus whatever is needed for clock labels."""

    recordStart: str = Field(
        ..., description="记录起点（首窗开始时刻），设备本地时间 YYYY-MM-DD HH:MM:SS"
    )
    timezone: str | None = Field(
        default=None,
        description="设备时区偏移，如 '08:00'；null 时 UI 只展示相对时间",
    )
    durationMin: float = Field(
        ..., description="夜间记录时长 T（分钟）：首窗开始 → 末窗结束"
    )


class StructureSummary(BaseModel):
    """One night's aggregates — 先汇总，再按分钟显示：the UI's top cumulative
    reads ``restorativeSleepMin`` from here, never re-sums the segments, so
    clicking a segment can never change it."""

    restorativeSleepMin: float | None = Field(
        default=None,
        description="恢复性睡眠时长（分钟）：睡眠区间 [bed, wake] 内副交感主导片段累计（未舍入）。"
        "null = 无有效分类（显示“暂无有效数据”）；0 = 有有效分类但无蓝色片段。"
        "口径与恢复评分一致（睡眠区间）：与睡眠页 recoverySleepDuration 同期、算法不同",
    )
    parasympatheticH: float | None = Field(
        default=None,
        description="副交感主导时长（小时）；不变量 60 × 本值 == restorativeSleepMin == "
        "所有 parasympathetic 片段 durationMin 之和（均用未舍入原值）",
    )
    stepMin: float | None = Field(
        default=None,
        description="Δ：有效中心点相邻时间差的中位数（分钟），无可用间隔时回退 1",
    )
    validWindowCount: int = Field(
        default=0, description="已分类窗口数（state != invalid），占比的分母"
    )
    invalidWindowCount: int = Field(
        default=0, description="未分类窗口数（斜纹渲染，不计入任何占比分母）"
    )
    stateMinutes: dict[str, float] = Field(
        default_factory=dict,
        description="各状态累计分钟数（窗口数 × Δ），键：parasympathetic/transition/sympathetic；"
        "无有效分类时为空",
    )
    statePct: dict[str, float] = Field(
        default_factory=dict,
        description="各状态占有效时间百分比（%），分母剔除 invalid；无有效分类时为空",
    )
    parasympatheticEpisodeCount: int = Field(
        default=0, description="蓝色（副交感主导）片段数量"
    )
    parasympatheticMaxMin: float | None = Field(
        default=None, description="最长蓝色片段时长（分钟）"
    )


class StructureCurvePoint(BaseModel):
    """One window on the shared curve/band time axis (window centre)."""

    tMin: float = Field(..., description="窗中心时刻，距记录起点的分钟数")
    lfHf: float | None = Field(
        default=None, description="原始 LF/HF（浅线）；null = 该窗无频域结果"
    )
    lfHfSmooth: float | None = Field(
        default=None,
        description="9 点居中中位数（深线）；lfHf 为 null 时仍可能非空——居中平滑会用邻窗"
        "为缺值窗口生成标签",
    )
    state: str = Field(
        ..., description="parasympathetic / transition / sympathetic / invalid"
    )


class StructureSegment(BaseModel):
    """One merged colour-band segment; ``[startMin, endMin)`` is half-open and
    segments are chronological with stable ``id``s, so “点击恰在交界选中下一段”
    is deterministic client-side logic."""

    id: int = Field(..., description="片段序号，从 1 起按时间排序")
    state: str = Field(..., description="parasympathetic / transition / sympathetic")
    startMin: float = Field(
        ..., description="片段起点（首中心 − Δ/2），距记录起点的分钟数"
    )
    endMin: float = Field(..., description="片段终点（末中心 + Δ/2），半开区间右端")
    durationMin: float = Field(..., description="windowCount × Δ")
    windowCount: int = Field(..., description="片段包含的窗口数")
    lfHfMedian: float | None = Field(
        default=None, description="片段内平滑比值的中位数"
    )


class NightStructure(BaseModel):
    """The full chart payload for one night (or ``None`` when it has no windows)."""

    date: str = Field(..., description="夜次日期 YYYY-MM-DD")
    timeBase: StructureTimeBase
    summary: StructureSummary
    curve: list[StructureCurvePoint] = Field(
        default_factory=list,
        description="逐窗曲线点（含 invalid 窗，供斜纹/空态渲染），按时间升序",
    )
    segments: list[StructureSegment] = Field(
        default_factory=list, description="合并后的色带片段，按时间升序"
    )


def load_night_structure(
    session: Session, device_id: int, rec: Sleep, night: date, tz: str | None = None
) -> NightStructure | None:
    """Build one night's chart payload over its sleep interval ``[bed, wake]``.

    *rec* is the night's main settled ``Sleep`` record (see
    :mod:`newboom.boom.nights`); windows are selected by overlap with the
    interval — the same rule the scoring side uses — and ``None`` is returned
    when the record is degenerate or the night has no windows.

    States are re-derived from the raw ``lf_hf`` series with the shared kernel
    (same maths that produced the persisted ``WindowMetric.state``), so the
    curve, the segments and the summary are always mutually consistent — even
    for nights still accumulating windows.
    """
    bounds = record_bounds(rec)
    if bounds is None:
        return None
    bed, wake = bounds
    windows = session.exec(
        select(WindowMetric)
        .where(WindowMetric.device_id == device_id)
        .where(col(WindowMetric.window_start) < wake)
        .where(col(WindowMetric.window_end) > bed)
        .order_by(col(WindowMetric.window_start).asc())
    ).all()
    if not windows:
        return None

    smooth = smooth_lf_hf_median([w.lf_hf for w in windows])
    states = [WindowState.from_float(v) for v in smooth]

    record_start = windows[0].window_start
    last_end = max(w.window_end for w in windows)
    centres_min = [
        (
            w.window_start + (w.window_end - w.window_start) / 2 - record_start
        ).total_seconds()
        / 60.0
        for w in windows
    ]
    segments, step = merge_state_segments(centres_min, states, smooth)

    valid_count = sum(1 for s in states if s != WindowState.INVALID)
    counts = {st: sum(1 for s in states if s == st) for st in _STATE_ORDER}
    para_segments = [sg for sg in segments if sg.state == WindowState.PARASYMPATHETIC]

    if valid_count > 0 and step is not None:
        state_minutes = {st.value: counts[st] * step for st in _STATE_ORDER}
        state_pct = {
            st.value: round(counts[st] / valid_count * 100.0, 2) for st in _STATE_ORDER
        }
        para_min = state_minutes[WindowState.PARASYMPATHETIC.value]
        restorative: float | None = para_min  # 有有效分类即有值（可为 0）
        para_h: float | None = para_min / 60.0
    else:
        state_minutes, state_pct = {}, {}
        restorative = para_h = None

    curve = [
        StructureCurvePoint(
            tMin=c,
            lfHf=(float(r) if r is not None and np.isfinite(r) else None),
            lfHfSmooth=(float(v) if v is not None and np.isfinite(v) else None),
            state=s.value,
        )
        for c, r, v, s in zip(centres_min, (w.lf_hf for w in windows), smooth, states)
    ]

    return NightStructure(
        date=night.isoformat(),
        timeBase=StructureTimeBase(
            recordStart=record_start.strftime("%Y-%m-%d %H:%M:%S"),
            timezone=tz,
            durationMin=(last_end - record_start).total_seconds() / 60.0,
        ),
        summary=StructureSummary(
            restorativeSleepMin=restorative,
            parasympatheticH=para_h,
            stepMin=step,
            validWindowCount=valid_count,
            invalidWindowCount=len(states) - valid_count,
            stateMinutes=state_minutes,
            statePct=state_pct,
            parasympatheticEpisodeCount=len(para_segments),
            parasympatheticMaxMin=max(
                (sg.duration_min for sg in para_segments), default=None
            ),
        ),
        curve=curve,
        segments=[
            StructureSegment(
                id=i,
                state=sg.state.value,
                startMin=sg.start_min,
                endMin=sg.end_min,
                durationMin=sg.duration_min,
                windowCount=sg.window_count,
                lfHfMedian=sg.lf_hf_median,
            )
            for i, sg in enumerate(segments, 1)
        ],
    )
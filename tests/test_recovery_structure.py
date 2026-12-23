"""Recovery-structure API — the 夜间自主状态 chart of docs/recovery_status_ui.pdf.

Golden behaviour comes from the PDF itself:
* §02 平滑: 9-point centred median, ≥3 finite neighbours, ±inf = missing.
* §03 合并与定位: Δ = median gap of valid centres (fallback 1 min), break on
  state change or gap > 1.8×Δ, edges = centre ± Δ/2, half-open [start, end).
* §04 新增字段: restorative_sleep_min tri-state (null = 暂无有效数据, 0 = no
  blue), invariant 60 × parasympathetic_h == Σ parasympathetic duration_min on
  unrounded values, percentages exclude invalid from the denominator.

Covers both surfaces: the standalone ``/recovery_structure`` endpoint and the
nested ``structure`` field of ``/recovery_status`` — same payload, same maths.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from newboom.api import app
from newboom.database import engine
from newboom.model import DailySummary, Device, Sleep, WindowMetric, WindowState
from newboom.night_structure import merge_state_segments, smooth_lf_hf_median

client = TestClient(app)  # bare client: no lifespan, so the worker loop never starts

NIGHT = date(2026, 12, 20)
T0 = datetime(2026, 12, 20, 22, 0)  # recording start = first window start

# Three constant runs (10 windows each): LF/HF 1.0 / 2.0 / 3.0 classify as
# parasympathetic / transition / sympathetic; with ≥9-window runs the 9-point
# median flips exactly at the run boundaries.
THREE_RUNS = [1.0] * 10 + [2.0] * 10 + [3.0] * 10


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _seed_device(mac: str, **kw) -> int:
    with Session(engine) as s:
        d = Device(name="structure", mac=mac, age=30, **kw)
        s.add(d)
        s.commit()
        s.refresh(d)
        return int(d.id)


def _seed_windows(
    session: Session,
    device_id: int,
    night: date,
    lf_hf: list[float | None],
    *,
    start: datetime | None = None,
    step_min: float = 1.0,
    gap_after: int | None = None,
    gap_min: float = 0.0,
) -> None:
    """1-min-step, 5-min-span windows (the PDF geometry); window i's centre is
    ``start + i·step (+ gap) + 2.5 min``. Defaults to 22:00 on the night's date
    (= ``T0`` for ``NIGHT``). ``state`` is left None on purpose — the read path
    re-derives labels from ``lf_hf`` with the shared kernel."""
    t = start or datetime(night.year, night.month, night.day, 22, 0)
    for i, v in enumerate(lf_hf):
        ws = t
        session.add(
            WindowMetric(
                device_id=device_id,
                night_date=night,
                window_start=ws,
                window_end=ws + timedelta(minutes=5),
                window_mid_h=(ws - t).total_seconds() / 3600.0 + 2.5 / 60.0,
                valid_ratio=1.0,
                lf=1.0 if v is not None else None,
                hf=1.0 if v is not None else None,
                lf_hf=v,
                hf_nu=0.4 if v is not None else None,
                state=None,
                is_sleep=True,
                fresh=False,
            )
        )
        t = ws + timedelta(minutes=step_min)
        if gap_after is not None and i == gap_after:
            t += timedelta(minutes=gap_min)


def _seed_sleep_covering(
    session: Session,
    device_id: int,
    night: date,
    *,
    bed_hhmm: tuple[int, int] = (22, 0),
    span_min: int = 35,
) -> None:
    """A settled ``Sleep`` record covering the seeded windows: bed at
    ``bed_hhmm`` on *night*, wake = settle = bed + ``span_min`` (``awake_time=0``).
    The chart is anchored to this record's ``[bed, wake]`` interval, so the
    seeded windows (22:00 + 1-min steps, 5-min span) all overlap it.
    """
    bed = datetime(night.year, night.month, night.day, *bed_hhmm)
    settle = bed + timedelta(minutes=span_min)
    session.add(
        Sleep(
            device_id=device_id,
            timezone="08:00",
            time=settle,
            sleep_onset_time=span_min * 60,
            awake_time=0,
            light_sleep_period=span_min * 30,
            deep_sleep_period=span_min * 30,
            other_sleep_period=0,
            heart_rate_rest=55,
        )
    )


def _seed_night(
    mac: str, lf_hf: list[float | None], *, night: date = NIGHT, tz: str = "08:00", **win_kw
) -> int:
    did = _seed_device(mac, tz=tz)
    with Session(engine) as s:
        _seed_windows(s, did, night, lf_hf, **win_kw)
        _seed_sleep_covering(s, did, night)
        s.commit()
    return did


def _get_structure(mac: str, **params) -> dict:
    r = client.get(f"/devices/{mac}/recovery_structure", params=params)
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    return body["data"]


# ---------------------------------------------------------------------------
# §02 smoothing kernel
# ---------------------------------------------------------------------------


def test_smooth_kernel_centred_median():
    a = smooth_lf_hf_median([1.0, 2.0, None, 4.0, 3.0, 9.0, 8.0, 7.0, 6.0])
    assert a[0] == 2.5  # window [0..4]: {1,2,4,3} → median 2.5
    assert a[2] == 3.5  # window [0..6]: {1,2,3,4,8,9} → (3+4)/2
    assert a[4] == 5.0  # window [0..8]: {1,2,3,4,6,7,8,9} → (4+6)/2
    assert a[8] == 7.0  # window [4..8]: {3,6,7,8,9} → 7


def test_smooth_kernel_min_valid_and_inf():
    # Fewer than 3 finite neighbours → no smoothed value, positions preserved.
    b = smooth_lf_hf_median([None, None, 1.0, 2.0])
    assert all(np.isnan(x) for x in b)
    # §02: 无穷值视作缺失 — inf neither contributes nor blocks smoothing.
    c = smooth_lf_hf_median(
        [float("inf"), 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
    )
    assert c[0] == 2.5  # window [0..4]: finite {1,2,3,4} → median 2.5


# ---------------------------------------------------------------------------
# §03 segment merging
# ---------------------------------------------------------------------------


def test_merge_segments_edges_tile_the_axis():
    segs, step = merge_state_segments(
        [0.0, 1.0, 2.0, 3.0, 4.0],
        [
            WindowState.PARASYMPATHETIC,
            WindowState.PARASYMPATHETIC,
            WindowState.TRANSITION,
            WindowState.TRANSITION,
            WindowState.PARASYMPATHETIC,
        ],
        [1.0, 1.1, 2.0, 2.1, 1.2],
    )
    assert step == 1.0
    assert [
        (s.state, s.start_min, s.end_min, s.duration_min, s.window_count)
        for s in segs
    ] == [
        (WindowState.PARASYMPATHETIC, -0.5, 1.5, 2.0, 2),
        (WindowState.TRANSITION, 1.5, 3.5, 2.0, 2),
        (WindowState.PARASYMPATHETIC, 3.5, 4.5, 1.0, 1),
    ]
    # Half-open [start, end) segments tile without gaps or overlaps: a click
    # exactly on a boundary belongs to the next segment.
    assert segs[0].end_min == segs[1].start_min
    assert segs[1].end_min == segs[2].start_min
    assert segs[0].lf_hf_median == pytest.approx(1.05)


def test_merge_segments_gap_break_and_single_window():
    segs, step = merge_state_segments(
        [0.0, 1.0, 12.0, 13.0],
        [WindowState.PARASYMPATHETIC] * 4,
        [1.0] * 4,
    )
    assert step == 1.0  # the median gap stays 1 despite the outlier
    assert len(segs) == 2  # 11-min gap > 1.8 × Δ splits the run
    assert sum(s.duration_min for s in segs) == 4.0

    one, step_one = merge_state_segments([3.0], [WindowState.TRANSITION], [2.0])
    assert step_one == 1.0  # no usable gap → fallback step
    assert (one[0].start_min, one[0].end_min) == (2.5, 3.5)


def test_merge_segments_drops_invalid_and_widens_step():
    # The invalid row is removed first; Δ is the median gap between the
    # *remaining valid* centres (2 min here), and 2 ≤ 1.8×2 does not break.
    segs, step = merge_state_segments(
        [0.0, 1.0, 2.0],
        [
            WindowState.PARASYMPATHETIC,
            WindowState.INVALID,
            WindowState.PARASYMPATHETIC,
        ],
        [1.0, np.nan, 1.0],
    )
    assert step == 2.0
    assert len(segs) == 1
    assert (segs[0].start_min, segs[0].end_min, segs[0].duration_min) == (
        -1.0,
        3.0,
        4.0,
    )


def test_merge_segments_no_valid_rows():
    segs, step = merge_state_segments(
        [0.0, 1.0], [WindowState.INVALID] * 2, [np.nan, np.nan]
    )
    assert segs == []
    assert step is None


# ---------------------------------------------------------------------------
# endpoint — whole night, golden geometry
# ---------------------------------------------------------------------------


def test_structure_endpoint_full_night():
    _seed_night("RS:00:00:00:00:01", THREE_RUNS)
    data = _get_structure("RS:00:00:00:00:01", date=NIGHT.isoformat())
    assert data is not None

    assert data["date"] == NIGHT.isoformat()
    tb = data["timeBase"]
    assert tb["recordStart"] == T0.strftime("%Y-%m-%d %H:%M:%S")
    assert tb["timezone"] == "08:00"
    assert tb["durationMin"] == 34.0  # 30 windows × 1-min step, 5-min span

    s = data["summary"]
    assert s["stepMin"] == 1.0
    assert s["validWindowCount"] == 30
    assert s["invalidWindowCount"] == 0
    assert s["stateMinutes"] == {
        "parasympathetic": 10.0,
        "transition": 10.0,
        "sympathetic": 10.0,
    }
    # 占比分母只含有效时间（invalid 剔除）
    assert s["statePct"] == {
        "parasympathetic": 33.33,
        "transition": 33.33,
        "sympathetic": 33.33,
    }
    assert s["restorativeSleepMin"] == 10.0
    assert s["parasympatheticH"] == pytest.approx(10.0 / 60.0)
    assert s["parasympatheticEpisodeCount"] == 1
    assert s["parasympatheticMaxMin"] == 10.0

    # §04 invariant: 60 × parasympathetic_h == Σ parasympathetic duration_min,
    # both on unrounded values.
    para = [g for g in data["segments"] if g["state"] == "parasympathetic"]
    assert 60.0 * s["parasympatheticH"] == pytest.approx(s["restorativeSleepMin"])
    assert sum(g["durationMin"] for g in para) == pytest.approx(
        s["restorativeSleepMin"]
    )

    # Constant runs classify exactly at the run boundaries.
    assert [
        (g["id"], g["state"], g["startMin"], g["endMin"], g["durationMin"])
        for g in data["segments"]
    ] == [
        (1, "parasympathetic", 2.0, 12.0, 10.0),
        (2, "transition", 12.0, 22.0, 10.0),
        (3, "sympathetic", 22.0, 32.0, 10.0),
    ]

    curve = data["curve"]
    assert len(curve) == 30
    assert curve[0]["tMin"] == 2.5  # first window centre, min from record start
    assert curve[0]["lfHf"] == 1.0
    assert curve[0]["lfHfSmooth"] == 1.0
    assert curve[0]["state"] == "parasympathetic"
    assert curve[9]["state"] == "parasympathetic"  # last window of run 1
    assert curve[10]["state"] == "transition"  # the flip lands on the boundary
    assert curve[29]["state"] == "sympathetic"


# ---------------------------------------------------------------------------
# §04 display rules — null vs 0, gaps, smoothing-generated labels
# ---------------------------------------------------------------------------


def test_restorative_null_when_no_valid_classification():
    _seed_night("RS:00:00:00:00:02", [None] * 12)
    data = _get_structure("RS:00:00:00:00:02", date=NIGHT.isoformat())
    s = data["summary"]
    assert s["restorativeSleepMin"] is None  # 暂无有效数据 — never 0
    assert s["parasympatheticH"] is None
    assert s["stepMin"] is None
    assert s["validWindowCount"] == 0
    assert s["invalidWindowCount"] == 12
    assert s["stateMinutes"] == {}
    assert s["statePct"] == {}
    assert data["segments"] == []
    # Windows still chart (hatched): curve rows exist, all invalid.
    assert len(data["curve"]) == 12
    assert all(
        p["state"] == "invalid" and p["lfHf"] is None and p["lfHfSmooth"] is None
        for p in data["curve"]
    )


def test_restorative_zero_when_valid_but_no_blue():
    _seed_night("RS:00:00:00:00:03", [2.0] * 10)
    data = _get_structure("RS:00:00:00:00:03", date=NIGHT.isoformat())
    s = data["summary"]
    assert s["restorativeSleepMin"] == 0.0  # valid night, no parasympathetic → 0
    assert s["parasympatheticH"] == 0.0
    assert s["statePct"]["parasympathetic"] == 0.0
    assert s["statePct"]["transition"] == 100.0
    assert len(data["segments"]) == 1
    assert data["segments"][0]["state"] == "transition"


def test_gap_splits_segments():
    _seed_night("RS:00:00:00:00:04", [1.0] * 8, gap_after=3, gap_min=10)
    data = _get_structure("RS:00:00:00:00:04", date=NIGHT.isoformat())
    s = data["summary"]
    assert s["stepMin"] == 1.0  # median gap is robust to the outlier
    assert [g["durationMin"] for g in data["segments"]] == [4.0, 4.0]
    assert s["restorativeSleepMin"] == 8.0
    assert s["parasympatheticEpisodeCount"] == 2
    # 缺口不填补缺失：两段之间没有第三段，总时长也不把缺口计作状态。
    assert data["segments"][0]["endMin"] < data["segments"][1]["startMin"]


def test_smoothing_labels_windows_with_missing_raw():
    # §04 解释限制: centred smoothing can label windows whose raw LF/HF is
    # missing (the reference batch shipped 24 such windows); they stay in the
    # curve and the segments.
    _seed_night("RS:00:00:00:00:05", [1.0] * 6 + [None] + [1.0] * 6)
    data = _get_structure("RS:00:00:00:00:05", date=NIGHT.isoformat())
    s = data["summary"]
    assert s["validWindowCount"] == 13
    assert s["restorativeSleepMin"] == 13.0
    assert len(data["segments"]) == 1
    mid = data["curve"][6]
    assert mid["lfHf"] is None
    assert mid["lfHfSmooth"] == 1.0
    assert mid["state"] == "parasympathetic"


# ---------------------------------------------------------------------------
# API surfaces — standalone endpoint, nested field, defaults, missing data
# ---------------------------------------------------------------------------


def test_nested_structure_matches_standalone_endpoint():
    did = _seed_night("RS:00:00:00:00:06", THREE_RUNS)
    with Session(engine) as s:
        s.add(DailySummary(device_id=did, summary_date=NIGHT, recovery_score=80))
        s.commit()

    card = client.get("/devices/RS:00:00:00:00:06/recovery_status").json()["data"]
    standalone = _get_structure("RS:00:00:00:00:06", date=NIGHT.isoformat())
    assert card["score"] == 80
    assert card["structure"] == standalone  # one payload, two surfaces


def test_chart_without_score_when_summary_row_missing():
    # Record settled but no DailySummary row yet → chart renders, score stays
    # null (暂不评分): 图表可用性 ≠ 评分可用性.
    _seed_night("RS:00:00:00:00:07", THREE_RUNS)
    card = client.get("/devices/RS:00:00:00:00:07/recovery_status").json()["data"]
    assert card["score"] is None
    assert card["structure"]["summary"]["restorativeSleepMin"] == 10.0


def test_no_chart_without_settled_record():
    # Windows exist but no Sleep record → nothing anchors the night → no chart
    # and no score (the night is unsettled; there is no [bed, wake] to chart).
    did = _seed_device("RS:00:00:00:00:11", tz="08:00")
    with Session(engine) as s:
        _seed_windows(s, did, NIGHT, THREE_RUNS)
        s.commit()
    assert _get_structure("RS:00:00:00:00:11", date=NIGHT.isoformat()) is None
    card = client.get("/devices/RS:00:00:00:00:11/recovery_status").json()["data"]
    assert card["structure"] is None
    assert card["score"] is None


def test_default_date_is_latest_settled_night():
    did = _seed_device("RS:00:00:00:00:08", tz="08:00")
    with Session(engine) as s:
        _seed_windows(s, did, NIGHT - timedelta(days=1), [2.0] * 6)
        _seed_sleep_covering(s, did, NIGHT - timedelta(days=1))
        _seed_windows(s, did, NIGHT, [1.0] * 6)
        _seed_sleep_covering(s, did, NIGHT)
        s.commit()
    data = _get_structure("RS:00:00:00:00:08")
    assert data["date"] == NIGHT.isoformat()


def test_missing_device_and_empty_night():
    r = client.get(
        "/devices/RS:NoSuch/recovery_structure", params={"date": NIGHT.isoformat()}
    )
    assert r.status_code == 200
    assert r.json() == {"code": 0, "data": None}

    card = client.get("/devices/RS:NoSuch/recovery_status").json()["data"]
    assert card["structure"] is None
    assert card["stale"] is True

    # Device exists but the night has no windows → no chart, no crash.
    _seed_device("RS:00:00:00:00:09")
    assert _get_structure("RS:00:00:00:00:09", date=NIGHT.isoformat()) is None
    card2 = client.get("/devices/RS:00:00:00:00:09/recovery_status").json()["data"]
    assert card2["structure"] is None
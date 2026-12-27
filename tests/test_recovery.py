"""Recovery score (docs/BOOM_恢复分数计算说明_完整版.docx).

Golden values come from the doc itself:
* §6.2 sleep-coefficient table (4h→0.574 … 8h→1.000, 90×K → 52…90)
* §8 worked example (Sphys 87.5 / Sprocess 94 / +3 trend / 7h sleep / 1h debt → 81)
* §9 scenario table (98 / 75 / 63 / 64 / 54 / 37 / 14)
* §5.2 / table 8 continuity (6×30min → C=30 vs 30×6min → C=6)

Integration tests drive :func:`process_recovery_scores` over seeded nights and
assert the stored ``DailySummary`` fields.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

approx = pytest.approx

from newboom.api import app
from newboom.boom_recovery import (
    assemble_score,
    compute_recovery,
    continuity_score,
    k_debt,
    k_sleep,
    mad_baseline,
    process_recovery_scores,
    round_half_up,
    sleep_debt_update,
    subscore,
    weighted_mix,
    z_score,
)
from newboom.config import night_key
from newboom.database import engine
from newboom.model import (
    PPI,
    ActivityState,
    DailySummary,
    Device,
    Sleep,
    WindowMetric,
    WindowState,
)

client = TestClient(app)  # bare client: no lifespan, so the worker loop never starts

LN45 = math.log(45.0)


# ---------------------------------------------------------------------------
# Pure math — §3 baseline, §4/§5 mapping, §6 corrections, §7 trend, §8 assembly
# ---------------------------------------------------------------------------


def test_round_half_up_matches_doc():
    # §8: 四舍五入 (Python's banker's round would give 36; the doc's scenario
    # table needs 36.5 → 37 and 53.5 → 54).
    assert round_half_up(36.5) == 37
    assert round_half_up(53.5) == 54
    assert round_half_up(80.63) == 81
    assert round_half_up(63.0) == 63


def test_mad_baseline():
    # §3.1: μ = median, MAD = median(|X − μ|), σ = 1.4826 × MAD.
    mu, sigma = mad_baseline([1.0, 2.0, 3.0, 4.0, 5.0])
    assert mu == 3.0
    assert abs(sigma - 1.4826) < 1e-9  # MAD of [2,1,0,1,2] = 1
    assert mad_baseline([]) is None


def test_z_score_floors_at_sigma_min():
    # §3.1: σ = 0 (history too concentrated) must fall back to σmin, not explode.
    assert z_score(41.0, 40.0, 0.0, 1.0) == 1.0
    assert z_score(41.0, 40.0, 2.0, 1.0) == 0.5  # σ > σmin wins


def test_subscore_mapping():
    # §4/§5: clip(75 ± 25 Z, 0, 100); table 7 anchors (0→75, ±1→50/100).
    assert subscore(0.0) == 75.0
    assert subscore(1.0) == 100.0
    assert subscore(-1.0) == 50.0
    assert subscore(0.5) == 87.5  # table 7: +0.5σ → 87.5
    assert subscore(3.0) == 100.0  # clipped
    # higher-is-worse direction (sleep HR / high LF-HF burden)
    assert subscore(1.0, higher_is_better=False) == 50.0
    assert subscore(-1.0, higher_is_better=False) == 100.0


def test_k_sleep_table_section_6_2():
    # §6.2 table (Tneed = 8h): coefficient and the 90-point score column.
    expected = {
        4.0: (0.574, 52),
        5.0: (0.687, 62),
        6.0: (0.794, 71),
        7.0: (0.899, 81),
        7.5: (0.950, 85),
        8.0: (1.000, 90),
        9.0: (1.000, 90),
        10.0: (1.000, 90),
    }
    for hours, (coef, score) in expected.items():
        k = k_sleep(hours, 8.0)
        assert abs(k - coef) < 5e-4, f"Ksleep({hours}h) = {k}"
        assert round_half_up(90.0 * k) == score


def test_k_sleep_full_target_never_exceeds_one():
    assert k_sleep(12.0, 8.0) == 1.0


def test_sleep_debt_recursion_section_6_3():
    # D_t = max(0, 0.70 × D_{t-1} + Tneed − Tsleep); oversleep pays it down.
    d1 = sleep_debt_update(0.0, 8.0, 4.0)  # 4h night from zero debt
    assert abs(d1 - 4.0) < 1e-9
    d2 = sleep_debt_update(d1, 8.0, 8.0)  # full night: decay only
    assert abs(d2 - 2.8) < 1e-9
    d3 = sleep_debt_update(d2, 8.0, 10.0)  # oversleep: 0.7×2.8 − 2 < 0 → 0
    assert d3 == 0.0


def test_k_debt_uses_previous_debt_with_floor():
    # §6.3: Kdebt = max(0.85, exp(−0.03 × D_{t-1}))
    assert k_debt(0.0) == 1.0
    assert abs(k_debt(4.0) - math.exp(-0.12)) < 1e-9  # ≈ 0.8869
    assert k_debt(100.0) == 0.85  # floored


def test_continuity_section_5_2():
    # Table 8: equal totals (180 min) but one long-block night vs many short
    # fragments — C = Σd²/Σd is the duration-weighted mean segment length.
    a = continuity_score([30 * 60] * 6)  # 6 × 30 min
    b = continuity_score([6 * 60] * 30)  # 30 × 6 min
    assert a == 30.0
    assert b == 6.0
    # Unequal segments: [50,50,40,20,10,10] min → Σd²/Σd = 7200/180 = 40.
    mixed = continuity_score([d * 60 for d in (50, 50, 40, 20, 10, 10)])
    assert mixed == 40.0
    assert continuity_score([]) is None


def test_weighted_mix_renormalises():
    assert weighted_mix([(0.55, 100.0), (0.45, 50.0)]) == 77.5  # §4.3 example
    # One component missing → the other carries full weight.
    assert weighted_mix([(0.55, 80.0), (0.45, None)]) == 80.0
    assert weighted_mix([(0.55, None), (0.45, None)]) is None


def test_assemble_score_section_9_scenarios():
    # §9 scenario table: (phys, process, sleep_h, trend) → score. Kdebt = 1.
    scenarios = [
        ((95.0, 95.0, 8.5, 3.0), 98),   # 充分恢复
        ((75.0, 75.0, 8.0, 0.0), 75),   # 正常状态
        ((75.0, 35.0, 8.0, 0.0), 63),   # HRV 正常，频域结构较差
        ((95.0, 90.0, 5.0, 0.0), 64),   # 生理优秀，睡眠不足
        ((55.0, 60.0, 9.0, -3.0), 54),  # 大强度训练后
        ((50.0, 45.0, 8.0, -12.0), 37),  # 连续多日疲劳
        ((30.0, 25.0, 5.0, -8.0), 14),  # 生理恶化且睡眠不足
    ]
    for (phys, proc, sleep_h, trend), expected in scenarios:
        got = assemble_score(phys, proc, trend, k_sleep(sleep_h, 8.0), 1.0)
        assert got == expected, f"scenario phys={phys} proc={proc}: got {got}"


def test_assemble_score_worked_example_section_8():
    # §8 worked example: Sphys 87.5, Sprocess 94 → Sbase 89.45; trend +3;
    # 7h sleep vs 8h target; previous debt 1h → ≈80.63 → 81.
    s_base = 0.70 * 87.5 + 0.30 * 94.0
    assert abs(s_base - 89.45) < 1e-9
    final = (89.45 + 3.0) * k_sleep(7.0, 8.0) * k_debt(1.0)
    assert abs(final - 80.63) < 0.01
    got = assemble_score(87.5, 94.0, 3.0, k_sleep(7.0, 8.0), k_debt(1.0))
    assert got == 81


def test_assemble_score_freq_missing_uses_phys_only():
    # §8: 频域不可用时，基础分直接取生理恢复水平.
    got = assemble_score(80.0, None, 0.0, 1.0, 1.0)
    assert got == 80
    # (had the missing module counted as 0, this would be 56.)


def test_assemble_score_none_when_no_physiology():
    assert assemble_score(None, 90.0, 0.0, 1.0, 1.0) is None


def test_trend_delta_doc_example_and_clips():
    # §7: Δtrend = clip[5 × (ZV,7 − ZR,7), −15, +5]. Doc example: ZV=0.4,
    # ZR=−0.2 → +3. With constant long windows the σ floors (0.05 ln / 2 bpm)
    # set the scale, so short-window offsets of 0.02 ln / −0.4 bpm give exactly
    # ZV=0.4 / ZR=−0.2.
    from newboom.boom_recovery import _trend_delta

    target = date(2026, 6, 15)

    def _hist(age: int, lnrssd: float, rhr: float) -> DailySummary:
        return DailySummary(
            device_id=1,
            summary_date=target - timedelta(days=age),
            recovery_lnrssd_val=lnrssd,
            rest_heart_rate_val=rhr,
        )

    # Long window (age 8..35) constant → Z=0 baseline; short window (1..7)
    # offset to produce ZV=+0.4 (ln +0.02) and ZR=−0.2 (RHR −0.4).
    history = [_hist(a, LN45, 58.0) for a in range(8, 36)]
    history += [_hist(a, LN45 + 0.02, 57.6) for a in range(1, 8)]
    assert abs(_trend_delta(history, target) - 3.0) < 1e-9

    # Clip high: a huge lnRMSSD jump saturates at +5.
    history_hi = [_hist(a, LN45, 58.0) for a in range(8, 36)]
    history_hi += [_hist(a, LN45 + 5.0, 58.0) for a in range(1, 8)]
    assert _trend_delta(history_hi, target) == 5.0
    # Clip low: a collapse saturates at −15.
    history_lo = [_hist(a, LN45, 58.0) for a in range(8, 36)]
    history_lo += [_hist(a, LN45 - 5.0, 58.0) for a in range(1, 8)]
    assert _trend_delta(history_lo, target) == -15.0
    # Missing either window → no correction.
    assert _trend_delta([_hist(a, LN45, 58.0) for a in range(1, 8)], target) == 0.0
    assert _trend_delta([_hist(a, LN45, 58.0) for a in range(8, 36)], target) == 0.0


# ---------------------------------------------------------------------------
# Integration — seeded nights through process_recovery_scores
# ---------------------------------------------------------------------------


def _seed_device(mac: str, **kw) -> int:
    with Session(engine) as s:
        d = Device(name="recovery", mac=mac, age=30, **kw)
        s.add(d)
        s.commit()
        s.refresh(d)
        return int(d.id)


def _seed_sleep(session: Session, device_id: int, night: date, sleep_h: float) -> None:
    """One Sleep record settling at 07:00 **on** ``night`` (the wake date):
    bedtime = 07:00 − sleep_h the previous evening, total sleep = sleep_h.

    Night attribution is the **final wake-up date** (cross-day doc §5): the
    record wakes at ``night`` 07:00, so ``Sleep.night_date == night`` — the
    night keyed to *night* is the sleep that waked on *night* (bed the evening
    before), which is also the night whose wake opens load day *night* (§2)."""
    settle = datetime(night.year, night.month, night.day, 7, 0)
    total = int(sleep_h * 3600)
    session.add(
        Sleep(
            device_id=device_id,
            timezone="08:00",
            time=settle,
            sleep_onset_time=total,  # bed = settle − onset = night's 23:00 for 8h
            awake_time=0,  # wake = settle = 07:00
            light_sleep_period=total // 2,
            deep_sleep_period=total - total // 2,
            other_sleep_period=0,
            heart_rate_rest=55,
        )
    )


def _seed_windows(
    session: Session,
    device_id: int,
    night: date,
    states: list[WindowState | None],
    ln_rmssd: float = LN45,
) -> None:
    """1-min-step windows whose central minutes tile [bedtime, waketime):
    window i starts 2 min before bed + i minutes, so its central minute is
    [bed + i min, bed + i + 1 min). Bed is 23:00 the evening *before* ``night``
    (the night keyed to ``night`` wakes on ``night``, cross-day doc §5)."""
    bed = datetime(night.year, night.month, night.day, 23, 0) - timedelta(days=1)
    for i, st in enumerate(states):
        ws = bed - timedelta(minutes=2) + timedelta(minutes=i)
        we = ws + timedelta(minutes=5)
        has_freq = st is not None
        session.add(
            WindowMetric(
                device_id=device_id,
                night_date=night,
                window_start=ws,
                window_end=we,
                window_mid_h=(i - 2) / 60.0,
                valid_ratio=1.0,
                rmssd_ms=45.0 if ln_rmssd else None,
                ln_rmssd=ln_rmssd,
                lf=1.0 if has_freq else None,
                hf=1.0 if has_freq else None,
                lf_hf=1.2 if has_freq else None,
                hf_nu=0.45 if has_freq else None,
                state=st,
                is_sleep=True,
                fresh=False,
            )
        )


def _seed_ppi(session: Session, device_id: int, night: date, hr: int = 55) -> None:
    """Sleep-activity PPI spread over the night → mean sleep HR = hr."""
    bed = datetime(night.year, night.month, night.day, 23, 0) - timedelta(days=1)
    for k in range(60):
        session.add(
            PPI(
                device_id=device_id,
                time=bed + timedelta(seconds=480 * k),
                hr=hr,
                spo2=950,
                ppi=1000,
                activity=ActivityState.LIGHT_SLEEP,
            )
        )


def _seed_summary_row(session: Session, device_id: int, night: date) -> None:
    """The bare DailySummary row the daily pipeline owns for a night; the
    recovery stage only *updates* existing rows (it never creates them)."""
    session.add(DailySummary(device_id=device_id, summary_date=night))


def _seed_history(
    session: Session,
    device_id: int,
    night: date,
    n: int,
    ratio: float = 0.5,
    cont: float = 120.0,
    high: float = 0.25,
) -> None:
    """Bare DailySummary rows for the n nights before ``night``, values
    centred so every Z of the target night is 0 (score 75 by construction):
    lnRMSSD ln(45), sleep HR 55, RHR 58, and the process metrics alternating
    around the given centre."""
    for k in range(1, n + 1):
        flip = k % 2 == 0
        session.add(
            DailySummary(
                device_id=device_id,
                summary_date=night - timedelta(days=k),
                recovery_lnrssd_val=LN45,
                recovery_sleep_hr_val=55.0,
                recovery_rest_ratio_val=ratio + (0.1 if flip else -0.1),
                recovery_continuity_val=cont + (30.0 if flip else -30.0),
                recovery_high_ratio_val=high + (0.05 if flip else -0.05),
                rest_heart_rate_val=58.0,
                recovery_tsleep_h=8.0,
            )
        )


# A full 8h night: 240 min restorative in two 120-min blocks, 120 min
# transition, 120 min sympathetic → ratio 0.5, high 0.25, C = (120²+120²)/240 = 120.
_FULL_STATES = (
    [WindowState.PARASYMPATHETIC] * 120
    + [WindowState.TRANSITION] * 120
    + [WindowState.PARASYMPATHETIC] * 120
    + [WindowState.SYMPATHETIC] * 120
)


def test_full_scoring_night_end_to_end():
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:01")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        _seed_windows(s, did, night, _FULL_STATES)
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    assert process_recovery_scores(did) == 1

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ is not None
        # Everything centred on baseline → every sub-score 75 → score 75
        # (§9 "正常状态" scenario end to end). Sub-scores carry float noise
        # from the overlap-weighted mean, hence approx.
        assert summ.recovery_score == 75
        assert summ.recovery_phys_score == approx(75.0)
        assert summ.recovery_process_score == approx(75.0)
        assert summ.recovery_base_score == approx(75.0)
        assert summ.recovery_trend_delta == approx(0.0)
        assert summ.recovery_k_sleep == 1.0
        assert summ.recovery_k_debt == 1.0
        assert summ.recovery_confidence == "formal"
        assert summ.recovery_baseline_nights == 14
        # §10 coverages: windows tile the whole 8h sleep interval.
        assert summ.recovery_time_coverage == 1.0
        assert summ.recovery_freq_coverage == 1.0
        # Per-night raw values feed the baselines.
        assert abs(summ.recovery_lnrssd_val - LN45) < 1e-9
        assert summ.recovery_sleep_hr_val == 55.0
        assert abs(summ.recovery_rest_ratio_val - 0.5) < 1e-9
        assert abs(summ.recovery_continuity_val - 120.0) < 1e-9
        assert abs(summ.recovery_high_ratio_val - 0.25) < 1e-9
        # Display fields: real Trestorative values (not the old hard-coded 55).
        assert summ.recovery_sleep_percentage == 50
        assert summ.recovery_sleep_duration_min == 240
        # Debt: full 8h night against an 8h target, from zero → 0.
        assert summ.sleep_debt_h == 0.0
        assert summ.recovery_computed_at is not None


def test_night_settling_after_night_start_boundary_is_scored():
    # Regression (2026-12-18, prod device C7:2C:06:26:6E:79): WindowMetrics key
    # by night (night_key folds the 00:00–07:59 tail back to the previous
    # date), but Sleep keys by its *settle* moment. A night settling at/after
    # NIGHT_START_HOUR (08:00) keys to the wake-day while the bulk of its
    # windows key to the previous night — selecting windows by
    # ``night_date == target_date`` reads the *following* night's windows:
    # coverage collapses to the post-08:00 sliver and every night is rejected
    # as low_time_coverage, so no score is ever produced. Windows must be
    # selected by overlap with the settled sleep interval instead.
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:14")
    settle = datetime(2026, 6, 10, 8, 40)  # ≥ 08:00 → Sleep.night_date = 06-10
    total = int(8.0 * 3600)
    bed = datetime(2026, 6, 10, 0, 30)  # interval 00:30 → 08:30 spans 08:00
    with Session(engine) as s:
        s.add(
            Sleep(
                device_id=did,
                timezone="08:00",
                time=settle,
                sleep_onset_time=total + 600,  # bed = settle − onset = 00:30
                awake_time=600,  # wake = settle − 10 min = 08:30
                light_sleep_period=total // 2,
                deep_sleep_period=total - total // 2,
                other_sleep_period=0,
                heart_rate_rest=55,
            )
        )
        # Key the windows exactly as process_window_metrics does: the pre-08:00
        # part of the sleep keys to 06-09, the post-08:00 part to 06-10.
        for i, st in enumerate(_FULL_STATES):
            ws = bed - timedelta(minutes=2) + timedelta(minutes=i)
            s.add(
                WindowMetric(
                    device_id=did,
                    night_date=night_key(ws),
                    window_start=ws,
                    window_end=ws + timedelta(minutes=5),
                    window_mid_h=(i - 2) / 60.0,
                    valid_ratio=1.0,
                    rmssd_ms=45.0,
                    ln_rmssd=LN45,
                    lf=1.0,
                    hf=1.0,
                    lf_hf=1.2,
                    hf_nu=0.45,
                    state=st,
                    is_sleep=True,
                    fresh=False,
                )
            )
        for k in range(60):
            s.add(
                PPI(
                    device_id=did,
                    time=bed + timedelta(seconds=480 * k),
                    hr=55,
                    spo2=950,
                    ppi=1000,
                    activity=ActivityState.LIGHT_SLEEP,
                )
            )
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    assert process_recovery_scores(did) == 1

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        # Before the fix this was None: only the 08:00–08:30 tail (30 of 480
        # min) overlapped the night-06-10 windows → 6% coverage →
        # low_time_coverage. The overlap-selected windows tile the whole
        # sleep interval → coverage 1.0 and the full 75 scenario score.
        assert summ.recovery_score == 75
        assert summ.recovery_time_coverage == approx(1.0)
        assert summ.recovery_freq_coverage == approx(1.0)
        assert abs(summ.recovery_lnrssd_val - LN45) < 1e-9
        assert summ.recovery_sleep_hr_val == 55.0
        assert summ.recovery_confidence == "formal"


def test_freq_insufficient_falls_back_to_phys():
    # §10: 频域数据不足 → 基础分直接取生理状态分 (no lf_hf anywhere).
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:02")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        _seed_windows(s, did, night, [None] * 480)
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    process_recovery_scores(did)

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ.recovery_freq_coverage == 0.0
        assert summ.recovery_process_score is None
        # Sbase = Sphys = 75 (had the missing module counted as 0 this would
        # be 52.5 → 53).
        assert summ.recovery_phys_score == approx(75.0)
        assert summ.recovery_base_score == approx(75.0)
        assert summ.recovery_score == 75


def test_low_time_coverage_not_scored():
    # §10: 核心生理数据覆盖率 < 70% → 暂不输出正式恢复分数 (never 0).
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:03")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)  # 8h confirmed sleep …
        _seed_windows(s, did, night, _FULL_STATES[:100])  # … but only 100 min valid
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    process_recovery_scores(did)

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ.recovery_score is None
        # 100 min valid of 480 min = 20.8%
        assert abs(summ.recovery_time_coverage - 100 / 480) < 1e-9
        # Raw values are still stored (they feed baselines / diagnostics).
        assert summ.recovery_lnrssd_val is not None


def test_baseline_building_not_scored():
    # §3.3: 1-6 夜积累数据，暂不计算恢复分数 — but raw values + debt still store.
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:04")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 6.0)  # 6h night → debt 2.0
        _seed_windows(s, did, night, _FULL_STATES)
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 6)
        _seed_summary_row(s, did, night)
        s.commit()

    process_recovery_scores(did)

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ.recovery_score is None
        assert summ.recovery_confidence is None
        assert summ.recovery_baseline_nights == 6
        assert summ.recovery_lnrssd_val is not None
        # D = 0.7×0 + 8 − 6 = 2.0 even though the night is not scored.
        assert abs(summ.sleep_debt_h - 2.0) < 1e-9


def test_trial_confidence_at_seven_nights():
    # §3.3: 7-13 夜低置信度试算分数.
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:05")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        _seed_windows(s, did, night, _FULL_STATES)
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 10)
        _seed_summary_row(s, did, night)
        s.commit()

    process_recovery_scores(did)

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ.recovery_confidence == "trial"
        assert summ.recovery_score == 75
        assert summ.recovery_baseline_nights == 10


def test_debt_chain_replays_chronologically():
    # §6.3 across three settled nights: 4h → D=4; 8h → D=2.8; 10h → D=0
    # (oversleep pays the chain down). No windows needed for the chain.
    d0 = date(2026, 6, 1)
    did = _seed_device("RC:00:00:00:00:06")
    nights = [(d0, 4.0), (d0 + timedelta(days=1), 8.0), (d0 + timedelta(days=2), 10.0)]
    with Session(engine) as s:
        for night, hours in nights:
            _seed_sleep(s, did, night, hours)
            s.add(DailySummary(device_id=did, summary_date=night))
        s.commit()

    assert process_recovery_scores(did) == 3

    with Session(engine) as s:
        debts = {
            n: s.exec(
                select(DailySummary).where(DailySummary.summary_date == n)
            ).first().sleep_debt_h
            for n, _ in nights
        }
    assert abs(debts[nights[0][0]] - 4.0) < 1e-9
    assert abs(debts[nights[1][0]] - 2.8) < 1e-9
    assert debts[nights[2][0]] == 0.0


def test_no_sleep_record_not_scored():
    # §10: 记录中断，无法确定睡眠起止 → 不出分 (no Sleep record ⇒ no score).
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:07")
    with Session(engine) as s:
        _seed_windows(s, did, night, _FULL_STATES[:60])
        s.commit()
        res = compute_recovery(s, did, night)
    assert res.score is None
    assert res.reason == "no_sleep_record"
    assert res.tsleep_h is None


def test_no_restorative_episodes_scores_continuity_zero():
    # A night with valid frequency time but no low-LF/HF episodes gets C = 0.0
    # (penalised against the baseline), not a missing component.
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:13")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        # 480 windows, all transition/sympathetic → no restorative episodes.
        _seed_windows(
            s, did, night, [WindowState.TRANSITION] * 240 + [WindowState.SYMPATHETIC] * 240
        )
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    process_recovery_scores(did)

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ.recovery_rest_ratio_val == 0.0
        assert summ.recovery_continuity_val == 0.0
        assert summ.recovery_high_ratio_val == 0.5
        # Scored (baseline present) but the process module is dragged down.
        assert summ.recovery_score is not None
        assert summ.recovery_score < 60


def test_rerun_without_new_data_writes_nothing():
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:08")
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        _seed_windows(s, did, night, _FULL_STATES)
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    assert process_recovery_scores(did) == 1
    assert process_recovery_scores(did) == 0  # idempotent: nothing stale


def test_sleep_target_overrides_default_ksleep_and_debt():
    # §6.1: user-set Tneed replaces the 8h default. An 8h night against a 9h
    # target: Ksleep = (8/9)^0.8 ≈ 0.911 (with the 8h default it would be 1.0)
    # and the night adds 1h of debt.
    night = date(2026, 6, 10)
    did = _seed_device("RC:00:00:00:00:09", sleep_target_hours=9.0)
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        _seed_windows(s, did, night, _FULL_STATES)
        _seed_ppi(s, did, night)
        _seed_history(s, did, night, 14)
        _seed_summary_row(s, did, night)
        s.commit()

    process_recovery_scores(did)

    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary).where(DailySummary.summary_date == night)
        ).first()
        assert summ.recovery_k_sleep == approx((8.0 / 9.0) ** 0.8)
        # (75 + 0) × 0.911 × 1.0 = 68.3 → 68 (default Tneed would give 75).
        assert summ.recovery_score == 68
        assert abs(summ.sleep_debt_h - 1.0) < 1e-9


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


def test_recovery_status_endpoint():
    did = _seed_device("RC:00:00:00:00:10")
    # Recent date: the card is only fresh within STALE_WINDOW_DAYS of today.
    yesterday = datetime.now().date() - timedelta(days=1)
    with Session(engine) as s:
        s.add(
            DailySummary(
                device_id=did,
                summary_date=yesterday,
                recovery_score=82,
                recovery_phys_score=80.0,
                recovery_process_score=85.0,
                recovery_base_score=81.5,
                recovery_trend_delta=1.0,
                recovery_k_sleep=0.95,
                recovery_k_debt=0.97,
                sleep_debt_h=1.0,
                recovery_tsleep_h=7.5,
                recovery_time_coverage=0.95,
                recovery_freq_coverage=0.88,
                recovery_baseline_nights=20,
                recovery_confidence="formal",
            )
        )
        s.commit()

    r = client.get("/devices/RC:00:00:00:00:10/recovery_status")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["score"] == 82
    assert data["band"] == "恢复良好"  # §9: 75-89
    assert data["physScore"] == 80.0
    assert data["processScore"] == 85.0
    assert data["timeCoverage"] == 95.0
    assert data["freqCoverage"] == 88.0
    # §10: freq coverage 0.88 sits in [0.70, 0.90) → reduced-confidence flag.
    assert data["lowCoverage"] is True
    assert data["confidence"] == "formal"
    assert data["sleepTargetH"] == 8.0  # default
    assert data["asOf"] == yesterday.isoformat()
    assert data["stale"] is False


def test_recovery_status_sleep_start():
    """sleepStart = the night's bedtime off its main Sleep record, not the
    recording start (recordStart). _seed_sleep settles at 07:00 **on** D (the
    wake date, cross-day doc §5) with an 8h onset → bedtime D−1 23:00."""
    did = _seed_device("RC:00:00:00:00:15")
    night = datetime.now().date() - timedelta(days=1)
    with Session(engine) as s:
        _seed_sleep(s, did, night, 8.0)
        s.add(DailySummary(device_id=did, summary_date=night, recovery_score=80))
        s.commit()

    r = client.get("/devices/RC:00:00:00:00:15/recovery_status")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["sleepStart"] == f"{(night - timedelta(days=1)).isoformat()} 23:00:00"


def test_recovery_status_sleep_start_null_without_sleep_record():
    """A settled DailySummary but no Sleep record → bedtime undeterminable (§10):
    sleepStart is null, never a guess."""
    did = _seed_device("RC:00:00:00:00:16")
    night = datetime.now().date() - timedelta(days=1)
    with Session(engine) as s:
        s.add(DailySummary(device_id=did, summary_date=night, recovery_score=None))
        s.commit()

    r = client.get("/devices/RC:00:00:00:00:16/recovery_status")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["sleepStart"] is None


def test_recovery_status_band_boundaries():
    did = _seed_device("RC:00:00:00:00:11")
    from newboom.boom.recovery import recovery_band

    assert recovery_band(90) == "恢复非常充分"
    assert recovery_band(89) == "恢复良好"
    assert recovery_band(75) == "恢复良好"
    assert recovery_band(74) == "恢复一般"
    assert recovery_band(60) == "恢复一般"
    assert recovery_band(59) == "恢复不足"
    assert recovery_band(40) == "恢复不足"
    assert recovery_band(39) == "恢复明显受限"
    assert recovery_band(0) == "恢复明显受限"
    assert recovery_band(None) == ""
    del did


def test_recovery_status_missing_device_is_null_not_zero():
    r = client.get("/devices/RC:NoSuchMac/recovery_status")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["score"] is None
    assert data["band"] == ""
    assert data["stale"] is True


def test_sleep_target_post():
    _seed_device("RC:00:00:00:00:12")
    r = client.post(
        "/devices/RC:00:00:00:00:12/sleep_target", json={"hours": 7.5}
    )
    assert r.status_code == 200
    assert r.json()["code"] == 0
    with Session(engine) as s:
        d = s.exec(select(Device).where(Device.mac == "RC:00:00:00:00:12")).first()
        assert d.sleep_target_hours == 7.5

    # The target shows up on the recovery card.
    with Session(engine) as s:
        s.add(
            DailySummary(
                device_id=int(d.id),
                summary_date=date(2026, 6, 10),
                recovery_score=75,
            )
        )
        s.commit()
    r = client.get("/devices/RC:00:00:00:00:12/recovery_status")
    assert r.json()["data"]["sleepTargetH"] == 7.5

    # Unknown device → code 1 (never a FastAPI 422-style envelope).
    r = client.post("/devices/RC:Nope/sleep_target", json={"hours": 8})
    assert r.json()["code"] == 1
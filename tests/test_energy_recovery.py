"""Energy store: continuous trajectory (cross-day doc §4) + legacy E_d helper.

Cross-day doc §4 supersedes spec §8's day-indexed energy: 「储能值…全天连续计算,
不受凌晨0点、早上8点、入睡时间、起床时间的影响，不进行人为清零或重置」. The
per-minute path now keeps ONE pressure trajectory ``P(t) = P·exp(−Δt/τ) +
load_delta`` (τ = ``TAU_BASE``), seeded from the last stored minute — never
rebased at a day boundary. ``F = FIRST_ENERGY − 0.5·T_d·sigmoid(P)``.

The tests below cover: no full-tank spike across midnight (the old E_d rebase
regression, now guarded in the continuous direction), gradual recovery, post-
midnight minutes staying in the same load day (§1), first enablement at E_1,
and the retained legacy :func:`recover_start_energy` helper (§8 F_d-rolling
semantics, used by migration tooling).
"""

import math
from datetime import date, datetime, timedelta

import pytest
from sqlmodel import Session, select

from newboom.boom_compute import process_minute_metric, recover_start_energy
from newboom.config import FIRST_ENERGY, TAU_BASE
from newboom.database import engine
from newboom.model import (
    PPI,
    ActivityState,
    DailySummary,
    Device,
    MinuteMetric,
)


def _make_device(session: Session, mac: str) -> int:
    dev = Device(name="energy", mac=mac, tz="08:00", age=30)
    session.add(dev)
    session.commit()
    session.refresh(dev)
    return int(dev.id)


def _seed_summary(session: Session, device_id: int, d: date, f_d: float | None) -> None:
    session.add(DailySummary(device_id=device_id, summary_date=d, energy_end_f=f_d))
    session.commit()


def _expected_off(f_d: float, tau: float = TAU_BASE) -> float:
    """The single-step recovery E_d = clamp(1 - (1 - F_d) * exp(-1/tau), 0, 1)."""
    return max(0.0, min(1.0, 1.0 - (1.0 - f_d) * math.exp(-1.0 / tau)))


# --- recover_start_energy ---------------------------------------------------


def test_recover_no_valid_f_d_is_first_energy():
    # No summary at all -> first enablement: E_1 = FIRST_ENERGY.
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:01")
        assert recover_start_energy(s, did, date(2026, 11, 14)) == FIRST_ENERGY


def test_recover_single_step_off_last_valid_f_d():
    # One valid F_d within the window recovers one step off it -- NOT a full tank.
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:02")
        _seed_summary(s, did, date(2026, 11, 13), f_d=0.2)
        e = recover_start_energy(s, did, date(2026, 11, 14))
        assert e == pytest.approx(_expected_off(0.2))
        assert e < FIRST_ENERGY  # recovered, not a full tank
        assert 0.5 < e < 0.7


def test_recover_seven_day_gap_is_within_window():
    # Exactly STALE_WINDOW_DAYS back still recovers (gap <= window).
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:03")
        _seed_summary(s, did, date(2026, 11, 6), f_d=0.2)  # 7 days before target
        e = recover_start_energy(s, did, date(2026, 11, 13))
        assert e == pytest.approx(_expected_off(0.2))
        assert e < FIRST_ENERGY


def test_recover_stale_gap_beyond_window_falls_back():
    # Last valid F_d 8 days back (> STALE_WINDOW_DAYS) -> untrustworthy -> E_1.
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:04")
        _seed_summary(s, did, date(2026, 11, 4), f_d=0.2)  # 9 days before target
        assert recover_start_energy(s, did, date(2026, 11, 13)) == FIRST_ENERGY


def test_incomplete_day_is_skipped_to_last_valid_f_d():
    # A day with no F_d (incomplete) is excluded; recovery chains off the last
    # valid F_d, not the incomplete one.
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:05")
        _seed_summary(s, did, date(2026, 11, 13), f_d=None)  # incomplete: no F_d
        _seed_summary(s, did, date(2026, 11, 12), f_d=0.3)  # last valid
        e = recover_start_energy(s, did, date(2026, 11, 14))
        assert e == pytest.approx(_expected_off(0.3))
        assert e < FIRST_ENERGY


# --- on-the-fly minute path -------------------------------------------------


# --- continuous minute path (cross-day doc §4) ------------------------------


def test_minute_metric_energy_is_continuous_across_midnight():
    """Cross-day doc §4: 「储能值…全天连续计算…不进行人为清零或重置」.

    The old spec-§8 model rebased energy onto a nightly recovered E_d, which
    jumped the curve at every day boundary (the 0→100 spike this file once
    guarded, in the other direction). The continuous model keeps ONE pressure
    trajectory P(t) — decayed by time, loaded by exercise, seeded from the last
    stored minute — so after a heavy day the first resting minutes of the next
    night still carry the pressure (no full-tank spike), energy climbs back
    smoothly as P decays, and minutes after local midnight keep accumulating in
    the same load day (§1: midnight only rolls the calendar label).
    """
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:06")
        # Day 1, 22:00–23:59: two hours of sustained load in the S1 zone
        # (hr=115, just under the 45%-HRR exercise threshold of ~118.5bpm →
        # ~1.44 load/min), one PPI per minute so each lands in its own bucket.
        # The run ends at 23:59 so the resting minutes below cross midnight
        # with only a one-minute gap — the trajectory stays continuous.
        base = datetime(2026, 11, 13, 22, 0)
        for m in range(120):
            s.add(
                PPI(
                    device_id=did,
                    time=base + timedelta(minutes=m),
                    hr=115,
                    spo2=950,
                    ppi=700,
                    activity=ActivityState.HIGH_ACTIVITY,
                )
            )
        s.commit()

    process_minute_metric(did)

    with Session(engine) as s:
        day1_last = s.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == did)
            .order_by(MinuteMetric.timestamp.desc())
            .limit(1)
        ).first()
        assert day1_last is not None
        heavy_energy = day1_last.total_energy
        assert heavy_energy < 90, "a heavy hour must drain the energy store"
        assert day1_last.energy_pressure is not None and day1_last.energy_pressure > 0

        # After local midnight (no settled sleep → the fallback boundary keeps
        # these minutes in the SAME load day, §1): resting minutes, hr=50 < the
        # 60bpm rest default → zero load, pure decay.
        night_base = datetime(2026, 11, 14, 0, 0)
        for m in range(10):
            s.add(
                PPI(
                    device_id=did,
                    time=night_base + timedelta(minutes=m),
                    hr=50,
                    spo2=950,
                    ppi=700,
                    activity=ActivityState.RELAXED,
                )
            )
        s.commit()

    process_minute_metric(did)

    with Session(engine) as s:
        night_rows = s.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == did)
            .where(MinuteMetric.timestamp >= datetime(2026, 11, 14))
            .order_by(MinuteMetric.timestamp.asc())
        ).all()
        assert len(night_rows) == 10
        first, last = night_rows[0], night_rows[-1]
        # §1: post-midnight minutes stay in the same load day (no calendar flip).
        assert {m.night_date for m in night_rows} == {date(2026, 11, 13)}
        # No full-tank rebase at the boundary: the first resting minute still
        # carries the heavy day's pressure.
        assert first.total_energy < 90
        assert first.total_energy <= heavy_energy + 2, "no upward spike at midnight"
        # Continuous recovery: energy climbs as the pressure decays, minute by
        # minute — never a jump, never a reset.
        assert last.total_energy > first.total_energy
        assert last.energy_pressure < first.energy_pressure
        for a, b in zip(night_rows, night_rows[1:]):
            assert b.total_energy - a.total_energy <= 2, "recovery must be gradual"


def test_minute_metric_first_night_defaults_to_first_energy():
    # No prior F_d anywhere: the very first night recovers to E_1 = 100 (correct).
    with Session(engine) as s:
        did = _make_device(s, "ER:00:00:00:00:07")
        # no summaries at all -> first enablement
        for m in range(3):
            s.add(
                PPI(
                    device_id=did,
                    time=datetime(2026, 11, 5, 8, m, 0),
                    hr=50,
                    spo2=950,
                    ppi=700,
                    activity=ActivityState.RELAXED,
                )
            )
        s.commit()

    process_minute_metric(did)

    with Session(engine) as s:
        first = s.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == did)
            .order_by(MinuteMetric.timestamp.asc())
            .limit(1)
        ).first()
        assert first is not None
        assert first.total_energy == 100  # E_1 = FIRST_ENERGY, the true first day

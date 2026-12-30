"""Regression tests for the cross-day audit — Batch 1 fixes.

One test per verified finding from the post-``f068149`` codebase audit
(the exemplar pattern: the cross-day rewrite changed a quantity's semantics
but left a consumer/calibration assuming the old one):

* **H1**  ``process_minute_metric`` seeded the per-day cumulative load and the
  energy pressure from the newest stored row *overall* — on a cursor rollback
  (clock-skew guard) or a rekey overlap that is a *future* row, so
  reprocessing double-counted the day's load and inflated the pressure
  trajectory. Seeds are now bounded to rows before the batch window.
* **H2**  ``sleep_metric?metric=heartRate`` selected minutes by
  ``night_date == night`` (wake-date key) — the night's minutes are keyed to
  the PREVIOUS load day, so the sleep-page curve was empty for every normal
  night. Now selected by ``[bed, wake)`` overlap like the oxygen branch.
* **H3**  ``process_sport_sessions`` deleted only sessions *starting inside*
  the cursor window — an in-progress ride was never replaced and every cycle
  appended another fragment. The window now extends back over touching
  sessions and replacement is overlap-based.
* **M2**  The no-summary minute branch used the age-based hr_max even though
  the chained value (``latest_summary``) was in scope — the same HR produced
  different load depending on when the minute was processed. Both writers
  (incremental + rekey) now chain.
* **M3**  ``clock_skew_guard`` rolled back only the MINUTE_METRIC cursor —
  late-synced exercise minutes older than the SPORT_SESSION cursor were never
  detected. Both event-time cursors now roll back together.
* **M6**  ``sleep_status`` for an unknown device returned the zeroed default
  (``sleepStatus="settled"``, ``stale=False``); siblings mark it stale. Now
  ``no_data`` + ``stale=True``.
* **M7**  ``sleep_metric?metric=oxygen`` scanned the device's whole PPI table
  per request; now bounded to the night's window (output unchanged).
* **L2**  ``/go`` fabricated a 100% energy ring for an energy-less day with no
  marker while the detail page flagged ``energyIncomplete``; GoData now
  carries the same flag.
* **L5**  ``process_daily_summary`` fell back to the night_date bucket even
  when a settled record existed (the bucket holds the wake day's *daytime*
  windows); the fallback is now only for record-less legacy devices.
* **L8**  (pre-existing, found in scope) ``load_data_from_file`` followed
  absolute paths and ``..`` out of STORAGE_PATH; now path-confined.
* **L11** ``sport_sessions.crossDay`` compared calendar days only; it now
  also checks the wake-anchored load-day boundary.
"""

import json
import math
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from newboom.api import app
from newboom.boom.sleep import _sleep_metric_points
from newboom.boom.sport import _crosses_load_or_calendar_day
from newboom.boom_compute import (
    _minute_load_increment,
    finalize_daily_summaries,
    process_daily_summary,
    process_minute_metric,
    process_sport_sessions,
)
from newboom.database import engine
from newboom.dayboundary import resolve_load_day
from newboom.model import (
    PPI,
    ActivityState,
    DailySummary,
    Device,
    MinuteMetric,
    Progress,
    Sleep,
    SportSession,
    Task,
    WindowMetric,
    WindowState,
)
from newboom.upload import clock_skew_guard

client = TestClient(app)  # bare client: no lifespan, so the worker loop never starts


# --- helpers (patterns from test_cross_day / test_daily_summary_pipeline) ----


def _device(session: Session, mac: str) -> int:
    dev = Device(name="audit", mac=mac, age=30, tz="08:00")
    session.add(dev)
    session.commit()
    session.refresh(dev)
    return int(dev.id)


def _main_sleep(
    session: Session,
    device_id: int,
    *,
    settle: datetime,
    wake: datetime,
    bed: datetime,
    total_h: float = 8.0,
    rest_hr: int = 55,
) -> None:
    """A settled MAIN Sleep record: bed → wake, settling at ``settle``."""
    session.add(
        Sleep(
            device_id=device_id,
            timezone="08:00",
            time=settle,
            sleep_onset_time=int((settle - bed).total_seconds()),
            awake_time=int((settle - wake).total_seconds()),
            light_sleep_period=int(total_h * 1800),
            deep_sleep_period=int(total_h * 1800),
            other_sleep_period=0,
            heart_rate_rest=rest_hr,
        )
    )
    session.commit()


def _ppi(
    session: Session, device_id: int, times, hr: int = 90,
    activity=ActivityState.RELAXED,
) -> None:
    for t in times:
        session.add(
            PPI(
                device_id=device_id, time=t, hr=hr, spo2=950, ppi=800,
                activity=activity,
            )
        )
    session.commit()


def _minute(
    session: Session,
    device_id: int,
    ts: datetime,
    *,
    night_date: date,
    hr: float = 150.0,
    load_delta: float = 0.2,
    tss_delta: float = 0.2,
) -> None:
    session.add(
        MinuteMetric(
            device_id=device_id,
            timestamp=ts,
            night_date=night_date,
            heart_rate=hr,
            s1_load=0.0,
            tss_load=0.0,
            total_load=0.0,
            total_energy=90,
            load_delta=load_delta,
            tss_delta=tss_delta,
        )
    )


# --- H1: seed bounds on cursor rollback --------------------------------------


def test_cursor_rollback_reprocess_is_idempotent():
    """H1: reprocessing a re-covered range must be a no-op.

    After ``clock_skew_guard`` rolls the cursor back into the middle of the
    processed range, the re-covered minutes must re-evolve from the state
    stored BEFORE the window — not from the day's newest (future) row, which
    double-counted the cumulative load and inflated the pressure trajectory.
    """
    with Session(engine) as s:
        did = _device(s, "AU:H1")
        base = datetime(2026, 11, 10, 10, 0)
        _ppi(s, did, [base + timedelta(minutes=m) for m in range(20)], hr=150)

    process_minute_metric(did)
    with Session(engine) as s:
        first = {
            m.timestamp: (m.tss_load, m.energy_pressure)
            for m in s.exec(
                select(MinuteMetric).where(MinuteMetric.device_id == did)
            ).all()
        }
        assert len(first) == 20
        prog = s.exec(
            select(Progress)
            .where(Progress.device_id == did)
            .where(Progress.task == Task.MINUTE_METRIC)
        ).first()
        # Roll the cursor back into the middle of the range, exactly as the
        # clock-skew guard does on a late sync (rows stay untouched).
        prog.end_time = base + timedelta(minutes=4, seconds=59)
        s.add(prog)
        s.commit()

    process_minute_metric(did)  # re-fetches PPI > cursor → re-covers 10:05..10:19

    with Session(engine) as s:
        second = {
            m.timestamp: (m.tss_load, m.energy_pressure)
            for m in s.exec(
                select(MinuteMetric).where(MinuteMetric.device_id == did)
            ).all()
        }
    assert set(second) == set(first)
    for ts, (tss1, p1) in first.items():
        tss2, p2 = second[ts]
        assert tss2 == pytest.approx(tss1, rel=1e-9), f"tss drifted at {ts}"
        assert p2 == pytest.approx(p1, rel=1e-9), f"pressure drifted at {ts}"


# --- H2: sleep-page heart-rate curve -----------------------------------------


def test_sleep_metric_heart_rate_reaches_minutes_of_the_night():
    """H2: the night's minutes are keyed to the PREVIOUS load day (bed→wake
    spans the wake boundary), so the curve must select by [bed, wake) overlap —
    ``night_date`` equality on the wake-date key returned [] for every normal
    night (and the calendar ``sleep`` tab with it)."""
    with Session(engine) as s:
        did = _device(s, "AU:H2")
        bed = datetime(2026, 11, 12, 23, 0)
        wake = datetime(2026, 11, 13, 7, 0)
        _main_sleep(s, did, settle=datetime(2026, 11, 13, 7, 30), wake=wake, bed=bed)
        night = wake.date()
        prev_day = night - timedelta(days=1)
        # In-window minutes, keyed to the previous load day as the pipeline
        # keys them (one every 30 min across the night).
        for m in range(0, 8 * 60, 30):
            _minute(s, did, bed + timedelta(minutes=m), night_date=prev_day, hr=60.0)
        # A post-wake minute keyed to the wake day: outside [bed, wake) → out.
        _minute(s, did, datetime(2026, 11, 13, 9, 0), night_date=night, hr=70.0)
        s.commit()

        points = _sleep_metric_points(s, did, night, "heartRate")

    assert len(points) == 16
    assert {p.time for p in points} == {
        (bed + timedelta(minutes=m)).strftime("%H:%M")
        for m in range(0, 8 * 60, 30)
    }


def test_sleep_metric_oxygen_returns_only_window_points():
    """M7: bounding the oxygen query to [bed, wake) must not change its output
    — only the night's reported SpO2 points (device-raw ÷10), chronological."""
    with Session(engine) as s:
        did = _device(s, "AU:M7")
        bed = datetime(2026, 11, 12, 23, 0)
        wake = datetime(2026, 11, 13, 7, 0)
        _main_sleep(s, did, settle=datetime(2026, 11, 13, 7, 30), wake=wake, bed=bed)
        for t, spo2 in [
            (datetime(2026, 11, 12, 23, 30), 950),  # in window
            (datetime(2026, 11, 13, 3, 0), 940),  # in window
            (datetime(2026, 11, 13, 9, 0), 960),  # after wake
            (datetime(2026, 11, 12, 22, 0), 970),  # before bed
            (datetime(2026, 11, 13, 4, 0), 0),  # in window, not reported → skip
        ]:
            s.add(
                PPI(
                    device_id=did, time=t, hr=60, spo2=spo2, ppi=700,
                    activity=ActivityState.RELAXED,
                )
            )
        s.commit()
        points = _sleep_metric_points(s, did, wake.date(), "oxygen")

    assert [(p.time, p.value) for p in points] == [("23:30", 95), ("03:00", 94)]


# --- H3: sport-session fragmentation -----------------------------------------


def test_in_progress_ride_stays_one_session_across_cycles():
    """H3: one ride = one record, even when the cursor advances mid-ride.

    Without extending the window back over the in-progress session and
    replacing by overlap, each cycle appended another fragment while the
    original survived (its start fell outside the delete window)."""
    base = datetime(2026, 11, 10, 6, 0)
    with Session(engine) as s:
        did = _device(s, "AU:H3")
        for m in range(30):
            _minute(s, did, base + timedelta(minutes=m), night_date=base.date())
        s.commit()

    assert process_sport_sessions(did) == 1  # cycle 1: the 30-min ride
    with Session(engine) as s:
        rows = s.exec(
            select(SportSession).where(SportSession.device_id == did)
        ).all()
        assert len(rows) == 1
        assert rows[0].minutes == 30

    # Cycle 2: ten more exercise minutes (the cursor now sits at minute 29).
    with Session(engine) as s:
        for m in range(30, 40):
            _minute(s, did, base + timedelta(minutes=m), night_date=base.date())
        s.commit()
    process_sport_sessions(did)

    with Session(engine) as s:
        rows = s.exec(
            select(SportSession)
            .where(SportSession.device_id == did)
            .order_by(SportSession.start)
        ).all()
    assert len(rows) == 1, "one ride must stay one record across cycles"
    assert rows[0].start == base
    assert rows[0].minutes == 40


# --- M2: chained hr_max for pre-summary minutes ------------------------------


def test_minute_load_chains_hr_max_from_latest_summary():
    """M2: with no summary for the minute's day yet, hr_max must chain from the
    most recent closed day — the age-based default (190 for age 30) would give
    a different load for the same HR depending on processing time."""
    with Session(engine) as s:
        did = _device(s, "AU:M2")
        s.add(
            DailySummary(
                device_id=did,
                summary_date=date(2026, 11, 9),
                rest_heart_rate_avg=55.0,  # makes it match the latest_summary query
                hr_max=160.0,  # a previously raised max, below the age-based 190
            )
        )
        s.commit()
        _ppi(s, did, [datetime(2026, 11, 10, 10, 0)], hr=150)

    process_minute_metric(did)
    with Session(engine) as s:
        m = s.exec(
            select(MinuteMetric).where(MinuteMetric.device_id == did)
        ).first()
        assert m is not None
        tss_delta = m.tss_delta

    _, chained = _minute_load_increment(False, 55.0, 160.0, 150.0)
    _, age_based = _minute_load_increment(False, 55.0, 190.0, 150.0)
    assert chained != pytest.approx(age_based)  # the scenario discriminates
    assert tss_delta == pytest.approx(chained)


# --- M3: clock-skew guard rolls back both cursors ----------------------------


def test_clock_skew_guard_rolls_back_both_event_cursors():
    """M3: late-synced exercise minutes older than the SPORT_SESSION cursor
    would never be detected (that cursor only moves forward), so the guard
    must roll it back together with MINUTE_METRIC."""
    with Session(engine) as s:
        did = _device(s, "AU:M3")
        s.add(
            Progress(
                device_id=did,
                task=Task.MINUTE_METRIC,
                end_time=datetime(2026, 11, 10, 12, 0),
            )
        )
        s.add(
            Progress(
                device_id=did,
                task=Task.SPORT_SESSION,
                end_time=datetime(2026, 11, 10, 12, 0),
            )
        )
        s.add(
            PPI(
                device_id=did, time=datetime(2026, 11, 10, 12, 0), hr=60,
                spo2=950, ppi=700, activity=ActivityState.RELAXED,
            )
        )
        s.commit()

        clock_skew_guard(s, did, [datetime(2026, 11, 10, 9, 0)])
        s.commit()

        cursors = {
            p.task: p.end_time
            for p in s.exec(
                select(Progress).where(Progress.device_id == did)
            ).all()
        }
    want = datetime(2026, 11, 10, 9, 0) - timedelta(seconds=1)
    assert cursors[Task.MINUTE_METRIC] == want
    assert cursors[Task.SPORT_SESSION] == want


# --- M6: unknown-device sleep_status -----------------------------------------


def test_sleep_status_unknown_device_is_never_settled():
    """M6: the device-not-found branch claimed sleepStatus='settled' /
    stale=False while every sibling card endpoint marks it stale=True."""
    r = client.get("/devices/AU:NONE/sleep_status")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["sleepStatus"] == "no_data"
    assert data["stale"] is True
    assert data["asOf"] is None


# --- L2: home energyIncomplete parity ----------------------------------------


def test_go_flags_energy_incomplete_like_energy_status():
    """L2: an energy-less day (summary but no minutes) falls back to E_d=1.0
    → a fabricated 100% ring; /go must carry the same energyIncomplete flag
    the detail endpoint serves, so home and detail never disagree."""
    with Session(engine) as s:
        did = _device(s, "AU:L2")
        device = s.exec(select(Device).where(Device.id == did)).first()
        load_day = resolve_load_day(s, device, datetime.now()).day
        s.add(
            DailySummary(
                device_id=did, summary_date=load_day, energy_incomplete=True
            )
        )
        s.commit()

    r = client.get("/devices/AU:L2/go")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["energyIncomplete"] is True


# --- L5: bucket fallback only for record-less legacy devices -----------------


def test_bucket_fallback_skipped_when_settled_record_exists():
    """L5: with a settled record, nightly windows come from [bed, wake) overlap
    ONLY — the night_date bucket holds the wake day's daytime windows, so the
    old fallback scored the wrong period while the overlap lagged."""
    with Session(engine) as s:
        did = _device(s, "AU:L5")
        bed = datetime(2026, 11, 12, 23, 0)
        wake = datetime(2026, 11, 13, 7, 0)
        _main_sleep(s, did, settle=datetime(2026, 11, 13, 7, 30), wake=wake, bed=bed)
        # Daytime windows bucketed to the wake date, outside [bed, wake):
        # the overlap yields nothing (window stage lagging the record).
        for i in range(6):
            ws = datetime(2026, 11, 13, 9, 0) + timedelta(minutes=5 * i)
            s.add(
                WindowMetric(
                    device_id=did,
                    night_date=date(2026, 11, 13),
                    window_start=ws,
                    window_end=ws + timedelta(minutes=5),
                    window_mid_h=0.0,
                    valid_ratio=1.0,
                    rmssd_ms=40.0,
                    ln_rmssd=math.log(40.0),
                    state=WindowState.PARASYMPATHETIC,
                    is_sleep=True,
                    fresh=False,
                )
            )
        s.commit()

        process_daily_summary(did, date(2026, 11, 13))

        with Session(engine) as s2:
            summary = s2.exec(
                select(DailySummary)
                .where(DailySummary.device_id == did)
                .where(DailySummary.summary_date == date(2026, 11, 13))
            ).first()
    assert summary is not None  # the settled record still gets a summary
    # The daytime bucket windows must NOT score the night: hrv stays unscored
    # until the night's own windows land (recompute follows).
    assert summary.hrv_night_val is None


# --- L8: storage path containment --------------------------------------------


def test_load_data_from_file_is_path_confined(tmp_path, monkeypatch):
    """L8 (pre-existing, found in scope): the file endpoint's ``:path``
    converter passes absolute paths and ``..`` through; loading must stay
    inside STORAGE_PATH."""
    import newboom.storage as storage

    storage_dir = tmp_path / "uploads"
    storage_dir.mkdir()
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"secret": True}))
    (storage_dir / "in.json").write_text(json.dumps({"ok": True}))
    monkeypatch.setattr(storage, "STORAGE_PATH", storage_dir)

    assert storage.load_data_from_file("in.json") == {"ok": True}
    with pytest.raises(ValueError):
        storage.load_data_from_file("../secret.json")
    with pytest.raises(ValueError):
        storage.load_data_from_file(str(secret))


# --- L11: crossDay respects the load-day boundary ----------------------------


def test_cross_day_flag_catches_load_day_boundary_within_one_calendar_day():
    """L11: a 05:00–09:00 ride across a 06:30 wake crosses the load-day
    boundary while staying inside one calendar day — the calendar-only
    comparison under-reported exactly that case."""
    with Session(engine) as s:
        did = _device(s, "AU:L11")
        _main_sleep(
            s,
            did,
            settle=datetime(2026, 11, 13, 7, 0),
            wake=datetime(2026, 11, 13, 6, 30),
            bed=datetime(2026, 11, 12, 23, 0),
        )
        ride = SportSession(
            device_id=did,
            start=datetime(2026, 11, 13, 5, 0),
            end=datetime(2026, 11, 13, 9, 0),
            minutes=240,
            total_load=10.0,
            total_tss=5.0,
            peak_hr=150.0,
            updated_at=datetime(2026, 11, 13, 9, 0),
        )
        device = s.exec(select(Device).where(Device.id == did)).first()
        flag = _crosses_load_or_calendar_day(s, device, ride)
        # The discriminator: inside ONE calendar day (the old code said False)…
        assert ride.start.date() == (ride.end - timedelta(minutes=1)).date()
    assert flag is True  # …but it crosses the 06:30 wake boundary → True


# --- L1: incomplete days don't churn the finalize chain ----------------------


def test_incomplete_day_does_not_churn_the_finalize_chain():
    """L1: a minute-less day is flagged incomplete ONCE. Re-finalizing the
    already-flagged day every cycle kept it 'stale' forever (total_load stays
    None), force-re-running the later-day finalize chain on every worker pass
    — pure write churn with no value change."""
    with Session(engine) as s:
        did = _device(s, "AU:L1")
        device = s.exec(select(Device).where(Device.id == did)).first()
        cur = resolve_load_day(s, device, datetime.now()).day
        gap_day = cur - timedelta(days=1)
        s.add(DailySummary(device_id=did, summary_date=gap_day))  # no minutes
        s.commit()

    assert finalize_daily_summaries(did) == 1  # first pass flags the gap day
    with Session(engine) as s:
        summary = s.exec(
            select(DailySummary)
            .where(DailySummary.device_id == did)
            .where(DailySummary.summary_date == gap_day)
        ).first()
        assert summary.energy_incomplete is True
        assert summary.total_load is None

    # Second pass: the flagged day is settled — no re-finalize, no churn.
    assert finalize_daily_summaries(did) == 0

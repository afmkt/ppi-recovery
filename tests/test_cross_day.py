"""Cross-day data-update rules — docs/cross-day-update.docx compliance tests.

Covers the doc's seven sections against the implementation:

* §1  midnight only rolls the calendar label; load keeps accumulating; the
      open day is not frozen/finalized at 00:00; detail pages never flip to an
      empty calendar-today bucket (the reported home-vs-detail bug).
* §2  the load-day boundary is the main sleep's real wake-up time; still asleep
      at the fallback hour → keep waiting; naps never reset.
* §3  08:00-style fallback when the wake is unknown; per-device backup hour;
      manual wake confirmation; recalculation when the accurate record lands
      late (the 5am-wake / 6am-run / 9am-sync example).
* §4  continuous energy (no boundary rebase) + rolling-24h trend windows.
* §5  sleep attributed to the final wake-up date; no fabricated sleep scores;
      settled/all_nighter/no_data/incomplete distinguished; naps recorded
      separately; the report keeps its date label.
* §6  one continuous exercise session across midnight.
* §7  home and detail pages agree after midnight.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

import newboom.boom.body_metrics as body_metrics_mod
import newboom.boom.energy as energy_mod
import newboom.boom.home as home_mod
import newboom.boom.sleep as sleep_mod
import newboom.boom.staleness as staleness_mod
import newboom.boom.wake as wake_mod
import newboom.boom_compute as boom_compute
import newboom.dayboundary as dayboundary
from newboom.api import app
from newboom.boom.nights import nap_records
from newboom.database import engine
from newboom.dayboundary import (
    boundaries_over,
    day_at,
    request_rekey,
    resolve_boundary,
)
from newboom.model import (
    PPI,
    ActivityState,
    DailySummary,
    Device,
    MinuteMetric,
    Sleep,
    SportSession,
    WakeConfirmation,
    WindowMetric,
)

client = TestClient(app)  # bare client: no lifespan, so the worker loop never starts

TODAY = datetime.now().date()
YESTERDAY = TODAY - timedelta(days=1)


# --- helpers ------------------------------------------------------------------


def _freeze(monkeypatch, when: datetime, *modules) -> None:
    """Pin ``datetime.now()`` in the given modules to ``when``."""

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: N805
            return when

    for mod in modules:
        monkeypatch.setattr(mod, "datetime", _Frozen)


def _device(session: Session, mac: str, **kw) -> int:
    dev = Device(name="xd", mac=mac, age=30, tz="08:00", **kw)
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
    onset = int((settle - bed).total_seconds())
    awake = int((settle - wake).total_seconds())
    session.add(
        Sleep(
            device_id=device_id,
            timezone="08:00",
            time=settle,
            sleep_onset_time=onset,
            awake_time=awake,
            light_sleep_period=int(total_h * 1800),
            deep_sleep_period=int(total_h * 1800),
            other_sleep_period=0,
            heart_rate_rest=rest_hr,
        )
    )
    session.commit()


def _ppi(session: Session, device_id: int, times, hr: int = 90, activity=ActivityState.RELAXED) -> None:
    for t in times:
        session.add(
            PPI(
                device_id=device_id,
                time=t,
                hr=hr,
                spo2=950,
                ppi=800,
                activity=activity,
            )
        )
    session.commit()


def _minute_at(session: Session, device_id: int, ts: datetime) -> MinuteMetric | None:
    return session.exec(
        select(MinuteMetric)
        .where(MinuteMetric.device_id == device_id)
        .where(MinuteMetric.timestamp == ts)
    ).first()


def _minute_times(start: datetime, count: int, step: timedelta = timedelta(minutes=1)):
    return [start + i * step for i in range(count)]


# --- §2/§3: boundary resolution ----------------------------------------------


def test_boundary_is_the_real_wake_not_a_fixed_hour():
    """§2: wake 05:00 → the new day starts 05:00, not 08:00."""
    with Session(engine) as s:
        did = _device(s, "XD:01")
        _main_sleep(
            s,
            did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 7, 0),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0),
        )
        dev = s.exec(select(Device).where(Device.id == did)).first()

        before = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 4, 59))
        assert before.day == YESTERDAY  # still the previous cycle
        after = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0))
        assert after.day == TODAY
        assert after.start.hour == 5 and after.start.minute == 0
        assert after.source == "wake"


def test_still_asleep_at_fallback_hour_waits_for_wake():
    """§2: 「早上8点还在睡觉，继续等待用户起床」 + §3 cap for multi-day streaks."""
    with Session(engine) as s:
        did = _device(s, "XD:02")
        _main_sleep(
            s,
            did,
            settle=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 9, 0),
            wake=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 7, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0)
            - timedelta(days=1),
        )
        dev = s.exec(select(Device).where(Device.id == did)).first()
        nine = datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0)

        # Sleeping right now (fresh sleep-state PPI) → the 08:00 fallback waits.
        _ppi(s, did, [_ppi_time(nine, minutes=-30)], activity=ActivityState.LIGHT_SLEEP)
        waiting = resolve_boundary(s, dev, nine)
        assert waiting.day == YESTERDAY
        assert waiting.source == "wake"
        assert waiting.start.hour == 7

        # Awake again → the fallback fires.
        _ppi(s, did, [_ppi_time(nine, minutes=-5)], activity=ActivityState.RELAXED)
        fired = resolve_boundary(s, dev, nine)
        assert fired.day == TODAY
        assert fired.source == "fallback"
        assert fired.start.hour == 8

        # §3 cap: a night that passed long ago without any settled record resets
        # at the fallback hour even if PPI still reports sleep states.
        old_did = _device(s, "XD:02B")
        _main_sleep(
            s,
            old_did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0) - timedelta(days=2, hours=2),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 7, 0) - timedelta(days=2),
            bed=datetime(TODAY.year, TODAY.month, TODAY.day, 23, 0) - timedelta(days=3),
        )
        _ppi(s, old_did, [_ppi_time(nine, minutes=-10)], activity=ActivityState.DEEP_SLEEP)
        old_dev = s.exec(select(Device).where(Device.id == old_did)).first()
        capped = resolve_boundary(s, old_dev, nine)
        assert capped.day == TODAY  # > STILL_ASLEEP_MAX_WAIT_H since the last wake
        assert capped.source == "fallback"


def _ppi_time(base: datetime, *, hours: int = 0, minutes: int = 0) -> datetime:
    return base + timedelta(hours=hours, minutes=minutes)


def test_all_nighter_and_missing_data_fall_back_to_eight():
    """§3: no settled sleep → the day re-accumulates at 08:00."""
    with Session(engine) as s:
        did = _device(s, "XD:03")
        dev = s.exec(select(Device).where(Device.id == did)).first()
        early = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 7, 0))
        assert early.day == YESTERDAY and early.source == "fallback"
        late = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0))
        assert late.day == TODAY and late.source == "fallback"
        assert late.start.hour == 8


def test_nap_never_resets_the_day():
    """§2: 午睡/短暂补觉不重新累计 — only MAIN sleeps open a day."""
    with Session(engine) as s:
        did = _device(s, "XD:04")
        _main_sleep(
            s,
            did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 7, 0),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0),
        )
        # A 1h nap settling at 13:00 — below MAIN_SLEEP_MIN_SECONDS, never a boundary.
        s.add(
            Sleep(
                device_id=did,
                timezone="08:00",
                time=datetime(TODAY.year, TODAY.month, TODAY.day, 13, 0),
                sleep_onset_time=3600,
                awake_time=0,
                light_sleep_period=3600,
                deep_sleep_period=0,
                other_sleep_period=0,
                heart_rate_rest=55,
            )
        )
        s.commit()
        dev = s.exec(select(Device).where(Device.id == did)).first()
        b = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 14, 0))
        assert b.day == TODAY
        assert b.start.hour == 5  # the main wake, not the 13:00 nap wake
        assert nap_records(s, did, YESTERDAY, TODAY)[0].total_sleep_seconds == 3600


def test_manual_confirmation_stands_in_until_real_data_wins():
    """§3: manual wake confirmation; the accurate record supersedes it."""
    with Session(engine) as s:
        did = _device(s, "XD:05")
        dev = s.exec(select(Device).where(Device.id == did)).first()
        wake_at = datetime(TODAY.year, TODAY.month, TODAY.day, 6, 30)
        s.add(WakeConfirmation(device_id=did, wake_time=wake_at))
        s.commit()
        b = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 10, 0))
        assert b.source == "manual" and b.start == wake_at and b.day == TODAY

        # The device's settled record for the same night arrives later → it wins.
        _main_sleep(
            s,
            did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0),
        )
        b2 = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 10, 0))
        assert b2.source == "wake" and b2.start.hour == 5 and b2.day == TODAY


def test_device_can_set_its_own_backup_hour():
    """§3: 长期上夜班的用户，可以自行设置备用时间."""
    with Session(engine) as s:
        did = _device(s, "XD:06", fallback_wake_hour=18)
        dev = s.exec(select(Device).where(Device.id == did)).first()
        assert resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 10, 0)).day == YESTERDAY
        late = resolve_boundary(s, dev, datetime(TODAY.year, TODAY.month, TODAY.day, 19, 0))
        assert late.day == TODAY and late.start.hour == 18


def test_boundaries_over_segments_a_batch():
    """The piecewise resolution that keys a day of minutes costs a few events."""
    with Session(engine) as s:
        did = _device(s, "XD:07")
        _main_sleep(
            s,
            did,
            settle=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 9, 0),
            wake=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 7, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 0, 0) - timedelta(days=1),
        )
        _main_sleep(
            s,
            did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 7, 0),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0),
        )
        dev = s.exec(select(Device).where(Device.id == did)).first()
        t0 = datetime(TODAY.year, TODAY.month, TODAY.day, 0, 0)
        segs = boundaries_over(s, dev, t0, t0 + timedelta(hours=12))
        assert day_at(segs, t0 + timedelta(hours=4)) == YESTERDAY
        assert day_at(segs, t0 + timedelta(hours=6)) == TODAY


# --- §1: midnight keeps the day alive -----------------------------------------


def test_post_midnight_minutes_stay_in_the_open_day_and_finalize_late(
    monkeypatch,
):
    """§1 core regression: the old pipeline finalized the day ~10 s after
    midnight, freezing total_load/F_d at the 00:00 value and dropping every
    post-midnight minute from the day's aggregates (while the curve kept
    growing). Now the day stays open until its boundary passes, and the late
    minutes are included when it finalizes."""
    frozen = datetime(TODAY.year, TODAY.month, TODAY.day, 0, 5)
    _freeze(monkeypatch, frozen, boom_compute, dayboundary)
    with Session(engine) as s:
        did = _device(s, "XD:08")
        _main_sleep(
            s,
            did,
            settle=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 9, 0),
            wake=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 7, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 0, 0) - timedelta(days=1),
        )
        # Evening load + post-midnight load, one continuous run of minutes.
        _ppi(s, did, _minute_times(datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 22, 0), 10), hr=100)
        _ppi(
            s,
            did,
            _minute_times(datetime(TODAY.year, TODAY.month, TODAY.day, 0, 0), 5),
            hr=100,
        )

    boom_compute.process_minute_metric(did)

    # Every minute — including the post-midnight ones — is in YESTERDAY's cycle.
    with Session(engine) as s:
        night_rows = s.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == did)
            .order_by(col(MinuteMetric.timestamp).asc())
        ).all()
        assert len(night_rows) == 15
        assert {m.night_date for m in night_rows} == {YESTERDAY}

    # Pipeline at 00:05: YESTERDAY is the OPEN load day → a summary row exists
    # but is NOT finalized (no frozen-at-midnight total).
    boom_compute.process_daily_summary_pipeline(did)
    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary)
            .where(DailySummary.device_id == did)
            .where(DailySummary.summary_date == YESTERDAY)
        ).first()
        assert summ is not None, "the open day keeps a rolling summary"
        assert summ.total_load is None, "the day must not freeze at midnight"

    # 09:00: no settled sleep for tonight → the 08:00 fallback closed YESTERDAY.
    _freeze(monkeypatch, datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0), boom_compute, dayboundary)
    boom_compute.process_daily_summary_pipeline(did)
    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary)
            .where(DailySummary.device_id == did)
            .where(DailySummary.summary_date == YESTERDAY)
        ).first()
        minutes = s.exec(
            select(MinuteMetric)
            .where(MinuteMetric.device_id == did)
            .where(MinuteMetric.night_date == YESTERDAY)
            .order_by(col(MinuteMetric.timestamp).asc())
        ).all()
        assert summ.total_load == pytest.approx(sum(m.load_delta for m in minutes))
        post_midnight = sum(m.load_delta for m in minutes if m.timestamp.hour < 8 and m.timestamp.date() == TODAY)
        assert post_midnight > 0, "scenario must include post-midnight load"
        assert summ.total_load > sum(
            m.load_delta for m in minutes if m.timestamp.date() == YESTERDAY
        ) + 1e-9, "the finalized total must include the post-midnight minutes"
        assert summ.energy_end_f is not None
        assert summ.supercomp_time  # computed golden-window text, not hardcoded

    # Idempotent: another pass changes nothing.
    boom_compute.process_daily_summary_pipeline(did)
    with Session(engine) as s:
        again = s.exec(
            select(DailySummary)
            .where(DailySummary.device_id == did)
            .where(DailySummary.summary_date == YESTERDAY)
        ).first()
        assert again.total_load == pytest.approx(summ.total_load)


# --- §3: late sync re-keys the run into the new day ----------------------------


def test_late_synced_run_moves_into_the_new_day_after_wake_settles(monkeypatch):
    """§3 example: wake 05:00, run 06:00, sync 09:00 — the 06:00 run's load
    must count for the NEW day once the night's record settles, and the
    pre-wake minutes must stay in the old day."""
    _freeze(
        monkeypatch,
        datetime(TODAY.year, TODAY.month, TODAY.day, 9, 30),
        boom_compute,
        dayboundary,
    )
    with Session(engine) as s:
        did = _device(s, "XD:09")
        _main_sleep(
            s,
            did,
            settle=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 9, 0),
            wake=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 7, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 0, 0) - timedelta(days=1),
        )
        _ppi(s, did, _minute_times(datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0), 10), hr=90)
        _ppi(s, did, _minute_times(datetime(TODAY.year, TODAY.month, TODAY.day, 4, 0), 10), hr=90)
        _ppi(s, did, _minute_times(datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0), 10), hr=150)

    boom_compute.process_minute_metric(did)

    def _day_of(ts: datetime) -> date | None:
        with Session(engine) as s:
            m = _minute_at(s, did, ts)
            return m.night_date if m else None

    # Provisional (tonight's record not settled): the 06:00 run sits in the
    # old day under the fallback/keep-waiting boundary.
    assert _day_of(datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0)) == YESTERDAY

    # First re-key pass sets the watermark (nothing new to re-key yet).
    boom_compute.process_rekey(did)
    assert _day_of(datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0)) == YESTERDAY

    # 09:00 sync: the night settles with a real 05:00 wake → recalculate.
    with Session(engine) as s:
        _main_sleep(
            s,
            did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0),
        )
        request_rekey(s, did)

    recomputed = boom_compute.process_rekey(did)
    assert recomputed >= 2  # the old day and the new day both moved
    assert _day_of(datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0)) == TODAY, (
        "the 06:00 run must count for the new day (cross-day doc §3)"
    )
    assert _day_of(datetime(TODAY.year, TODAY.month, TODAY.day, 4, 0)) == YESTERDAY, (
        "pre-wake minutes stay in the old day"
    )
    assert _day_of(datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0)) == YESTERDAY


# --- §4: continuous energy + rolling windows -----------------------------------


def test_energy_trend_defaults_to_rolling_24h(monkeypatch):
    """§4: no dates → hourly points over [now−24h, now] with ``ts``."""
    _freeze(monkeypatch, datetime(TODAY.year, TODAY.month, TODAY.day, 12, 0), energy_mod)
    with Session(engine) as s:
        did = _device(s, "XD:10")
        for ts, e in (
            (_ppi_time(datetime(TODAY.year, TODAY.month, TODAY.day, 10, 5)), 70),
            (_ppi_time(datetime(TODAY.year, TODAY.month, TODAY.day, 10, 35)), 72),
            (_ppi_time(datetime(TODAY.year, TODAY.month, TODAY.day, 11, 10)), 75),
            (_ppi_time(datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0)) - timedelta(days=2), 50),
        ):
            s.add(
                MinuteMetric(
                    device_id=did,
                    timestamp=ts,
                    night_date=ts.date(),
                    heart_rate=60,
                    total_energy=e,
                    energy_pressure=10.0,
                )
            )
        s.commit()

    r = client.get("/devices/XD:10/energy_trend")
    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data) == 2  # only the in-window hours
    by_hour = {p["ts"]: p["value"] for p in data}
    assert all(p["ts"] for p in data)
    assert by_hour[f"{TODAY.isoformat()}T10:00"] == 71  # (70+72)/2
    assert by_hour[f"{TODAY.isoformat()}T11:00"] == 75


def test_body_metrics_hrv_rolling_window(monkeypatch):
    """§4: HRV trend defaults to the continuous rolling window."""
    _freeze(monkeypatch, datetime(TODAY.year, TODAY.month, TODAY.day, 12, 0), body_metrics_mod)
    with Session(engine) as s:
        did = _device(s, "XD:11")
        for ts, rmssd in (
            (datetime(TODAY.year, TODAY.month, TODAY.day, 10, 10), 40.0),
            (datetime(TODAY.year, TODAY.month, TODAY.day, 10, 40), 44.0),
            (datetime(TODAY.year, TODAY.month, TODAY.day, 11, 20), 50.0),
        ):
            s.add(
                WindowMetric(
                    device_id=did,
                    night_date=ts.date(),
                    window_start=ts,
                    window_end=ts + timedelta(minutes=5),
                    window_mid_h=0.0,
                    valid_ratio=1.0,
                    rmssd_ms=rmssd,
                    is_sleep=False,
                    fresh=False,
                )
            )
        s.commit()

    r = client.get("/devices/XD:11/body_metrics", params={"metric": "hrv"})
    assert r.status_code == 200
    data = r.json()["data"]
    by_hour = {p["ts"]: p["value"] for p in data["trendData"]}
    assert by_hour[f"{TODAY.isoformat()}T10:00"] == 42  # (40+44)/2
    assert by_hour[f"{TODAY.isoformat()}T11:00"] == 50


# --- §5: sleep attribution, no fabricated scores, statuses, naps ---------------


def test_sleep_is_attributed_to_the_final_wake_date():
    """§5: 「睡眠数据归属于最终起床的日期」 — independent of the 08:00 fold."""
    with Session(engine) as s:
        did = _device(s, "XD:12")
        _main_sleep(
            s,
            did,
            settle=datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0),
            wake=datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0),
        )
        rec = s.exec(select(Sleep).where(Sleep.device_id == did)).first()
        assert rec.night_date == TODAY  # wake date, not the settle-moment fold
        from newboom.dayboundary import main_record_for_day

        assert main_record_for_day(s, did, TODAY) is not None
        assert main_record_for_day(s, did, YESTERDAY) is None


def test_no_fabricated_sleep_metrics_without_a_record():
    """§5: 「没有实际监测数据时，不生成睡眠评分和睡眠阶段数据」 — the old code
    fabricated 7h / quality 75 / 23:00 bedtime with no Sleep record, leaking a
    fake sleep score into /go."""
    with Session(engine) as s:
        did = _device(s, "XD:13")
        for i in range(5):
            ws = datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0) + timedelta(minutes=5 * i)
            s.add(
                WindowMetric(
                    device_id=did,
                    night_date=TODAY,
                    window_start=ws,
                    window_end=ws + timedelta(minutes=5),
                    window_mid_h=i / 12.0,
                    valid_ratio=1.0,
                    rmssd_ms=40.0,
                    is_sleep=False,  # awake all day — no sleep windows
                    fresh=False,
                )
            )
        s.commit()

    boom_compute.process_daily_summary(did, TODAY)
    with Session(engine) as s:
        summ = s.exec(
            select(DailySummary)
            .where(DailySummary.device_id == did)
            .where(DailySummary.summary_date == TODAY)
        ).first()
        assert summ is not None
        assert summ.sleep_quality is None
        assert summ.sleep_score is None
        assert summ.bed_time_val is None
        assert summ.rest_heart_rate_val is None
        assert summ.status_score is not None  # the day itself still scores


def test_sleep_status_distinguishes_the_no_sleep_cases(monkeypatch):
    """§5: 通宵未睡 / 未佩戴(无数据) / 识别失败(未结算) must be told apart."""
    _freeze(monkeypatch, datetime(TODAY.year, TODAY.month, TODAY.day, 23, 0), sleep_mod, staleness_mod)
    night = TODAY - timedelta(days=2)  # detection window fully in the past
    nd = night.isoformat()

    specs = {
        # no PPI at all in the window → no_data
        "no_data": "XD:14A",
        # worn, awake through the night → all_nighter
        "all_nighter": "XD:14B",
        # sleep-state PPI but no settled record → incomplete
        "incomplete": "XD:14C",
        # a main record waking on `night` → settled
        "settled": "XD:14D",
    }
    with Session(engine) as s:
        ids = {key: _device(s, mac) for key, mac in specs.items()}
        _ppi(
            s,
            ids["all_nighter"],
            [datetime(night.year, night.month, night.day, 22, 0) + timedelta(hours=1)],
            activity=ActivityState.RELAXED,
        )
        _ppi(
            s,
            ids["incomplete"],
            [datetime(night.year, night.month, night.day, 22, 0) + timedelta(hours=1)],
            activity=ActivityState.LIGHT_SLEEP,
        )
        _main_sleep(
            s,
            ids["settled"],
            settle=datetime(night.year, night.month, night.day, 9, 0),
            wake=datetime(night.year, night.month, night.day, 7, 0),
            bed=datetime(night.year, night.month, night.day, 0, 0) - timedelta(days=1),
        )

    expected = {"no_data": "no_data", "all_nighter": "all_nighter", "incomplete": "incomplete", "settled": "settled"}
    for key, mac in specs.items():
        r = client.get(f"/devices/{mac}/sleep_status", params={"date": nd})
        assert r.status_code == 200, key
        data = r.json()["data"]
        # asOf must be the requested night — a None asOf here would mean the
        # zeroed device-not-found payload (whose default sleepStatus is also
        # "settled"), so assert it explicitly.
        assert data["asOf"] == nd, key
        assert data["sleepStatus"] == expected[key], key


def test_naps_are_recorded_separately():
    """§5: 午睡/补觉单独记录 — the naps endpoint lists them; the night report
    and the load-day boundary never use them."""
    with Session(engine) as s:
        did = _device(s, "XD:15")
        _main_sleep(
            s,
            did,
            settle=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 8, 0),
            wake=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 7, 0),
            bed=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 0, 0) - timedelta(days=1),
        )
        s.add(
            Sleep(
                device_id=did,
                timezone="08:00",
                time=datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 13, 0),
                sleep_onset_time=3600,
                awake_time=0,
                light_sleep_period=3600,
                deep_sleep_period=0,
                other_sleep_period=0,
                heart_rate_rest=55,
            )
        )
        s.commit()

    r = client.get(
        "/devices/XD:15/sleep_naps",
        params={"startDate": (TODAY - timedelta(days=2)).isoformat(), "endDate": TODAY.isoformat()},
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data) == 1
    assert data[0]["date"] == YESTERDAY.isoformat()
    assert data[0]["durationMin"] == 60
    assert data[0]["type"] == "nap"


# --- §6: one complete session across midnight ----------------------------------


def _seed_exercise_minutes(session: Session, did: int, start: datetime, minutes: int) -> None:
    for i in range(minutes):
        ts = start + timedelta(minutes=i)
        session.add(
            MinuteMetric(
                device_id=did,
                timestamp=ts,
                night_date=ts.date(),
                heart_rate=150,
                load_delta=0.5,
                tss_delta=0.5,
                total_energy=70,
                energy_pressure=50.0,
            )
        )
    session.commit()


def test_one_session_spanning_midnight_is_one_record():
    with Session(engine) as s:
        did = _device(s, "XD:16")
        _seed_exercise_minutes(s, did, datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0), 120)
        _seed_exercise_minutes(s, did, datetime(TODAY.year, TODAY.month, TODAY.day, 1, 0), 60)

    boom_compute.process_sport_sessions(did)
    with Session(engine) as s:
        sessions = s.exec(select(SportSession).where(SportSession.device_id == did)).all()
        assert len(sessions) == 1, "a ride across midnight stays ONE record (§6)"
        sess = sessions[0]
        assert sess.start == datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 23, 0)
        assert sess.end == datetime(TODAY.year, TODAY.month, TODAY.day, 2, 0)
        assert sess.minutes == 180
        assert sess.start.date() != (sess.end - timedelta(minutes=1)).date()

    r = client.get("/devices/XD:16/sport_sessions", params={"startDate": (TODAY - timedelta(days=3)).isoformat(), "endDate": TODAY.isoformat()})
    data = r.json()["data"]
    assert len(data) == 1 and data[0]["crossDay"] is True


def test_session_gap_and_minimum_duration():
    with Session(engine) as s:
        did = _device(s, "XD:17")
        base = datetime(TODAY.year, TODAY.month, TODAY.day, 6, 0)
        _seed_exercise_minutes(s, did, base, 30)  # 06:00–06:29
        _seed_exercise_minutes(s, did, base + timedelta(minutes=32), 10)  # 2-min gap → merged
        _seed_exercise_minutes(s, did, base + timedelta(minutes=50), 5)  # too short → dropped

    boom_compute.process_sport_sessions(did)
    with Session(engine) as s:
        sessions = s.exec(
            select(SportSession)
            .where(SportSession.device_id == did)
            .order_by(col(SportSession.start))
        ).all()
        assert len(sessions) == 1
        assert sessions[0].minutes == 40  # merged run, short block dropped


# --- §1/§7: home and detail agree after midnight -------------------------------


def test_home_and_detail_pages_agree_after_midnight(monkeypatch):
    """The reported bug: after 00:00 the home page still had data while the
    detail pages (querying the new calendar day) rendered empty/zero trends.
    With load-day resolution both serve the still-open previous day, and the
    day's curves keep their post-midnight minutes."""
    frozen = datetime(TODAY.year, TODAY.month, TODAY.day, 0, 30)
    _freeze(
        monkeypatch,
        frozen,
        dayboundary,
        home_mod,
        staleness_mod,
        sleep_mod,
        energy_mod,
    )
    with Session(engine) as s:
        did = _device(s, "XD:18")
        s.add(
            DailySummary(
                device_id=did,
                summary_date=YESTERDAY,
                total_load=120.0,
                total_tss=30.0,
                status_score=70,
                sleep_quality=None,
                energy_start_e=0.9,
            )
        )
        for i, ts in enumerate(
            _minute_times(datetime(TODAY.year, TODAY.month, TODAY.day, 0, 10), 3)
        ):
            s.add(
                MinuteMetric(
                    device_id=did,
                    timestamp=ts,
                    night_date=YESTERDAY,  # post-midnight minutes stay in the open day (§1)
                    heart_rate=65,
                    total_load=110.0 + i,
                    load_delta=1.0,
                    tss_delta=0.0,
                    total_energy=80,
                    energy_pressure=20.0,
                )
            )
        s.commit()

    r_load = client.get("/devices/XD:18/load_status")
    assert r_load.status_code == 200
    load_data = r_load.json()["data"]
    assert load_data["asOf"] == YESTERDAY.isoformat(), "serves the open load day, not an empty calendar today"
    assert load_data["totalLoad"] == 120
    assert len(load_data["realtimeLoadData"]) == 3, "the post-midnight curve is intact"

    # The app asking for "today" (the new calendar day) gets the same day.
    r_today = client.get("/devices/XD:18/load_status", params={"date": TODAY.isoformat()})
    assert r_today.json()["data"]["asOf"] == YESTERDAY.isoformat()
    assert len(r_today.json()["data"]["realtimeLoadData"]) == 3

    # The intraday calendar chart for "today" is not empty either.
    r_cal = client.get(
        "/devices/XD:18/calendar_tables",
        params={"date": TODAY.isoformat(), "tab": "load"},
    )
    assert len(r_cal.json()["data"]) == 3

    # Home agrees with the detail page on the day and the load value (§7).
    r_go = client.get("/devices/XD:18/go")
    go_data = r_go.json()["data"]
    assert go_data["asOf"] == load_data["asOf"]
    assert go_data["healthStatus"]["load"] == load_data["totalLoad"]


# --- §3 endpoints: wake confirmation / backup hour / boundary view -------------


def test_wake_confirm_and_day_boundary_endpoints(monkeypatch):
    _freeze(monkeypatch, datetime(TODAY.year, TODAY.month, TODAY.day, 10, 0), wake_mod, dayboundary, staleness_mod)
    with Session(engine) as s:
        _device(s, "XD:19")

    wake_at = f"{TODAY.isoformat()} 06:30:00"
    r = client.post("/devices/XD:19/wake_confirm", json={"wakeTime": wake_at})
    assert r.status_code == 200 and r.json()["code"] == 0
    with Session(engine) as s:
        conf = s.exec(select(WakeConfirmation).where(WakeConfirmation.device_id == 1)).first()
        assert conf is not None
        assert conf.wake_time == datetime.strptime(wake_at, "%Y-%m-%d %H:%M:%S")

    r = client.get("/devices/XD:19/day_boundary")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["source"] == "manual"
    assert data["day"] == TODAY.isoformat()
    assert data["calendarDate"] == TODAY.isoformat()
    assert data["sleeping"] is False
    assert data["fallbackHour"] == 8

    r = client.post("/devices/XD:19/fallback_time", json={"hour": 18})
    assert r.status_code == 200 and r.json()["code"] == 0
    with Session(engine) as s:
        dev = s.exec(select(Device).where(Device.mac == "XD:19")).first()
        assert dev.fallback_wake_hour == 18


def test_energy_status_flags_incomplete_days():
    """§7: data-missing days are marked, never shown as a real 0."""
    with Session(engine) as s:
        did = _device(s, "XD:20")
        s.add(
            DailySummary(
                device_id=did,
                summary_date=TODAY - timedelta(days=1),
                energy_incomplete=True,
                energy_end_f=None,
                total_load=None,
            )
        )
        s.commit()
    r = client.get("/devices/XD:20/energy_status")
    data = r.json()["data"]
    assert data["energyIncomplete"] is True
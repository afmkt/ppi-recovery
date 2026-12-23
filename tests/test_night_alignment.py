"""Cross-API night alignment — sleep_status / recovery_status / recovery_structure
must describe ONE night: the night of the main settled ``Sleep`` record.

Regression for the live misalignment (device C7:2C:06:26:6E:79, 2026-12-23):
that population settles overnight records at ~10:00 with bed ~03:00–04:00, so
the sleep straddles the 08:00 ``night_key`` fold — the record keys to the wake
day while most of its windows fold to the previous day. The old code anchored
the score to the record but the chart to ``WindowMetric.night_date``, so the
card's chart rendered the wake day's daytime instead of the night it scored,
and ``sleep_status`` carried an older night's duration next to the target
day's quality/recovery.

The shape seeded here mirrors production: bed 03:00, wake/settle 10:00 on
night D (settle ≥ 08:00 → night key D), sleep windows 03:00–09:55 whose
``night_date`` folds 03:00–07:55 to D-1 and 08:00–09:55 to D, plus daytime
windows on D that must never reach the chart.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from newboom.api import app
from newboom.config import night_key
from newboom.database import engine
from newboom.model import DailySummary, Device, Sleep, WindowMetric

client = TestClient(app)  # bare client: no lifespan, so the worker loop never starts

NIGHT = date(2026, 12, 23)
BED = datetime(2026, 12, 23, 3, 0)  # bed 03:00
SETTLE = datetime(2026, 12, 23, 10, 0)  # wake == settle 10:00 (awake_time=0)
TOTAL_H = 7.0


def _seed_device(mac: str, **kw) -> int:
    with Session(engine) as s:
        d = Device(name="align", mac=mac, age=30, tz="08:00", **kw)
        s.add(d)
        s.commit()
        s.refresh(d)
        return int(d.id)


def _seed_record(device_id: int, **kw) -> None:
    defaults = {
        "timezone": "08:00",
        "time": SETTLE,
        "sleep_onset_time": int(TOTAL_H * 3600),  # bed = settle − 7h = 03:00
        "awake_time": 0,  # wake = settle = 10:00
        "light_sleep_period": int(TOTAL_H * 1800),
        "deep_sleep_period": int(TOTAL_H * 1800),
        "other_sleep_period": 0,
        "heart_rate_rest": 55,
    }
    defaults.update(kw)
    with Session(engine) as s:
        s.add(Sleep(device_id=device_id, **defaults))
        s.commit()


def _seed_windows(
    device_id: int, start: datetime, count: int, lf_hf: float, step_min: int = 1
) -> None:
    """``count`` windows from ``start`` at ``step_min``-minute steps, 5-min span,
    ``night_date`` folded the way the pipeline folds it (00:00–07:59 → previous
    date) — the chart must select by overlap, not by this key."""
    with Session(engine) as s:
        for i in range(count):
            ws = start + timedelta(minutes=step_min * i)
            s.add(
                WindowMetric(
                    device_id=device_id,
                    night_date=night_key(ws),
                    window_start=ws,
                    window_end=ws + timedelta(minutes=5),
                    window_mid_h=(ws - start).total_seconds() / 3600.0,
                    valid_ratio=1.0,
                    lf=1.0,
                    hf=1.0,
                    lf_hf=lf_hf,
                    hf_nu=0.4,
                    state=None,
                    is_sleep=True,
                    fresh=False,
                )
            )
        s.commit()


def _seed_aligned_night(mac: str) -> int:
    """The production shape: a straddling night + wake-day daytime windows."""
    did = _seed_device(mac)
    _seed_record(did)
    # Sleep windows 03:00 → 09:55 (416 windows, 1-min steps), all parasympathetic.
    _seed_windows(did, BED, 416, 1.0)
    # Wake-day daytime windows (10:05+), sympathetic — must never reach the chart.
    _seed_windows(did, datetime(2026, 12, 23, 10, 5), 6, 3.0, step_min=10)
    with Session(engine) as s:
        s.add(
            DailySummary(
                device_id=did,
                summary_date=NIGHT,
                sleep_quality=87,
                recovery_score=70,
                recovery_tsleep_h=TOTAL_H,
                recovery_sleep_percentage=50,
                recovery_sleep_duration_min=165,
            )
        )
        # An in-progress day's row (later summary_date, no night of its own):
        # the newer row must NOT hijack the default target.
        s.add(DailySummary(device_id=did, summary_date=NIGHT + timedelta(days=1)))
        s.commit()
    return did


def _get(mac: str, path: str, **params) -> dict:
    r = client.get(f"/devices/{mac}/{path}", params=params or None)
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    return body["data"]


# ---------------------------------------------------------------------------
# The two cards describe the same night
# ---------------------------------------------------------------------------


def test_both_cards_default_to_the_same_settled_night():
    _seed_aligned_night("NA:00:00:00:00:01")
    rec = _get("NA:00:00:00:00:01", "recovery_status")
    sleep = _get("NA:00:00:00:00:01", "sleep_status")

    # Same night anchor: the chart's date is the record's night key, and the
    # score's asOf is that night's own row (not the newer in-progress day).
    assert rec["structure"]["date"] == NIGHT.isoformat()

    # Duration alignment: sleep page ↔ recovery page, same record.
    assert sleep["sleepDuration"] == "7小时0分钟"
    assert rec["tsleepH"] == pytest.approx(TOTAL_H)

    # Bedtime off the same record.
    assert rec["sleepStart"] == "2026-12-23 03:00:00"

    # Quality is record-based (7h → clip(100×7/8) = 87), matching the duration.
    assert sleep["sleepQuality"] == 87
    assert sleep["totalSleep"] == 87

    # Recovery fields come from the same night's row.
    assert sleep["recoverySleepPercentage"] == 50
    assert sleep["recoverySleepDuration"] == "2小时45分"
    assert rec["score"] == 70


def test_chart_covers_the_sleep_interval_not_the_wake_day():
    _seed_aligned_night("NA:00:00:00:00:02")
    rec = _get("NA:00:00:00:00:02", "recovery_status")
    structure = rec["structure"]

    # The chart starts at the night's first sleep window (03:00) — the old
    # night_date-keyed chart started at the 08:00 fold and rendered daytime.
    tb = structure["timeBase"]
    assert tb["recordStart"] == "2026-12-23 03:00:00"
    # Last sleep window 09:55 + 5-min span → 10:00: 7h exactly.
    assert tb["durationMin"] == pytest.approx(420.0)

    # Every charted window is sleep-window: all parasympathetic (the daytime
    # sympathetic windows are excluded), none invalid.
    s = structure["summary"]
    assert s["validWindowCount"] == 416
    assert s["invalidWindowCount"] == 0
    assert s["statePct"]["parasympathetic"] == 100.0
    assert len(structure["curve"]) == 416
    # 416 windows × 1-min step, all parasympathetic.
    assert s["restorativeSleepMin"] == pytest.approx(416.0)


def test_standalone_structure_matches_the_card():
    _seed_aligned_night("NA:00:00:00:00:03")
    rec = _get("NA:00:00:00:00:03", "recovery_status")
    standalone = _get("NA:00:00:00:00:03", "recovery_structure")
    assert rec["structure"] == standalone
    assert standalone["date"] == NIGHT.isoformat()


# ---------------------------------------------------------------------------
# Explicit dates and unsettled nights
# ---------------------------------------------------------------------------


def test_explicit_date_selects_the_same_night_on_both_cards():
    _seed_aligned_night("NA:00:00:00:00:04")
    night_str = NIGHT.isoformat()
    rec = _get("NA:00:00:00:00:04", "recovery_status", date=night_str)
    sleep = _get("NA:00:00:00:00:04", "sleep_status", date=night_str)
    assert rec["structure"]["date"] == night_str
    assert sleep["sleepDuration"] == "7小时0分钟"
    assert rec["tsleepH"] == pytest.approx(TOTAL_H)


def test_gap_night_is_empty_not_carried():
    # A night with no settled record and no row: empty fields on both cards —
    # never an older night's numbers carried forward.
    _seed_aligned_night("NA:00:00:00:00:05")
    gap = (NIGHT + timedelta(days=2)).isoformat()
    rec = _get("NA:00:00:00:00:05", "recovery_status", date=gap)
    sleep = _get("NA:00:00:00:00:05", "sleep_status", date=gap)
    assert rec["score"] is None
    assert rec["structure"] is None
    assert rec["sleepStart"] is None
    assert rec["tsleepH"] is None
    assert sleep["sleepDuration"] == ""
    assert sleep["sleepQuality"] == 0
    assert sleep["recoverySleepDuration"] == ""


def test_degenerate_record_does_not_shadow_the_real_night():
    # Firmware 24h artifact (bed == wake, 24h total) on the same night key:
    # invalid records are excluded, so duration/quality come from the real
    # 8h record — not "24小时0分钟".
    did = _seed_device("NA:00:00:00:00:06")
    _seed_record(
        did,
        time=datetime(2026, 12, 23, 9, 0),  # settles 09:00 → night key 12-23
        sleep_onset_time=8 * 3600,  # bed 01:00
        light_sleep_period=4 * 3600,
        deep_sleep_period=4 * 3600,
    )
    _seed_record(
        did,
        time=datetime(2026, 12, 23, 11, 46),
        sleep_onset_time=11 * 3600 + 40 * 60,  # bed == wake == 00:06
        awake_time=11 * 3600 + 40 * 60,
        light_sleep_period=12 * 3600,
        deep_sleep_period=12 * 3600,
        other_sleep_period=0,
    )  # total 24h, degenerate
    sleep = _get("NA:00:00:00:00:06", "sleep_status")
    assert sleep["sleepDuration"] == "8小时0分钟"
    assert sleep["sleepQuality"] == 100
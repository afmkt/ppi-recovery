"""Dynamic load-day boundary engine — docs/cross-day-update.docx.

The product rule this module implements
---------------------------------------
* **Midnight only rolls the calendar label** (§1): load accumulated before 00:00
  keeps accumulating into the same day until the day's boundary passes.
* **The boundary is the user's real wake-up time** (§2): a load day runs
  ``[wake_D, wake_{D+1})`` where ``wake`` is the final wake-up of that night's
  *main* sleep. Still asleep at the fallback hour → keep waiting. Night wakings
  and naps never reset (only main sleeps do).
* **08:00 is the fallback** (§3): when the wake time is unknown (all-nighter,
  device off/disconnected, sleep detection failed, several unrecognized days in
  a row) the day re-accumulates at the fallback hour — per-device configurable
  for long-term night-shift users (``Device.fallback_wake_hour``). A manual wake
  confirmation (``WakeConfirmation``) stands in until real data arrives; when an
  accurate ``Sleep`` record for the same night settles later, the record wins
  and the affected minutes are re-keyed (see ``boom_compute.rekey_minutes``).
* Sleep is attributed to its **final wake-up date** (§5): ``Sleep.night_date``
  and the load-day label of the night it opens are both that date.

Resolution algorithm (``resolve_boundary``)
-------------------------------------------
For a moment *t*:

1. ``W`` = newest settled **main** ``Sleep`` wake (``total >= MAIN_SLEEP_MIN_SECONDS``)
   with ``wake <= t``; ``M`` = newest manual confirmation with ``wake_time <= t``.
   The effective wake is ``W`` when a record exists for the night (real data wins,
   §3), else the newer of the two.
2. ``F`` = the fallback boundary: ``fallback_hour`` of ``t``'s day, or of the
   previous day when ``t`` is still before the fallback hour.
3. No wake known → the day is the fallback day.
4. ``F <= W`` or ``F`` is on ``W``'s date → ``W`` wins (the fallback hour of the
   wake's own morning must never fire — the night is not over yet).
5. ``F`` is newer (a night passed unresolved) → keep ``W`` while the user is
   *still asleep* (most recent PPI within ``STILL_ASLEEP_RECENCY_S`` reports a
   sleep activity state, capped by ``STILL_ASLEEP_MAX_WAIT_H`` so multi-day
   unrecognized streaks still reset daily at the fallback hour, §3); otherwise
   ``F`` fires.

Everything is stateless: the boundary for any moment is a pure function of the
stored records + PPI at call time, so minutes keyed provisionally under the
fallback are simply re-resolved (and re-keyed) once the real record lands.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlmodel import Session, col, select

from newboom.config import (
    MAIN_SLEEP_MIN_SECONDS,
    NIGHT_START_HOUR,
    STILL_ASLEEP_MAX_WAIT_H,
    STILL_ASLEEP_RECENCY_S,
)
from newboom.model import (
    Device,
    PPI,
    Progress,
    Sleep,
    Task,
    WakeConfirmation,
)

logger = logging.getLogger("newboom.dayboundary")

__all__ = [
    "DayBoundary",
    "fallback_hour",
    "is_settled",
    "is_main_sleep",
    "latest_main_wake",
    "latest_manual_wake",
    "still_asleep",
    "resolve_boundary",
    "resolve_load_day",
    "resolve_request_day",
    "boundaries_over",
    "day_at",
    "day_start",
    "main_record_for_day",
    "pending_rekey_wakes",
    "get_rekey_watermark",
    "set_rekey_watermark",
    "request_rekey",
]


@dataclass(frozen=True)
class DayBoundary:
    """The load-day boundary in effect at some moment.

    * ``day``    — the load-day label (== the wake's date for wake/manual
      sources; the fallback day otherwise). At midnight this label does *not*
      change while the boundary has not passed (§1): the day keeps its identity.
    * ``start``  — the boundary moment the day started (wake / confirmation /
      fallback hour). Load re-accumulates from here (§2).
    * ``source`` — ``"wake"`` (settled main Sleep record), ``"manual"``
      (user-confirmed wake), or ``"fallback"`` (08:00-style backup, §3).
    * ``wake``   — the wake moment behind the boundary (``None`` for fallback).
    """

    day: date
    start: datetime
    source: str
    wake: datetime | None = None


# --- record helpers ----------------------------------------------------------


def fallback_hour(device: Device | None) -> int:
    """The device's fallback boundary hour (§3): the user-set backup time for
    night-shift users, else the global default (08:00)."""
    if device is not None and device.fallback_wake_hour is not None:
        return int(device.fallback_wake_hour) % 24
    return NIGHT_START_HOUR


def _wake(rec: Sleep) -> datetime:
    return rec.time - timedelta(seconds=rec.awake_time)


def is_settled(rec: Sleep) -> bool:
    """A record that settled into a valid interval with actual sleep (the
    firmware 24h artifact — ``wake <= bed`` — and zero-total rows are not)."""
    bed = rec.time - timedelta(seconds=rec.sleep_onset_time)
    wake = _wake(rec)
    return wake > bed and rec.total_sleep_seconds > 0


def is_main_sleep(rec: Sleep) -> bool:
    """A *main* sleep: settled and at least ``MAIN_SLEEP_MIN_SECONDS``. Only
    main sleeps open a new load day (§2); shorter settled records are naps (§5)
    and never reset."""
    return is_settled(rec) and rec.total_sleep_seconds >= MAIN_SLEEP_MIN_SECONDS


def _all_sleeps(session: Session, device_id: int) -> list[Sleep]:
    """All of a device's Sleep rows, oldest settle first. Rows are few (one per
    settled night), so Python-side filtering matches the ``nights``/recovery
    pattern and avoids SQL gymnastics for derived wake/bed columns."""
    return list(
        session.exec(
            select(Sleep)
            .where(Sleep.device_id == device_id)
            .order_by(col(Sleep.time).asc())
        ).all()
    )


def latest_main_wake(session: Session, device_id: int, t: datetime) -> Sleep | None:
    """The newest settled **main** Sleep record whose wake is at or before *t*
    (by wake moment, not settle moment). ``None`` when no main sleep has ended
    by *t* — the all-nighter / device-off / unrecognized case (§3)."""
    best: Sleep | None = None
    best_wake: datetime | None = None
    for r in _all_sleeps(session, device_id):
        if not is_main_sleep(r):
            continue
        w = _wake(r)
        if w <= t and (best_wake is None or w > best_wake):
            best, best_wake = r, w
    return best


def latest_manual_wake(
    session: Session, device_id: int, t: datetime
) -> WakeConfirmation | None:
    """The newest manual wake confirmation at or before *t*."""
    rows = session.exec(
        select(WakeConfirmation)
        .where(WakeConfirmation.device_id == device_id)
        .where(col(WakeConfirmation.wake_time) <= t)
        .order_by(col(WakeConfirmation.wake_time).desc())
    ).all()
    return rows[0] if rows else None


def still_asleep(session: Session, device_id: int, t: datetime) -> bool:
    """True when the most recent PPI at or before *t* is fresh (within
    ``STILL_ASLEEP_RECENCY_S``) and reports a sleep activity state — the
    "still asleep at the fallback hour, keep waiting" signal (§2). No/stale PPI
    (device off, disconnected) means unknown → False, so the fallback fires (§3).
    """
    row = session.exec(
        select(PPI)
        .where(PPI.device_id == device_id)
        .where(col(PPI.time) <= t)
        .order_by(col(PPI.time).desc())
        .limit(1)
    ).first()
    if row is None:
        return False
    if (t - row.time).total_seconds() > STILL_ASLEEP_RECENCY_S:
        return False
    return bool(row.activity.is_sleep)


# --- resolution --------------------------------------------------------------


def resolve_boundary(
    session: Session, device: Device | None, t: datetime, device_id: int | None = None
) -> DayBoundary:
    """The load-day boundary in effect at moment *t* (module docstring above)."""
    if device_id is None:
        device_id = device.id if device is not None else -1

    rec = latest_main_wake(session, device_id, t)
    man = latest_manual_wake(session, device_id, t)

    wake: datetime | None = None
    source = "fallback"
    if rec is not None and man is not None:
        rw, mw = _wake(rec), man.wake_time
        if rw.date() == mw.date():
            # Same night: the accurate record wins over the manual guess (§3).
            wake, source = rw, "wake"
        elif mw > rw:
            wake, source = mw, "manual"
        else:
            wake, source = rw, "wake"
    elif rec is not None:
        wake, source = _wake(rec), "wake"
    elif man is not None:
        wake, source = man.wake_time, "manual"

    fh = fallback_hour(device)
    fb_day = t.date() if t.hour >= fh else t.date() - timedelta(days=1)
    fallback = datetime(fb_day.year, fb_day.month, fb_day.day, fh)

    if wake is None:
        return DayBoundary(day=fallback.date(), start=fallback, source="fallback")

    # ``F`` on the wake's own date must not fire: waking at 05:00 means the
    # 08:00 of that same morning is inside the new day, not its end.
    if fallback <= wake or fallback.date() <= wake.date():
        return DayBoundary(day=wake.date(), start=wake, source=source, wake=wake)

    # A night after this wake passed without settling: keep waiting while the
    # user is verifiably still asleep (§2), capped so unrecognized-sleep streaks
    # still re-accumulate daily at the fallback hour (§3).
    if still_asleep(session, device_id, t) and (t - wake) <= timedelta(
        hours=STILL_ASLEEP_MAX_WAIT_H
    ):
        return DayBoundary(day=wake.date(), start=wake, source=source, wake=wake)

    return DayBoundary(day=fallback.date(), start=fallback, source="fallback")


def resolve_load_day(session: Session, device: Device | None, t: datetime) -> DayBoundary:
    """Alias of :func:`resolve_boundary` for read surfaces: the load day a
    moment belongs to (its ``day``/``start``/``source``)."""
    return resolve_boundary(session, device, t)


def resolve_request_day(
    session: Session,
    device: Device | None,
    date_str: str | None,
    now: datetime | None = None,
) -> date:
    """Resolve an endpoint's ``date=`` parameter to the load day it should serve.

    * No ``date`` → the **current load day** (cross-day doc §1/§2): at 00:30,
      while the user is still in the previous night's cycle, that is yesterday —
      the calendar label rolled over, the data day did not. This is what keeps
      the home page and the detail pages on the same day after midnight (doc §7
      「首页与详情页的数据必须保持一致」) instead of the detail pages flipping to
      an empty calendar-today bucket.
    * ``date`` == the calendar today while the current load day is earlier (the
      pre-wake window) → the current load day: an app asking for "today" at
      00:30 means the day it is living in, whose data still lives under the
      previous load-day label. ``asOf`` on the payload reports the real day.
    * Any other explicit date → that date, unchanged (history browsing).
    """
    now = now or datetime.now()
    current = resolve_load_day(session, device, now)
    if date_str is None:
        return current.day
    parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
    if parsed == now.date() and current.day < now.date():
        return current.day
    return parsed


def boundaries_over(
    session: Session, device: Device | None, t0: datetime, t1: datetime
) -> list[tuple[datetime, DayBoundary]]:
    """Piecewise boundary segments covering ``[t0, t1]``.

    Returns ``(segment_start, boundary)`` sorted ascending; a moment *m* belongs
    to the last segment with ``segment_start <= m`` (see :func:`day_at`). The
    segment starts are *t0* plus every event inside ``(t0, t1]`` that can move
    the boundary: the daily fallback hours and main-sleep/manual wakes. Each
    event is re-resolved with the same :func:`resolve_boundary` logic (including
    the still-asleep wait), so batching a day of PPI costs a handful of
    resolutions, not one per second.
    """
    device_id = device.id if device is not None else -1
    segs: list[tuple[datetime, DayBoundary]] = [
        (t0, resolve_boundary(session, device, t0, device_id))
    ]
    if t1 <= t0:
        return segs

    fh = fallback_hour(device)
    events: set[datetime] = set()
    # Daily fallback hours inside (t0, t1].
    day = t0.date()
    while True:
        fb = datetime(day.year, day.month, day.day, fh)
        if fb > t1:
            break
        if fb > t0:
            events.add(fb)
        day += timedelta(days=1)
    # Main wakes inside (t0, t1]: settle >= wake, so scan settles from t0 on
    # (a 24h settle lag covers any realistic awake_time) and filter by wake.
    for r in _all_sleeps(session, device_id):
        if not is_main_sleep(r):
            continue
        w = _wake(r)
        if t0 < w <= t1:
            events.add(w)
    for man in session.exec(
        select(WakeConfirmation)
        .where(WakeConfirmation.device_id == device_id)
        .where(col(WakeConfirmation.wake_time) > t0)
        .where(col(WakeConfirmation.wake_time) <= t1)
    ).all():
        events.add(man.wake_time)

    for e in sorted(events):
        segs.append((e, resolve_boundary(session, device, e, device_id)))
    return segs


def day_at(segments: list[tuple[datetime, DayBoundary]], m: datetime) -> date:
    """The load day a moment *m* belongs to, given :func:`boundaries_over`
    segments (last segment with ``start <= m`` wins)."""
    day = segments[0][1].day
    for start, boundary in segments:
        if m >= start:
            day = boundary.day
        else:
            break
    return day


def day_start(session: Session, device: Device | None, day: date) -> datetime:
    """The start moment of load day *day*, for day-range queries.

    The newest main/manual wake dated *day* when one exists (real data wins),
    else the day's fallback hour. Pathological double-main-sleep days (two main
    wakes on one date) take the newest — the summary-window approximation only.
    """
    device_id = device.id if device is not None else -1
    fh = fallback_hour(device)
    day_end = datetime(day.year, day.month, day.day) + timedelta(days=1)
    best_wake: datetime | None = None
    best_manual: datetime | None = None
    for r in _all_sleeps(session, device_id):
        if not is_main_sleep(r):
            continue
        w = _wake(r)
        if w.date() == day and w < day_end and (best_wake is None or w > best_wake):
            best_wake = w
    man = session.exec(
        select(WakeConfirmation)
        .where(WakeConfirmation.device_id == device_id)
        .where(col(WakeConfirmation.wake_time) >= datetime(day.year, day.month, day.day))
        .where(col(WakeConfirmation.wake_time) < day_end)
        .order_by(col(WakeConfirmation.wake_time).desc())
    ).first()
    if man is not None:
        best_manual = man.wake_time
    if best_wake is not None:
        return best_wake
    if best_manual is not None:
        return best_manual
    return datetime(day.year, day.month, day.day, fh)


def main_record_for_day(session: Session, device_id: int, day: date) -> Sleep | None:
    """The night's main ``Sleep`` record attributed to *day* — the newest
    settled main record whose **wake** falls on *day* (§5 attribution). ``None``
    when the day's night never settled (all-nighter / device off / failed
    detection)."""
    best: Sleep | None = None
    best_wake: datetime | None = None
    for r in _all_sleeps(session, device_id):
        if not is_main_sleep(r):
            continue
        w = _wake(r)
        if w.date() == day and (best_wake is None or w > best_wake):
            best, best_wake = r, w
    return best


# --- re-key watermark (worker stage trigger) ---------------------------------


def get_rekey_watermark(session: Session, device_id: int) -> datetime | None:
    """The newest wake/confirmation whose affected minutes were already re-keyed."""
    row = session.exec(
        select(Progress)
        .where(Progress.device_id == device_id)
        .where(Progress.task == Task.REKEY)
    ).first()
    return row.end_time if row else None


def set_rekey_watermark(session: Session, device_id: int, ts: datetime) -> None:
    row = session.exec(
        select(Progress)
        .where(Progress.device_id == device_id)
        .where(Progress.task == Task.REKEY)
    ).first()
    if row is None:
        row = Progress(device_id=device_id, task=Task.REKEY)
    row.end_time = ts
    session.add(row)
    session.commit()


def request_rekey(session: Session, device_id: int) -> None:
    """Force the re-key stage to run on its next pass (a Sleep record changed or
    a wake was confirmed): rewind the watermark so every wake newer than the
    last processed one is picked up again. Idempotent."""
    row = session.exec(
        select(Progress)
        .where(Progress.device_id == device_id)
        .where(Progress.task == Task.REKEY)
    ).first()
    if row is not None:
        row.end_time = None
        session.add(row)
        session.commit()


def pending_rekey_wakes(session: Session, device_id: int) -> list[datetime]:
    """Wake moments (settled main records + manual confirmations) newer than the
    re-key watermark, ascending. Empty → nothing to re-key."""
    watermark = get_rekey_watermark(session, device_id)
    wakes: list[datetime] = []
    for r in _all_sleeps(session, device_id):
        if not is_main_sleep(r):
            continue
        w = _wake(r)
        if watermark is None or w > watermark:
            wakes.append(w)
    for man in session.exec(
        select(WakeConfirmation).where(WakeConfirmation.device_id == device_id)
    ).all():
        if watermark is None or man.wake_time > watermark:
            wakes.append(man.wake_time)
    return sorted(set(wakes))
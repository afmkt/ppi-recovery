"""Night resolution — anchor nights to their ``Sleep`` record.

A night is the sleep session one ``Sleep`` record describes:

* bedtime = ``time − sleep_onset_time``
* wake    = ``time − awake_time``
* total   = ``light + deep + other`` sleep seconds
* key     = ``Sleep.night_date`` — the **final wake-up date** (cross-day doc
  §5: 「睡眠数据归属于最终起床的日期」). Attribution is independent of the
  08:00 fallback hour: the night keyed to *D* is the sleep that waked on *D*,
  which is also the night whose wake opens load day *D* (§2). The recovery
  stage writes ``DailySummary`` rows under the same key, and the ``date``
  parameter of the sleep/recovery APIs selects on it.

Why the record is the anchor
----------------------------
``WindowMetric.night_date`` folds every window's own timestamp through 08:00,
so a night whose sleep straddles that fold (bedtime before 08:00, wake after
— the norm for this device population, which settles overnight records at
~10:00) splits across two buckets while its ``Sleep`` record stays whole.
Keying the sleep/recovery fields to the record — and selecting windows by
overlap with ``[bed, wake]`` (see :func:`night_windows`) — keeps every field of
``sleep_status``, ``recovery_status`` and ``recovery_structure`` on one and the
same period (live regression: device C7:2C:06:6E:79's chart rendered the wake
day's daytime instead of the night the card was scoring).

Candidate matching scans a wide settle window (``[N 00:00, N+2 00:00)`` —
wake <= settle, so a night keyed to *N* can only settle in that span) and
re-keys by wake date in Python; the *key* is the wake date, not the settle
moment or the 08:00 fold.

Validity
--------
Records with ``wake <= bed`` (firmware 24 h artifacts) or zero total sleep
are not a settled night: they are excluded from selection so an artifact can
neither shadow a real night nor inflate the trailing 7-night windows.

Naps (§5)
---------
A settled record below ``MAIN_SLEEP_MIN_SECONDS`` is a nap/补觉: it never keys
a night and never opens a load day, and it is surfaced separately by
:func:`nap_records` — but it must not shadow the night's main sleep either.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlmodel import Session, col, select

from newboom.config import MAIN_SLEEP_MIN_SECONDS
from newboom.model import DailySummary, Sleep, WindowMetric


def record_bounds(rec: Sleep) -> tuple[datetime, datetime] | None:
    """``(bed, wake)`` of a ``Sleep`` record; ``None`` when degenerate.

    ``Sleep.time`` is the settle moment (lands at wake-up); the record's own
    offsets give the interval: bed = ``time − sleep_onset_time``, wake =
    ``time − awake_time`` (boom §3.2). ``wake <= bed`` means the firmware
    artifact (24 h totals with bed == wake) — not a night.
    """
    bed = rec.time - timedelta(seconds=rec.sleep_onset_time)
    wake = rec.time - timedelta(seconds=rec.awake_time)
    if wake <= bed:
        return None
    return bed, wake


def is_settled(rec: Sleep) -> bool:
    """A record that can anchor a night: valid interval + actual sleep."""
    return record_bounds(rec) is not None and rec.total_sleep_seconds > 0


def is_nap(rec: Sleep) -> bool:
    """A settled record too short to be a main sleep (午睡/补觉, cross-day doc
    §5): never keys a night, never resets the load day."""
    return is_settled(rec) and rec.total_sleep_seconds < MAIN_SLEEP_MIN_SECONDS


def _settle_window(night: date) -> tuple[datetime, datetime]:
    """Candidate window of night *night*: ``[night 00:00, night+2 00:00)``.

    ``Sleep.night_date`` is a property (the **wake date**), not a column, and
    wake <= settle, so a night keyed to *N* can only settle within 48 h after
    *N* 00:00. Candidates are matched on the wide window and re-keyed by
    ``night_date`` in Python (the same pattern the recovery stage uses) — the
    old settle-anchored ``[N 08:00, N+1 08:00)`` window would strand records
    that settle before 08:00 but wake on *N*.
    """
    start = datetime(night.year, night.month, night.day)
    return start, start + timedelta(days=2)


def night_record(session: Session, device_id: int, night: date) -> Sleep | None:
    """The night's main ``Sleep`` record — the longest total sleep among the
    settled records keyed to *night* (a daytime nap folded into the same key
    must not shadow the overnight). ``None`` when the night has no settled
    record.
    """
    start, end = _settle_window(night)
    rows = session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .where(col(Sleep.time) >= start)
        .where(col(Sleep.time) < end)
    ).all()
    best: Sleep | None = None
    for r in rows:
        if r.night_date != night or not is_settled(r):
            continue
        if best is None or r.total_sleep_seconds > best.total_sleep_seconds:
            best = r
    return best


def latest_settled_record(session: Session, device_id: int) -> Sleep | None:
    """The most recent settled **main** ``Sleep`` record by wake moment.

    Prefers a main sleep (``total >= MAIN_SLEEP_MIN_SECONDS``) so a late-settled
    nap never becomes the default target of the sleep/recovery cards (cross-day
    doc §5: the night report is the main sleep; naps are separate). Falls back
    to the most recent settled record of any length when the device has no main
    sleep at all (legacy devices / short-sleep populations).
    """
    rows = session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .order_by(col(Sleep.time).desc())
    ).all()
    fallback: Sleep | None = None
    for r in rows:
        if not is_settled(r):
            continue
        if r.total_sleep_seconds >= MAIN_SLEEP_MIN_SECONDS:
            return r
        if fallback is None:
            fallback = r
    return fallback


def night_records(
    session: Session, device_id: int, start: date, end: date
) -> dict[date, Sleep]:
    """One main settled record per night keyed in ``[start, end]``.

    Settle-window matching as :func:`night_record` (wide ``[start 00:00,
    end+2d 00:00)`` candidate span, re-keyed by wake date), longest total sleep
    per night, degenerate / zero-total records excluded. Nights without a
    settled record are absent.
    """
    start_dt = _settle_window(start)[0]
    end_dt = _settle_window(end)[1]
    rows = session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .where(col(Sleep.time) >= start_dt)
        .where(col(Sleep.time) < end_dt)
        .order_by(col(Sleep.time).asc())
    ).all()
    by_night: dict[date, Sleep] = {}
    for r in rows:
        night = r.night_date
        if not (start <= night <= end) or not is_settled(r):
            continue
        cur = by_night.get(night)
        if cur is None or r.total_sleep_seconds > cur.total_sleep_seconds:
            by_night[night] = r
    return by_night


def nap_records(
    session: Session, device_id: int, start: date, end: date
) -> list[Sleep]:
    """Settled nap/补觉 records (cross-day doc §5) whose settle moment falls in
    the wide candidate windows and whose wake is dated in ``[start, end]``,
    chronological. A nap is a settled record below ``MAIN_SLEEP_MIN_SECONDS``;
    main-sleep records (however short a night's main sleep was) are excluded —
    they belong to the night report, not the nap list."""
    start_dt, _ = _settle_window(start)
    _, end_dt = _settle_window(end)
    rows = session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .where(col(Sleep.time) >= start_dt)
        .where(col(Sleep.time) < end_dt)
        .order_by(col(Sleep.time).asc())
    ).all()
    out: list[Sleep] = []
    for r in rows:
        if not is_nap(r):
            continue
        if start <= r.night_date <= end:
            out.append(r)
    return out


def night_windows(
    session: Session, device_id: int, rec: Sleep
) -> list[WindowMetric]:
    """The night's ``WindowMetric`` rows selected by **overlap with the record's
    ``[bed, wake]`` interval** — the same selection rule the recovery scoring
    uses (``boom_recovery``), never by ``night_date`` bucket: the 08:00 fold
    splits a straddling night's windows across two dates, and a curve keyed by
    the bucket renders half the night (or the wrong day). Chronological order."""
    bounds = record_bounds(rec)
    if bounds is None:
        return []
    bed, wake = bounds
    return list(
        session.exec(
            select(WindowMetric)
            .where(WindowMetric.device_id == device_id)
            .where(col(WindowMetric.window_start) < wake)
            .where(col(WindowMetric.window_end) > bed)
            .order_by(col(WindowMetric.window_start).asc())
        ).all()
    )


@dataclass(frozen=True)
class ResolvedNight:
    """The single night a card response describes.

    * ``night``   — the night key (``None`` only when the device has neither
      a settled record nor a summary row)
    * ``rec``     — the night's main settled ``Sleep`` record (``None`` when
      the night has not settled)
    * ``summary`` — the ``DailySummary`` row keyed to ``night``; when no
      settled record exists at all it falls back to the latest row, so legacy
      devices without sleep uploads keep surfacing their precomputed fields
    """

    night: date | None
    rec: Sleep | None
    summary: DailySummary | None


def resolve_target(
    session: Session, device_id: int, date_str: str | None
) -> ResolvedNight:
    """Resolve the night a ``date=`` (or default) request targets.

    With *date_str*: the night keyed to that date. Without: the latest
    settled night — the night of the most recent settled ``Sleep`` record —
    so both cards show the same last-completed night at any hour of the day
    (no 08:00 flip to an in-progress day, no carry-forward). Record-anchored
    fields use ``rec``; row-anchored fields use ``summary``; both always
    describe ``night``.
    """
    if date_str:
        night = datetime.strptime(date_str, "%Y-%m-%d").date()
        rec = night_record(session, device_id, night)
        summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(DailySummary.summary_date == night)
        ).first()
        return ResolvedNight(night=night, rec=rec, summary=summary)

    rec = latest_settled_record(session, device_id)
    if rec is not None:
        night = rec.night_date
        summary = session.exec(
            select(DailySummary)
            .where(DailySummary.device_id == device_id)
            .where(DailySummary.summary_date == night)
        ).first()
        return ResolvedNight(night=night, rec=rec, summary=summary)

    # No settled record at all: keep the legacy row-driven behaviour so
    # devices without sleep uploads still surface their precomputed fields.
    summary = session.exec(
        select(DailySummary)
        .where(DailySummary.device_id == device_id)
        .order_by(col(DailySummary.summary_date).desc())
    ).first()
    return ResolvedNight(
        night=summary.summary_date if summary else None,
        rec=None,
        summary=summary,
    )
"""Night resolution — anchor nights to their ``Sleep`` record.

A night is the sleep session one ``Sleep`` record describes:

* bedtime = ``time − sleep_onset_time``
* wake    = ``time − awake_time``
* total   = ``light + deep + other`` sleep seconds
* key     = ``Sleep.night_date`` (``night_key`` of the settle moment) — the
  same key the recovery stage writes ``DailySummary`` rows under and the
  ``date`` parameter of the sleep/recovery APIs selects on.

Why the record is the anchor
----------------------------
``WindowMetric.night_date`` folds every window's own timestamp through 08:00,
so a night whose sleep straddles that fold (bedtime before 08:00, wake after
— the norm for this device population, which settles overnight records at
~10:00) splits across two buckets while its ``Sleep`` record stays whole.
Keying the sleep/recovery fields to the record — and selecting windows by
overlap with ``[bed, wake]`` — keeps every field of ``sleep_status``,
``recovery_status`` and ``recovery_structure`` on one and the same period
(live regression: device C7:2C:06:26:6E:79's chart rendered the wake day's
daytime instead of the night the card was scoring).

Validity
--------
Records with ``wake <= bed`` (firmware 24 h artifacts) or zero total sleep
are not a settled night: they are excluded from selection so an artifact can
neither shadow a real night nor inflate the trailing 7-night windows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlmodel import Session, col, select

from newboom.config import NIGHT_START_HOUR
from newboom.model import DailySummary, Sleep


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


def _settle_window(night: date) -> tuple[datetime, datetime]:
    """Settle window of night *night*: ``[night 08:00, night+1 08:00)``.

    ``Sleep.night_date`` is a property, not a column, so nights are matched
    on the ``time`` column and re-keyed in Python — the same pattern the
    recovery stage uses (``boom_recovery._main_sleep_record``).
    """
    start = datetime(night.year, night.month, night.day, NIGHT_START_HOUR)
    return start, start + timedelta(days=1)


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
    """The most recent settled ``Sleep`` record by settle moment.

    ``Sleep`` rows are few (one per settled night per device), so the
    validity filter runs in Python after an indexed desc scan.
    """
    rows = session.exec(
        select(Sleep)
        .where(Sleep.device_id == device_id)
        .order_by(col(Sleep.time).desc())
    ).all()
    for r in rows:
        if is_settled(r):
            return r
    return None


def night_records(
    session: Session, device_id: int, start: date, end: date
) -> dict[date, Sleep]:
    """One main settled record per night keyed in ``[start, end]``.

    Settle-window matching as :func:`night_record` (``[start 08:00,
    end+1 08:00)``), longest total sleep per night, degenerate / zero-total
    records excluded. Nights without a settled record are absent.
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
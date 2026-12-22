"""Contract for the two new per-second PPI fields: ``steps`` and ``calorie``
(docs/new-interface-1.md §1).

Both are daily-cumulative device-raw values carried on every per-second row
(``calorie`` ×100: 42350 = 423.50 kcal; the backend takes the day's last
value). They are optional on the wire so an old-firmware payload still
validates; rows without them store NULL, never a misleading 0.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from sqlmodel import Session, select

from newboom.boom.upload import apply_ppi_upload, get_ppi
from newboom.database import engine
from newboom.model import PPI
from newboom.upload import PPIUploadRequest

_ADDR = "AA:BB:CC:DD:EE:01"
_TIME = "2026-01-02 03:00:00"


def _req(**row_kw) -> PPIUploadRequest:
    """One ppi upload with a single row; ``row_kw`` overrides/adds row fields."""
    row = {"time": _TIME, "hr": 70, "spo2": 960, "ppi": 900, "activity": 1}
    row.update(row_kw)
    return PPIUploadRequest(
        device="D", address=_ADDR, timezone="08:00", datas=[row]
    )


def test_upload_stores_steps_and_calorie():
    with Session(engine) as s:
        apply_ppi_upload(s, _req(steps=8312, calorie=42350))
        row = s.exec(select(PPI)).first()
        assert row is not None
        assert row.steps == 8312
        assert row.calorie == 42350


def test_upload_without_new_fields_stores_null():
    """Old-firmware payload (no steps/calorie keys) still validates; the
    columns stay NULL rather than a misleading 0."""
    with Session(engine) as s:
        apply_ppi_upload(s, _req())
        row = s.exec(select(PPI)).first()
        assert row is not None
        assert row.steps is None
        assert row.calorie is None


def test_reupload_same_second_overwrites_steps_and_calorie():
    """The (device_id, time) upsert conflict path refreshes the new fields."""
    with Session(engine) as s:
        apply_ppi_upload(s, _req(steps=100, calorie=500))
        apply_ppi_upload(s, _req(steps=8312, calorie=42350))
        rows = s.exec(select(PPI)).all()
        assert len(rows) == 1
        assert rows[0].steps == 8312
        assert rows[0].calorie == 42350


def test_get_ppi_returns_steps_and_calorie():
    with Session(engine) as s:
        apply_ppi_upload(s, _req(steps=8312, calorie=42350))
    with Session(engine) as s:
        resp = asyncio.run(
            get_ppi(
                start=datetime(2026, 1, 1),
                end=None,
                skip=0,
                limit=10,
                session=s,
            )
        )
    assert len(resp.data) == 1
    assert resp.data[0].steps == 8312
    assert resp.data[0].calorie == 42350
#!/usr/bin/env python3
"""Clear ``recovery_computed_at`` so the worker re-scores every settled night.

The recovery stage's staleness guard (``process_recovery_scores._stale``) only
recomputes a night when its ``Sleep.time`` or latest ``window_end`` moved past
``recovery_computed_at``. After deploying a fix to the recovery computation
itself (e.g. the 2026-12-18 night-boundary fix in ``boom_recovery.py``), the
existing nights stay "fresh" and keep their old — wrong — values. NULLing the
timestamp makes the next worker cycle treat every settled night as a candidate
and recompute them chronologically: the §6.3 sleep-debt chain replays in order
and the 28-night baselines are rebuilt from the fresh per-night values.

Safe to run while the worker is up — SQLite WAL lets the one short UPDATE
transaction run alongside the pipeline; a transient lock is retried by the
worker on its next cycle anyway. Idempotent.

Usage (inside the boom_api container, or anywhere ``DATABASE_URL`` resolves):

    python tools/backfill_recovery.py                 # all devices
    python tools/backfill_recovery.py --device-id 11 # one device
"""

from __future__ import annotations

import argparse

from sqlalchemy import text

from newboom.database import engine


def main() -> int:
    ap = argparse.ArgumentParser(
        description="NULL recovery_computed_at so the worker re-scores settled nights"
    )
    ap.add_argument(
        "--device-id", type=int, default=None, help="limit to one device id"
    )
    args = ap.parse_args()

    sql = "UPDATE dailysummary SET recovery_computed_at = NULL"
    params: dict = {}
    if args.device_id is not None:
        sql += " WHERE device_id = :device_id"
        params["device_id"] = args.device_id

    with engine.begin() as conn:
        n = conn.execute(text(sql), params).rowcount

    scope = f" for device {args.device_id}" if args.device_id is not None else ""
    print(
        f"cleared recovery_computed_at on {n} daily-summary row(s){scope}; "
        "the worker re-scores them on its next cycle"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
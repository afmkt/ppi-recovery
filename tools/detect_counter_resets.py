#!/usr/bin/env python3
"""Detect device-day rollovers in the PPI ``steps`` / ``calorie`` counters.

The daily-cumulative counters roll over at the firmware's own day boundary.
Verified on live data (2026-12-23, device C7:2C:06:26:6E:79): one sustained
reset per device-day at 08:00 device-local, none at midnight — i.e. the quota
day is UTC-keyed (tz=08:00 → local 08:00). This tool turns that hand-check
into a repeatable diagnostic: as the steps/calorie firmware rolls out, run it
periodically (e.g. daily cron) to confirm the boundary hour stays put, and to
catch a firmware change early — before it silently skews ``load_status``
steps/calories (which read the running max inside the night-keyed
[08:00, 08:00) device-day window).

Detection rule (per device):
  * aggregate the per-minute MAX of steps/calorie — counter-carrying (broadcast)
    seconds carry the running total, vital-history backfill seconds store 0/0
    (new-interface-1.md §3.1), so the minute max is the day's cumulative if any
    broadcast second landed in it, else 0;
  * a minute whose max drops below half the running maximum (both counters) is
    a *candidate*;
  * it is a true rollover only if the counter never visibly recovers: no minute
    within the next RECOVERY_WINDOW climbs back to half the pre-drop level.
    A broadcast gap does recover — sleep periods broadcast sparsely, but the
    held counter reappears on the next broadcast minute — while a rollover
    stays low (and then climbs from ~0) for the rest of the device-day.

Caveat: a device offline across its boundary looks like a rollover at the
first candidate after reconnect, and a rollover inside a fully broadcast-less
window is simply not reported (insufficient evidence) — treat reported hours
as hints and cluster them across devices/days.

Usage (inside the boom_api container, or anywhere ``DATABASE_URL`` resolves):

    python tools/detect_counter_resets.py                # all devices, 7 days
    python tools/detect_counter_resets.py --days 30
    python tools/detect_counter_resets.py --device-id 11
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import text

from newboom.database import engine

# A candidate rollover is confirmed only if the counter never climbs back to
# half its pre-drop level within this many observed minutes. Sleep periods
# broadcast sparsely but keep carrying the held total, so the window must span
# the gaps; a true rollover stays low for the rest of the device-day.
RECOVERY_WINDOW = 180
# A drop below this fraction of the running maximum is a candidate rollover.
DROP_FRACTION = 0.5


def _minute_series(conn, device_id: int, since: str) -> list[tuple[str, int, int]]:
    """Per-minute max (steps, calorie) over counter-bearing rows, chronological."""
    rows = conn.execute(
        text(
            """
            select strftime('%Y-%m-%d %H:%M', time) as minute,
                   max(steps) as ms, max(calorie) as mc
            from ppi
            where device_id = :device_id
              and (steps is not null or calorie is not null)
              and time >= :since
            group by strftime('%Y-%m-%d %H:%M', time)
            order by minute
            """
        ),
        {"device_id": device_id, "since": since},
    ).all()
    return [(r.minute, int(r.ms or 0), int(r.mc or 0)) for r in rows]


def _detect(
    series: list[tuple[str, int, int]],
) -> list[tuple[str, int, int, int, int]]:
    """True rollovers in a minute series: (minute, steps_before, steps_after,
    cal_before, cal_after).

    A candidate (both counters below half the running maximum) is confirmed
    only when the window after it shows *both*: no minute climbing back to
    half the pre-drop level (a broadcast gap re-carries the held total on the
    next broadcast minute), and at least one minute carrying a low non-zero
    counter (the climb from ~0 that follows a real rollover — an all-zero
    window is ambiguous: device silence looks the same and proves nothing).
    """
    resets = []
    run_s = run_c = 0
    i = 0
    n = len(series)
    while i < n:
        minute, s, c = series[i]
        run_s = max(run_s, s)
        run_c = max(run_c, c)
        if (
            run_s > 0
            and run_c > 0
            and s < DROP_FRACTION * run_s
            and c < DROP_FRACTION * run_c
        ):
            before_s, before_c, before_min = run_s, run_c, minute
            window = series[i + 1 : i + 1 + RECOVERY_WINDOW]
            recovered = any(
                vs >= DROP_FRACTION * before_s or vc >= DROP_FRACTION * before_c
                for _, vs, vc in window
            )
            climbed = any(vs > 0 or vc > 0 for _, vs, vc in window)
            if window and not recovered and climbed:
                resets.append((before_min, before_s, s, before_c, c))
                run_s = run_c = 0  # restart the running max after a rollover
                i += 1
                continue
        i += 1
    return resets


def main() -> int:
    ap = argparse.ArgumentParser(
        description="detect device-day rollovers in the PPI steps/calorie counters"
    )
    ap.add_argument("--device-id", type=int, default=None, help="limit to one device id")
    ap.add_argument(
        "--days", type=int, default=7, help="look-back window in days (default 7)"
    )
    args = ap.parse_args()

    since = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d %H:%M:%S")
    with engine.connect() as conn:
        if args.device_id is not None:
            device_ids = [args.device_id]
        else:
            device_ids = [
                r[0]
                for r in conn.execute(
                    text(
                        "select distinct device_id from ppi "
                        "where steps is not null or calorie is not null"
                    )
                ).all()
            ]
        total_resets = 0
        for device_id in device_ids:
            mac = conn.execute(
                text("select mac from device where id = :i"), {"i": device_id}
            ).scalar()
            series = _minute_series(conn, device_id, since)
            if not series:
                print(f"device {device_id} ({mac}): no counter rows since {since[:10]}")
                continue
            resets = _detect(series)
            total_resets += len(resets)
            hours = Counter(r[0][11:13] for r in resets)
            print(
                f"device {device_id} ({mac}): {len(series)} counter-minutes "
                f"{series[0][0]} → {series[-1][0]}, {len(resets)} reset(s)"
            )
            for minute, s0, s1, c0, c1 in resets:
                print(f"  rollover {minute}: steps {s0} → {s1}, calorie {c0} → {c1}")
            if resets:
                clustered = ", ".join(f"{h}:00 ×{n}" for h, n in sorted(hours.items()))
                print(f"  boundary hours: {clustered}")
    print(f"total resets: {total_resets}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
from __future__ import annotations

import errno
import glob
import logging
import os
import random
import shutil
import time

from dotenv import load_dotenv
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, SQLModel, create_engine

logger = logging.getLogger("newboom.database")

load_dotenv()
sqlite_url = os.getenv("DATABASE_URL", "sqlite:///data/newboom.db")


# One shared engine. It is used by both the async event-loop thread (FastAPI
# request sessions via get_session) and the off-loop worker thread
# (asyncio.to_thread), so the pool's connections must be allowed to cross thread
# boundaries (check_same_thread=False). The per-connection busy-wait lives in the
# connect listener below (PRAGMA busy_timeout) — the only thing connect_args still
# needs is check_same_thread, which the listener cannot set.
engine = create_engine(sqlite_url, connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def _configure_sqlite(dbapi_connection, _record):
    """Put every new connection into WAL mode at a crash-safe sync level.

    WAL (write-ahead logging) is the fix for the worker/API contention: a writer
    runs alongside readers and, crucially, a reader never blocks a writer. WAL is
    a persistent property of the .db file, so one connection setting it is enough,
    but the connect listener guarantees it on every new connection regardless of
    which one touches the database first. synchronous=FULL fsyncs after every
    commit — the strongest crash-safety level, chosen after the 2026-11-07 ppi
    auto-index corruption: the file lives on a macOS Docker bind mount whose
    virtualized FS makes the NORMAL tradeoff unsafe here. FULL costs write
    throughput; do not use NORMAL in rollback-journal mode, where it risks
    corruption on power loss. Requires the file to live on a local,
    mmap-capable filesystem (not NFS/SMB).
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=FULL")  # max crash safety
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


# --- Concurrency retry -------------------------------------------------------
#
# WAL plus the connect_args busy-timeout above are the first line of defence
# against the worker and the API contending for SQLite's single writer lock. A
# transient lock that outlives the busy-wait surfaces as OperationalError
# ("database is locked"/"database is busy"); the helpers below retry such a unit.
# A retry is safe only because a SQLite commit is atomic: a failed attempt wrote
# nothing, so re-running an idempotent unit (upserts, watermark-guarded stages,
# idempotent file writes) neither duplicates nor loses data.


def is_transient_lock(exc: BaseException) -> bool:
    """True for a transient SQLite contention error worth retrying.

    Only the busy-handler timing out under concurrent writers is retried. Other
    OperationalErrors — "no such table", "database is corrupt", constraint
    violations — are permanent and must propagate, not be retried.
    """
    if not isinstance(exc, OperationalError):
        return False
    msg = " ".join(str(a).lower() for a in getattr(exc, "args", ()))
    return "locked" in msg or "busy" in msg


def retry(work, *, attempts: int = 5, base_delay: float = 0.05, max_delay: float = 1.0):
    """Run the re-runnable ``work()`` callback, retrying on a transient SQLite
    lock/timeout with exponential backoff + jitter.

    ``work`` must be idempotent (see the module note): re-running it after a
    failed commit is safe. Returns ``work``'s value; re-raises the final error
    or any non-transient error. Use this for callbacks that open their own
    Session(s); for a caller-supplied session use :func:`run_write`.
    """
    delay = base_delay
    for attempt in range(attempts):
        try:
            return work()
        except OperationalError as exc:
            if is_transient_lock(exc) and attempt < attempts - 1:
                time.sleep(min(random.uniform(0, delay), max_delay))
                delay = min(delay * 2, max_delay)
                continue
            raise


def run_write(
    session: Session,
    work,
    *,
    attempts: int = 5,
    base_delay: float = 0.05,
    max_delay: float = 1.0,
):
    """Run ``work(session)`` — which performs its own add/execute/commit — and
    retry the whole unit on a transient SQLite lock/timeout.

    ``work`` must be re-runnable (idempotent inserts, idempotent side effects);
    a failed SQLite commit wrote nothing, so a retry neither duplicates nor loses
    data. The supplied ``session`` is rolled back between attempts. Returns
    ``work``'s value.
    """

    def _unit():
        try:
            return work(session)
        except OperationalError:
            session.rollback()
            raise

    return retry(_unit, attempts=attempts, base_delay=base_delay, max_delay=max_delay)


# --- Startup integrity gate --------------------------------------------------
#
# A corrupted database (the 2026-11-07 ppi auto-index damage) starts the server
# fine but fails every query. Catch it on boot: verify the file, and if corrupt
# replace it with the newest good backup, then re-verify. This runs at the very
# start of create_db_and_tables(), before any query or worker cycle and before
# the server accepts traffic.
#
# Env:
#   DB_INTEGRITY_CHECK   0/false/off disables the gate (default on).
#   INTEGRITY_CHECK_MODE  quick (default, ~0.2s, catches page/btree damage) or
#                        full (~1s, also verifies row content / foreign keys).
#   BACKUP_DIR           where good backups live (default: <db_dir>/backups).
#
# A corrupt db with no valid backup is fatal: the gate raises so the app refuses
# to serve bad data instead of silently failing on the first query.
#
# A FULL disk is not corruption: the check itself can't run when the volume has
# no space (WAL/shm sidecars, temp files), and restoring a backup would write to
# the same full disk. That case raises DiskFullError instead of taking the
# backup path — see _is_disk_full below.

class DiskFullError(RuntimeError):
    """The volume holding the db is full — distinct from "the db is corrupt".

    Raised by the integrity gate when a check fails on ENOSPC / SQLITE_FULL.
    Restoring a backup cannot help (the restore writes to the same full
    volume), so the gate aborts with this instead of the corrupt-db message.
    """


def _is_disk_full(exc: BaseException) -> bool:
    """True iff *exc* signals a full volume, not database damage.

    Matches the OS-level ENOSPC errno and SQLite's SQLITE_FULL message. A
    genuine I/O error ("disk I/O error") is deliberately NOT matched: it can
    mean real device/file damage, which belongs on the corrupt path.
    """
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return True
    msg = str(exc).lower()
    return "no space left on device" in msg or "database or disk is full" in msg


def _integrity_ok(db_path: str, mode: str = "quick") -> bool:
    """True iff ``db_path`` is a sound SQLite database. Any failure → False.

    Opens a raw connection (bypassing the engine's WAL pragma, which is unsafe
    on a possibly-corrupt file) and runs the requested check. ``quick_check``
    catches the page/btree damage that actually happens and can't false-positive
    on content; ``integrity_check`` additionally verifies rows / foreign keys.

    Raises DiskFullError when the failure is a full volume rather than damage.
    """
    import sqlite3

    pragma = "PRAGMA integrity_check" if mode == "full" else "PRAGMA quick_check"
    try:
        con = sqlite3.connect(db_path)
        try:
            row = con.execute(pragma).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        # A full volume is not corruption: the check itself could not run, and
        # a restore would write to the same full disk. Fail loudly with the
        # real cause instead of chasing backups for a healthy db (2026-12-28:
        # ENOSPC here was misread as "corrupt + no valid backup").
        if _is_disk_full(exc):
            raise DiskFullError(
                f"cannot integrity-check {db_path}: the volume is full ({exc}); "
                "this is NOT database corruption — a restore would write to the "
                "same full disk. Free space, then restart."
            ) from exc
        # A corrupt file, an unreadable path, or a failed check all mean "not
        # sound"; degrade to False so the gate can restore rather than crash
        # startup. Truly unexpected errors (not file/db errors) propagate so a
        # real bug surfaces loudly instead of being swallowed.
        return False
    return bool(row) and str(row[0]).strip().lower() == "ok"


def _newest_good_backup(backup_dir: str, db_path: str) -> str | None:
    """Newest ``*.bak`` in ``backup_dir`` that passes integrity_check, else None.

    Candidates are taken newest-first by mtime and each is verified, so a corrupt
    backup is skipped rather than trusted. The live file is never chosen as its
    own backup.
    """
    self_path = os.path.abspath(db_path)
    for cand in sorted(
        glob.glob(os.path.join(backup_dir, "*.bak")),
        key=os.path.getmtime,
        reverse=True,
    ):
        if os.path.abspath(cand) == self_path:
            continue
        if _integrity_ok(cand, "quick"):
            return cand
    return None


def _restore(backup: str, db_path: str) -> None:
    """Atomically replace ``db_path`` with a verified copy of ``backup``."""
    tmp = f"{db_path}.restore-tmp"
    shutil.copyfile(backup, tmp)
    if not _integrity_ok(tmp, "quick"):
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError(f"backup {backup} failed integrity check after copy")
    # The corrupt db's WAL sidecars belong to the old file; drop them so the
    # restored file stands alone and the next open can't recover a stale journal
    # against a brand-new main db.
    for side in (f"{db_path}-wal", f"{db_path}-shm"):
        try:
            os.remove(side)
        except OSError:
            pass
    os.replace(tmp, db_path)  # atomic on POSIX
    logger.warning("startup integrity gate: restored %s from %s", db_path, backup)


def ensure_db_integrity() -> None:
    """Startup gate. SQLite files only.

    Verifies the live db; on corruption, restores the newest good backup and
    re-verifies. Raises (refusing to start) if the db can't be made sound.
    """
    if os.getenv("DB_INTEGRITY_CHECK", "1").strip().lower() in ("0", "false", "off", "no", ""):
        return
    if engine.url.get_backend_name() != "sqlite":
        return
    db_path = engine.url.database
    if not db_path:
        return
    mode = os.getenv("INTEGRITY_CHECK_MODE", "quick").strip().lower()
    if _integrity_ok(db_path, mode):
        return  # healthy: nothing to do
    logger.warning("startup integrity gate: %s failed %s; seeking a good backup", db_path, mode)
    backup_dir = os.getenv("BACKUP_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(db_path)), "backups"
    )
    backup = _newest_good_backup(backup_dir, db_path)
    if backup is None:
        raise RuntimeError(
            f"startup integrity gate: {db_path} is corrupt and no valid backup in "
            f"{backup_dir}; refusing to start "
            f"(drop a good newboom.db.*.bak there and restart to recover)"
        )
    _restore(backup, db_path)
    if not _integrity_ok(db_path, mode):
        raise RuntimeError(
            f"startup integrity gate: {db_path} still corrupt after restore from {backup}"
        )
    # The restored db only knows up to the backup's mtime; ppi/sleep that arrived
    # after it are durable in UPLOAD_DIR, so re-apply them to close the gap.
    # conversation/message/questionnaireanswer have no upload copy and stay as-of
    # the backup.
    from newboom.boom.upload import reingest_uploads_after  # lazy: avoid import cycle
    uploads_dir = os.getenv("UPLOAD_DIR", "data/uploads")
    ppi, sleep, skipped = reingest_uploads_after(engine, uploads_dir, os.stat(backup).st_mtime)
    # Drop the connection the re-ingest opened so create_all/worker start fresh.
    engine.dispose()
    logger.warning(
        "startup integrity gate: %s recovered from %s; re-ingested %d ppi + %d "
        "sleep (%d skipped)",
        db_path,
        backup,
        ppi,
        sleep,
        skipped,
    )


def create_db_and_tables():
    ensure_db_integrity()
    import newboom.model  # noqa: F401  register table metadata before create_all

    SQLModel.metadata.create_all(engine)
    _migrate_add_columns()
    _migrate_drop_columns()


# Columns added after the initial schema. create_all() only creates missing
# tables, so new columns on existing tables must be added explicitly.
_NEW_COLUMNS: dict[str, dict[str, str]] = {
    "device": {
        "tz": "VARCHAR",
        "is_female": "BOOLEAN DEFAULT 0",
        "age": "INTEGER",
        "sleep_target_hours": "FLOAT",
        # Cross-day doc §3: night-shift users' user-set backup load-day boundary
        # hour; NULL falls back to config.NIGHT_START_HOUR (08:00).
        "fallback_wake_hour": "INTEGER",
    },
    "minutemetric": {
        "load_delta": "FLOAT DEFAULT 0",
        "tss_delta": "FLOAT DEFAULT 0",
        # Cross-day doc §4: continuous energy-pressure state P(t) behind
        # total_energy — one trajectory across day boundaries, never reset.
        # NULL on rows written before the column existed (the minute stage
        # re-seeds P from the newest non-NULL row).
        "energy_pressure": "FLOAT",
    },
    "dailysummary": {
        "total_load": "FLOAT",
        "total_tss": "FLOAT",
        "spo2_night_avg": "FLOAT",
        "spo2_night_min": "FLOAT",
        "status_morning": "INTEGER",
        "status_current": "INTEGER",
        "deduction_points": "INTEGER DEFAULT 0",
        "bonus_points": "INTEGER DEFAULT 0",
        "energy_incomplete": "BOOLEAN DEFAULT 0",
        "last_valid_energy_ts": "DATETIME",
        "sympathetic_pct": "FLOAT",
        "parasympathetic_pct": "FLOAT",
        "transition_pct": "FLOAT",
        # P0-1: per-day raw metric values, kept separate from the 7-day
        # rolling baselines stored in the *_avg/*_std fields.
        "hrv_night_val": "FLOAT",
        "hrv_morning_val": "FLOAT",
        "rest_heart_rate_val": "FLOAT",
        "non_sport_sleep_hr_val": "FLOAT",
        "bed_time_val": "FLOAT",
        # Recovery score (docs/BOOM_恢复分数计算说明_完整版.docx): per-night
        # baseline values (§3-§5) + score outputs (§6-§8) + quality gates (§10).
        "recovery_lnrssd_val": "FLOAT",
        "recovery_sleep_hr_val": "FLOAT",
        "recovery_rest_ratio_val": "FLOAT",
        "recovery_continuity_val": "FLOAT",
        "recovery_high_ratio_val": "FLOAT",
        "recovery_tsleep_h": "FLOAT",
        "recovery_score": "INTEGER",
        "recovery_base_score": "FLOAT",
        "recovery_phys_score": "FLOAT",
        "recovery_process_score": "FLOAT",
        "recovery_trend_delta": "FLOAT",
        "recovery_k_sleep": "FLOAT",
        "recovery_k_debt": "FLOAT",
        "sleep_debt_h": "FLOAT",
        "recovery_time_coverage": "FLOAT",
        "recovery_freq_coverage": "FLOAT",
        "recovery_baseline_nights": "INTEGER",
        "recovery_confidence": "VARCHAR",
        "recovery_computed_at": "DATETIME",
    },
    "windowmetric": {
        "is_sleep": "BOOLEAN",
    },
    "ppi": {
        # new-interface-1.md §1: daily-cumulative steps / calories on every
        # per-second row (device raw; calorie ×100). Nullable — rows ingested
        # before the fields existed stay NULL.
        "steps": "INTEGER",
        "calorie": "INTEGER",
    },
}


def _migrate_add_columns() -> None:
    """Add any columns from the current model that are missing on existing tables."""
    with Session(engine) as session:
        for table, columns in _NEW_COLUMNS.items():
            existing = {
                row[1] for row in session.execute(text(f"PRAGMA table_info({table})"))
            }
            for column, ddl in columns.items():
                if column not in existing:
                    session.execute(
                        text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                    )
                    session.commit()


# Columns removed from the model after the schema was first written. create_all()
# never drops a column, and SQLite rejects ``ALTER TABLE DROP COLUMN`` for a
# column that is part of a foreign-key definition, so an obsolete column is shed
# by rebuilding its table from the surviving columns. Each entry is a no-op once
# the column is already gone.
_DROPPED_COLUMNS: dict[str, list[str]] = {
    "questionnaireanswer": ["device_id"],
}


def _column_def(row) -> str:
    """Rebuild a ``CREATE TABLE`` column clause from a ``table_info`` row.

    ``row`` is ``(cid, name, type, notnull, dflt_value, pk)``.
    """
    _cid, name, ctype, notnull, dflt, pk = row
    parts = [name, ctype or "TEXT"]
    if pk:
        parts.append("PRIMARY KEY")
    elif notnull:
        parts.append("NOT NULL")
    if dflt is not None:
        parts.append(f"DEFAULT {dflt}")
    return " ".join(parts)


def _migrate_drop_columns() -> None:
    """Shed columns removed from the model from pre-existing tables."""
    with engine.begin() as conn:
        for table, cols in _DROPPED_COLUMNS.items():
            info = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
            present = {row[1] for row in info}
            drop = [c for c in cols if c in present]
            if not drop:
                continue
            keep = [row for row in info if row[1] not in drop]
            defs = [_column_def(row) for row in keep]
            names = ", ".join(row[1] for row in keep)
            conn.exec_driver_sql(f"CREATE TABLE {table}_new ({', '.join(defs)})")
            conn.exec_driver_sql(
                f"INSERT INTO {table}_new ({names}) SELECT {names} FROM {table}"
            )
            conn.exec_driver_sql(f"DROP TABLE {table}")
            conn.exec_driver_sql(f"ALTER TABLE {table}_new RENAME TO {table}")


def get_session():
    from newboom.database import engine

    with Session(engine) as session:
        yield session

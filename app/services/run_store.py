"""
SQLite persistence for screen runs, per-run results and saved schedules.

Uses only the stdlib sqlite3 module. Connections are short-lived and the
database path is re-read from settings on every connect (never cached at
import time) so tests can monkeypatch settings.history_db_file. The schema
is created lazily under a lock on first use of each connection's database.

Run identity for diffing is the params_hash: a sha256 over the request
parameters EXCLUDING presentation-only fields (sort/limit/offset/detail),
so re-sorting or re-paging the same screen still diffs against the same
run lineage.
"""

import datetime
import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import closing
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.schemas.requests import ScreenerRequest
from app.schemas.responses import ScreenerResponse, StockResult

logger = logging.getLogger(__name__)

# Request fields that change what a response *shows*, not which stocks the
# screen *finds*. Excluded from params_hash so presentation tweaks do not
# break run-to-run diffing.
_PRESENTATION_FIELDS = {"sort_by", "sort_order", "limit", "offset", "include_daily_detail"}

# Result-row columns persisted per matched stock (besides run_id/symbol keys).
_RESULT_COLUMNS = [
    "symbol",
    "last_close",
    "atr_pct",
    "bollinger_width_pct",
    "avg_daily_volume",
    "avg_dollar_volume",
    "pe_ratio",
    "drawdown_from_high_pct",
    "rsi_14",
    "last_gap_pct",
]

_SCHEDULE_COLUMNS = ["name", "request_json", "cron", "enabled", "alert", "created_at", "last_run_id"]

_schema_lock = threading.Lock()

_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT,
        duration_s REAL,
        source TEXT,
        schedule_id INTEGER,
        params_hash TEXT,
        params_json TEXT,
        total_scanned INTEGER,
        total_matched INTEGER,
        total_errors INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_results (
        run_id INTEGER,
        symbol TEXT,
        last_close REAL,
        atr_pct REAL,
        bollinger_width_pct REAL,
        avg_daily_volume REAL,
        avg_dollar_volume REAL,
        pe_ratio REAL,
        drawdown_from_high_pct REAL,
        rsi_14 REAL,
        last_gap_pct REAL,
        PRIMARY KEY (run_id, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        request_json TEXT,
        cron TEXT,
        enabled INTEGER,
        alert INTEGER,
        created_at TEXT,
        last_run_id INTEGER
    )
    """,
]


def _connect() -> sqlite3.Connection:
    """
    Open a short-lived connection to the current history database.

    settings.history_db_file is read here, on every connect, so tests can
    monkeypatch it. Schema creation is idempotent and lock-guarded.
    """
    db_path = settings.history_db_file
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    with _schema_lock:
        conn.execute("PRAGMA journal_mode=WAL")
        for statement in _SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.commit()
    return conn


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def params_hash(request: ScreenerRequest) -> str:
    """
    Stable identity hash of the screen parameters, excluding presentation
    fields. Two runs with the same hash screen the same thing and can be
    meaningfully diffed.
    """
    params = request.model_dump(mode="json")
    for field in _PRESENTATION_FIELDS:
        params.pop(field, None)
    encoded = json.dumps(params, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def save_run(
    request: ScreenerRequest,
    all_matches: List[StockResult],
    response: ScreenerResponse,
    source: str,
    schedule_id: Optional[int],
    started_at: str,
    duration_s: float,
) -> int:
    """
    Persist one screen run plus one result row per match (the FULL match
    list, not the paged subset). Returns the new run id.
    """
    with closing(_connect()) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO runs (started_at, duration_s, source, schedule_id, params_hash,
                                  params_json, total_scanned, total_matched, total_errors)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    duration_s,
                    source,
                    schedule_id,
                    params_hash(request),
                    json.dumps(request.model_dump(mode="json"), sort_keys=True),
                    response.total_scanned,
                    response.total_matched,
                    response.total_errors,
                ),
            )
            run_id = cursor.lastrowid
            conn.executemany(
                """
                INSERT OR REPLACE INTO run_results
                    (run_id, symbol, last_close, atr_pct, bollinger_width_pct,
                     avg_daily_volume, avg_dollar_volume, pe_ratio,
                     drawdown_from_high_pct, rsi_14, last_gap_pct)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        stock.symbol,
                        stock.last_close,
                        stock.atr_pct,
                        stock.bollinger_width_pct,
                        stock.avg_daily_volume,
                        stock.avg_dollar_volume,
                        stock.pe_ratio,
                        stock.drawdown_from_high_pct,
                        stock.rsi_14,
                        stock.last_gap_pct,
                    )
                    for stock in all_matches
                ],
            )
    logger.info("Saved run %s (source=%s, matched=%d)", run_id, source, len(all_matches))
    return run_id


def get_runs(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    """Recent runs, newest first, in RunSummary shape."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT id, started_at, duration_s, source, schedule_id, params_hash,
                   total_scanned, total_matched, total_errors
            FROM runs ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [dict(row) for row in rows]


def _get_run_results(conn: sqlite3.Connection, run_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(
        f"SELECT {', '.join(_RESULT_COLUMNS)} FROM run_results WHERE run_id = ? ORDER BY symbol",
        (run_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_run(run_id: int) -> Optional[Dict[str, Any]]:
    """One run in RunDetail shape (parameters + result rows), or None."""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        detail = dict(row)
        detail["parameters"] = json.loads(detail.pop("params_json") or "{}")
        detail["results"] = _get_run_results(conn, run_id)
    return detail


def diff_run(run_id: int) -> Optional[Dict[str, Any]]:
    """
    Diff a run against the most recent earlier run with the same params_hash,
    in RunDiff shape. With no comparable previous run, every result counts
    as entered and compared_to_run_id is None. Returns None for unknown ids.
    """
    with closing(_connect()) as conn:
        row = conn.execute("SELECT id, params_hash FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        current_results = _get_run_results(conn, run_id)

        previous = conn.execute(
            "SELECT id FROM runs WHERE params_hash = ? AND id < ? ORDER BY id DESC LIMIT 1",
            (row["params_hash"], run_id),
        ).fetchone()
        if previous is None:
            return {
                "run_id": run_id,
                "compared_to_run_id": None,
                "entered": current_results,
                "left": [],
                "stayed": [],
            }

        previous_symbols = {
            r["symbol"]
            for r in conn.execute(
                "SELECT symbol FROM run_results WHERE run_id = ?", (previous["id"],)
            ).fetchall()
        }

    current_symbols = {r["symbol"] for r in current_results}
    return {
        "run_id": run_id,
        "compared_to_run_id": previous["id"],
        "entered": [r for r in current_results if r["symbol"] not in previous_symbols],
        "left": sorted(previous_symbols - current_symbols),
        "stayed": sorted(current_symbols & previous_symbols),
    }


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------

def _schedule_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    schedule = dict(row)
    schedule["enabled"] = bool(schedule["enabled"])
    schedule["alert"] = bool(schedule["alert"])
    return schedule


def create_schedule(
    name: str,
    request_json: str,
    cron: str,
    enabled: bool,
    alert: bool,
) -> Dict[str, Any]:
    """Insert a schedule and return its row dict."""
    with closing(_connect()) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO schedules (name, request_json, cron, enabled, alert, created_at, last_run_id)
                VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (name, request_json, cron, int(enabled), int(alert), _utc_now_iso()),
            )
            schedule_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
    logger.info("Created schedule %s (%r, cron=%r)", schedule_id, name, cron)
    return _schedule_row_to_dict(row)


def list_schedules() -> List[Dict[str, Any]]:
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM schedules ORDER BY id").fetchall()
    return [_schedule_row_to_dict(row) for row in rows]


def get_schedule(schedule_id: int) -> Optional[Dict[str, Any]]:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
    return _schedule_row_to_dict(row) if row is not None else None


def update_schedule(schedule_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
    """
    Update the given columns of a schedule. Raises ValueError on unknown
    field names; returns the updated row dict, or None if the id is unknown.
    """
    for field in fields:
        if field not in _SCHEDULE_COLUMNS:
            raise ValueError(f"Unknown schedule field: {field}")
    if not fields:
        return get_schedule(schedule_id)

    columns = sorted(fields)
    values = [int(fields[c]) if isinstance(fields[c], bool) else fields[c] for c in columns]
    assignments = ", ".join(f"{c} = ?" for c in columns)
    with closing(_connect()) as conn:
        with conn:
            cursor = conn.execute(
                f"UPDATE schedules SET {assignments} WHERE id = ?",
                (*values, schedule_id),
            )
            if cursor.rowcount == 0:
                return None
        row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
    return _schedule_row_to_dict(row)


def delete_schedule(schedule_id: int) -> bool:
    with closing(_connect()) as conn:
        with conn:
            cursor = conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
            deleted = cursor.rowcount > 0
    if deleted:
        logger.info("Deleted schedule %s", schedule_id)
    return deleted


def set_schedule_last_run(schedule_id: int, run_id: int) -> None:
    with closing(_connect()) as conn:
        with conn:
            conn.execute(
                "UPDATE schedules SET last_run_id = ? WHERE id = ?", (run_id, schedule_id)
            )

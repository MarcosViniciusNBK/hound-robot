from __future__ import annotations

import gzip
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.config import settings


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meetings (
    meeting_id INTEGER PRIMARY KEY,
    meeting_date TEXT NOT NULL,
    iso_date TEXT NOT NULL,
    track_name TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS races (
    race_id INTEGER PRIMARY KEY,
    meeting_id INTEGER NOT NULL,
    race_date TEXT NOT NULL,
    iso_date TEXT NOT NULL,
    race_time TEXT NOT NULL,
    race_dt TEXT NOT NULL,
    track_name TEXT NOT NULL,
    race_number INTEGER NOT NULL,
    race_title TEXT,
    race_type TEXT,
    race_class TEXT,
    race_distance REAL,
    race_going REAL,
    race_handicap INTEGER DEFAULT 0,
    race_forecast TEXT,
    race_tricast TEXT,
    is_completed INTEGER DEFAULT 1,
    active_runners INTEGER DEFAULT 0,
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id)
);

CREATE INDEX IF NOT EXISTS idx_races_iso_date ON races(iso_date);
CREATE INDEX IF NOT EXISTS idx_races_dt ON races(race_dt);
CREATE INDEX IF NOT EXISTS idx_races_track_dist ON races(track_name, race_distance);

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id INTEGER NOT NULL,
    trap_number INTEGER NOT NULL,
    dog_id INTEGER,
    dog_name TEXT NOT NULL,
    dog_sire TEXT,
    dog_dam TEXT,
    dog_born TEXT,
    dog_sex TEXT,
    trainer_name TEXT,
    sp_str TEXT,
    decimal_odds REAL,
    exchange_lay_odds REAL,
    market_pos INTEGER,
    result_position INTEGER,
    is_winner INTEGER DEFAULT 0,
    btn_distance TEXT,
    sectional_time REAL,
    run_time REAL,
    adjusted_time REAL,
    dog_weight REAL,
    comment TEXT,
    UNIQUE(race_id, trap_number),
    FOREIGN KEY (race_id) REFERENCES races(race_id)
);

CREATE INDEX IF NOT EXISTS idx_entries_dog_id ON entries(dog_id);
CREATE INDEX IF NOT EXISTS idx_entries_race_id ON entries(race_id);
CREATE INDEX IF NOT EXISTS idx_entries_trainer ON entries(trainer_name);

CREATE TABLE IF NOT EXISTS dog_history_cache (
    dog_id INTEGER NOT NULL,
    race_id INTEGER NOT NULL,
    race_dt TEXT NOT NULL,
    iso_date TEXT NOT NULL,
    track_name TEXT NOT NULL,
    race_class TEXT,
    race_distance REAL,
    race_going REAL,
    trap_number INTEGER,
    result_position INTEGER,
    sectional_time REAL,
    run_time REAL,
    adjusted_time REAL,
    race_win_time REAL,
    dog_weight REAL,
    decimal_odds REAL,
    comment TEXT,
    PRIMARY KEY (dog_id, race_id)
);

CREATE INDEX IF NOT EXISTS idx_dog_hist_dog_dt ON dog_history_cache(dog_id, race_dt);

CREATE TABLE IF NOT EXISTS model_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    model_name TEXT NOT NULL,
    train_races INTEGER NOT NULL,
    val_races INTEGER NOT NULL,
    train_entries INTEGER NOT NULL,
    val_entries INTEGER NOT NULL,
    log_loss REAL NOT NULL,
    brier_score REAL NOT NULL,
    top1_accuracy REAL NOT NULL,
    top3_accuracy REAL NOT NULL,
    lay_accuracy REAL NOT NULL,
    lay_roi_pct REAL NOT NULL,
    lay_bets_count INTEGER NOT NULL,
    feature_importances_json TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS predictions (
    race_id INTEGER NOT NULL,
    trap_number INTEGER NOT NULL,
    dog_id INTEGER,
    dog_name TEXT NOT NULL,
    model_run_id INTEGER,
    win_prob REAL NOT NULL,
    lose_prob REAL NOT NULL,
    fair_odds REAL NOT NULL,
    predicted_rank INTEGER NOT NULL,
    is_lay_pick INTEGER DEFAULT 0,
    lay_score REAL DEFAULT 0.0,
    lay_ev REAL,
    reasons_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (race_id, trap_number)
);

CREATE INDEX IF NOT EXISTS idx_predictions_race ON predictions(race_id);

CREATE TABLE IF NOT EXISTS paper_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id INTEGER NOT NULL UNIQUE,
    iso_date TEXT NOT NULL,
    race_dt TEXT NOT NULL,
    track_name TEXT NOT NULL,
    race_number INTEGER NOT NULL,
    trap_number INTEGER NOT NULL,
    dog_name TEXT NOT NULL,
    win_prob REAL NOT NULL,
    lose_prob REAL NOT NULL,
    lay_odds REAL NOT NULL,
    odds_source TEXT DEFAULT 'SP_REAL',
    placed_before_race INTEGER DEFAULT 0,
    stake REAL NOT NULL,
    liability REAL NOT NULL,
    actual_position INTEGER,
    status TEXT NOT NULL, -- PENDING, WON_LAY, LOST_LAY, VOID
    pnl REAL NOT NULL,
    bankroll_after REAL NOT NULL,
    error_reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backtest_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id INTEGER NOT NULL UNIQUE,
    iso_date TEXT NOT NULL,
    race_dt TEXT NOT NULL,
    track_name TEXT NOT NULL,
    race_number INTEGER NOT NULL,
    trap_number INTEGER NOT NULL,
    dog_name TEXT NOT NULL,
    win_prob REAL NOT NULL,
    lose_prob REAL NOT NULL,
    lay_odds REAL NOT NULL,
    stake REAL NOT NULL,
    liability REAL NOT NULL,
    actual_position INTEGER,
    status TEXT NOT NULL,
    pnl REAL NOT NULL,
    bankroll_after REAL NOT NULL,
    error_reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS study_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    level TEXT NOT NULL,
    phase TEXT NOT NULL,
    message TEXT NOT NULL,
    meta_json TEXT
);
"""


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        # Safe lightweight migrations for existing SQLite files
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(paper_bets)").fetchall()
        }
        if "odds_source" not in cols:
            conn.execute("ALTER TABLE paper_bets ADD COLUMN odds_source TEXT DEFAULT 'SP_REAL'")
        if "placed_before_race" not in cols:
            conn.execute("ALTER TABLE paper_bets ADD COLUMN placed_before_race INTEGER DEFAULT 0")
        entry_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(entries)").fetchall()
        }
        if "exchange_lay_odds" not in entry_cols:
            conn.execute("ALTER TABLE entries ADD COLUMN exchange_lay_odds REAL")
        conn.commit()


def get_bankroll_config(db_path: Path, default_start: float, default_stake: float) -> tuple[float, float]:
    with sqlite3.connect(db_path) as conn:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM app_settings WHERE key IN ('bankroll_start', 'lay_stake')"
            ).fetchall()
        )
    start = float(rows.get("bankroll_start", default_start))
    stake = float(rows.get("lay_stake", default_stake))
    return start, stake


def get_stake_config(db_path: Path) -> dict[str, Any]:
    """Return full bankroll, dynamic stake, and training window config from app_settings."""
    with get_conn(db_path) as conn:
        rows = dict(
            conn.execute(
                """
                SELECT key, value FROM app_settings
                WHERE key IN (
                    'bankroll_start', 'lay_stake',
                    'stake_mode', 'stake_pct', 'stake_floor', 'stake_ceiling',
                    'training_window_days'
                )
                """
            ).fetchall()
        )
    floor_val = float(rows.get("stake_floor", settings.min_lay_stake))
    ceiling_val = max(floor_val, float(rows.get("stake_ceiling", settings.max_lay_stake)))
    mode = str(rows.get("stake_mode", settings.stake_mode)).strip().lower()
    if mode not in ("dynamic", "fixed"):
        mode = settings.stake_mode
    win_days = max(0, int(float(rows.get("training_window_days", settings.training_window_days))))
    return {
        "bankroll_start": float(rows.get("bankroll_start", settings.virtual_bankroll_start)),
        "lay_stake": float(rows.get("lay_stake", settings.virtual_lay_stake)),
        "stake_mode": mode,
        "stake_pct": float(rows.get("stake_pct", settings.dynamic_stake_pct)),
        "stake_floor": floor_val,
        "stake_ceiling": ceiling_val,
        "training_window_days": win_days,
    }


def save_bankroll_config(
    db_path: Path,
    bankroll_start: float,
    lay_stake: float,
    *,
    stake_mode: str | None = None,
    stake_pct: float | None = None,
    stake_floor: float | None = None,
    stake_ceiling: float | None = None,
    training_window_days: int | None = None,
) -> None:
    mode_to_save = stake_mode or "fixed"
    pairs: list[tuple[str, str]] = [
        ("bankroll_start", str(round(bankroll_start, 2))),
        ("lay_stake", str(round(lay_stake, 2))),
        ("stake_mode", mode_to_save),
    ]
    if stake_pct is not None:
        pairs.append(("stake_pct", str(round(stake_pct, 4))))
    if stake_floor is not None:
        pairs.append(("stake_floor", str(round(stake_floor, 2))))
    if stake_ceiling is not None:
        eff_floor = stake_floor if stake_floor is not None else settings.min_lay_stake
        pairs.append(("stake_ceiling", str(round(max(eff_floor, stake_ceiling), 2))))
    if training_window_days is not None:
        pairs.append(("training_window_days", str(max(0, int(training_window_days)))))

    with get_conn(db_path) as conn:
        for key, val in pairs:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, val),
            )


def get_window_preview_cache(db_path: Path) -> dict[str, Any]:
    """Load persisted rolling-window simulation results keyed by day window."""
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'window_preview_cache'"
        ).fetchone()
    if not row or not row["value"]:
        return {}
    try:
        parsed = json.loads(row["value"])
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def save_window_preview_entry(db_path: Path, window_days: int, payload: dict[str, Any]) -> None:
    """Persist a single rolling-window preview result in app_settings."""
    cache = get_window_preview_cache(db_path)
    cache[str(int(window_days))] = payload
    with get_conn(db_path) as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('window_preview_cache', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(cache, ensure_ascii=False),),
        )


@contextmanager
def get_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def log_study_event(
    db_path: Path,
    created_at: str,
    level: str,
    phase: str,
    message: str,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO study_logs (created_at, level, phase, message, meta_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (created_at, level, phase, message, meta_json),
        )
        row_id = cur.lastrowid
    return {
        "id": row_id,
        "created_at": created_at,
        "level": level,
        "phase": phase,
        "message": message,
        "meta": meta or {},
    }


def prune_database_bloat(
    db_path: Path,
    keep_logs: int = 2000,
    keep_model_importances: int = 100,
) -> dict[str, int]:
    """Trim unbounded study_logs and historical feature JSON blobs to keep DB lean."""
    with get_conn(db_path) as conn:
        del_logs = conn.execute(
            """
            DELETE FROM study_logs
            WHERE id NOT IN (SELECT id FROM study_logs ORDER BY id DESC LIMIT ?)
            """,
            (max(1, keep_logs),),
        ).rowcount
        trimmed_models = conn.execute(
            """
            UPDATE model_runs
            SET feature_importances_json = '[]'
            WHERE feature_importances_json != '[]'
              AND id NOT IN (SELECT id FROM model_runs ORDER BY id DESC LIMIT ?)
            """,
            (max(1, keep_model_importances),),
        ).rowcount
    return {"logs_deleted": int(del_logs or 0), "models_trimmed": int(trimmed_models or 0)}


def export_compressed_backup(db_path: Path, gz_path: Path) -> int:
    """Create a VACUUMed atomic SQLite backup compressed with gzip -9."""
    tmp_db = gz_path.with_name(f"{gz_path.name}.db.tmp")
    tmp_gz = gz_path.with_name(f"{gz_path.name}.tmp")
    try:
        src = sqlite3.connect(db_path, timeout=30.0)
        dst = sqlite3.connect(tmp_db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        # Compact free pages on the isolated snapshot without locking the live DB
        comp = sqlite3.connect(tmp_db)
        try:
            comp.execute("VACUUM")
            comp.commit()
        finally:
            comp.close()

        with tmp_db.open("rb") as f_in, gzip.open(tmp_gz, "wb", compresslevel=9) as f_out:
            while chunk := f_in.read(1024 * 1024):
                f_out.write(chunk)
        tmp_gz.replace(gz_path)
        return int(gz_path.stat().st_size)
    finally:
        tmp_db.unlink(missing_ok=True)
        tmp_gz.unlink(missing_ok=True)

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.betfair_hist import import_betfair_directory
from app.config import BASE_DIR, settings
from app.db import (
    export_compressed_backup,
    get_conn,
    get_stake_config,
    init_db,
    prune_database_bloat,
    save_bankroll_config,
)
from app.features import build_chronological_dataset
from app.lay_engine import (
    compute_lay_ev,
    compute_portfolio_metrics,
    explain_runner,
    persist_predictions_and_paper_bets,
    resolve_target_stake,
    select_lay_candidate,
)
from app.model import (
    compute_calibration_buckets,
    load_latest_model,
    simulate_rolling_window_comparison,
    train_and_evaluate,
    walk_forward_out_of_sample_probs,
)
from app.study_worker import coordinator


STATIC_DIR = BASE_DIR / "static"
_WINDOW_PREVIEW_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


class StudyTriggerRequest(BaseModel):
    days: int | None = Field(default=None, ge=1, le=30)
    target_date: str | None = None


class SimRunnerInput(BaseModel):
    trap_number: int = Field(ge=1, le=8)
    dog_name: str = Field(min_length=1)
    dog_id: int | None = None
    trainer_name: str | None = None
    decimal_odds: float | None = Field(default=None, gt=1.0)


class SimulateRaceRequest(BaseModel):
    track_name: str = "Nottingham"
    race_distance: float = Field(default=480.0, gt=100.0, le=1200.0)
    race_class: str = "A1"
    runners: list[SimRunnerInput] = Field(min_length=2, max_length=8)


class BankrollConfigRequest(BaseModel):
    bankroll_start: float = Field(ge=10.0, le=10000000.0)
    lay_stake: float = Field(default=2.0, ge=1.0, le=100000.0)
    stake_mode: str | None = Field(default=None, pattern="^(dynamic|fixed)$")
    stake_pct: float | None = Field(default=None, ge=0.05, le=20.0)
    stake_floor: float | None = Field(default=None, ge=1.0, le=10000.0)
    stake_ceiling: float | None = Field(default=None, ge=1.0, le=100000.0)
    training_window_days: int | None = Field(default=None, ge=0, le=365)
    reset_live: bool = True


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(settings.db_path)
    coordinator.attach_loop(asyncio.get_running_loop())
    if os.getenv("HOUND_DISABLE_BG_LOOP") != "1":
        await coordinator.start_background_loop()
    try:
        yield
    finally:
        await coordinator.stop()


app = FastAPI(title="Hound Robot — Estudo & Lay Analytics", lifespan=lifespan)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self' ws: wss:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/overview")
def get_overview(selected_date: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    today_iso = date.today().isoformat()
    with get_conn(settings.db_path) as conn:
        dates_rows = conn.execute(
            """
            SELECT iso_date, COUNT(*) AS race_count
            FROM races
            GROUP BY iso_date
            ORDER BY iso_date DESC
            LIMIT 30
            """
        ).fetchall()
        available_dates = [
            {"iso_date": r["iso_date"], "race_count": int(r["race_count"])}
            for r in dates_rows
        ]

        active_date = selected_date
        if not active_date:
            if any(d["iso_date"] == today_iso for d in available_dates):
                active_date = today_iso
            elif available_dates:
                active_date = available_dates[0]["iso_date"]
            else:
                active_date = today_iso

        totals = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM races) AS total_races,
                (SELECT COUNT(*) FROM races WHERE is_completed = 1) AS completed_races,
                (SELECT COUNT(DISTINCT dog_id) FROM entries WHERE dog_id IS NOT NULL) AS total_dogs,
                (SELECT COUNT(*) FROM entries) AS total_entries
            """
        ).fetchone()

        latest_model = conn.execute(
            "SELECT * FROM model_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        training_agg = conn.execute(
            "SELECT COUNT(*) AS total_trainings, MIN(created_at) AS first_training_at, MAX(created_at) AS last_training_at FROM model_runs"
        ).fetchone()
        model_history_rows = conn.execute(
            """
            SELECT id, created_at, model_name, train_races, val_races, train_entries, val_entries,
                   log_loss, brier_score, top1_accuracy, top3_accuracy, lay_accuracy, lay_roi_pct, lay_bets_count
            FROM model_runs
            ORDER BY id DESC
            LIMIT 60
            """
        ).fetchall()

        paper_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_bets,
                SUM(CASE WHEN status = 'WON_LAY' THEN 1 ELSE 0 END) AS won_bets,
                SUM(CASE WHEN status = 'LOST_LAY' THEN 1 ELSE 0 END) AS lost_bets,
                SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending_bets,
                COALESCE(SUM(CASE WHEN status = 'PENDING' THEN liability ELSE 0.0 END), 0.0) AS committed_liability,
                COALESCE(SUM(CASE WHEN status = 'WON_LAY' THEN pnl ELSE 0.0 END), 0.0) AS total_won_amount,
                COALESCE(SUM(CASE WHEN status = 'LOST_LAY' THEN ABS(pnl) ELSE 0.0 END), 0.0) AS total_lost_amount,
                COALESCE(SUM(CASE WHEN status IN ('WON_LAY', 'LOST_LAY') THEN pnl ELSE 0.0 END), 0.0) AS total_pnl,
                COALESCE(SUM(CASE WHEN status IN ('WON_LAY', 'LOST_LAY') THEN liability ELSE 0.0 END), 0.0) AS total_risked
            FROM paper_bets
            """
        ).fetchone()

        backtest_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_bets,
                SUM(CASE WHEN status = 'WON_LAY' THEN 1 ELSE 0 END) AS won_bets,
                SUM(CASE WHEN status = 'LOST_LAY' THEN 1 ELSE 0 END) AS lost_bets,
                COALESCE(SUM(CASE WHEN status = 'WON_LAY' THEN pnl ELSE 0.0 END), 0.0) AS total_won_amount,
                COALESCE(SUM(CASE WHEN status = 'LOST_LAY' THEN ABS(pnl) ELSE 0.0 END), 0.0) AS total_lost_amount,
                COALESCE(SUM(pnl), 0.0) AS total_pnl,
                COALESCE(SUM(liability), 0.0) AS total_risked
            FROM backtest_bets
            """
        ).fetchone()

        pending_rows = conn.execute(
            """
            SELECT race_id, iso_date, race_dt, track_name, race_number, trap_number,
                   dog_name, win_prob, lose_prob, lay_odds, odds_source, stake, liability
            FROM paper_bets
            WHERE status = 'PENDING'
            ORDER BY race_dt ASC
            LIMIT 40
            """
        ).fetchall()

        bankroll_rows = conn.execute(
            """
            SELECT id, iso_date, track_name, race_number, dog_name, lay_odds, status, pnl, bankroll_after, error_reason
            FROM backtest_bets
            ORDER BY id ASC
            """
        ).fetchall()

        live_curve_rows = conn.execute(
            """
            SELECT id, iso_date, track_name, race_number, dog_name, lay_odds, status, pnl, bankroll_after
            FROM paper_bets
            WHERE status IN ('WON_LAY', 'LOST_LAY')
            ORDER BY id ASC
            """
        ).fetchall()

        cal_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'calibration_buckets'"
        ).fetchone()
        adap_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'adaptive_learning'"
        ).fetchone()
        ex_cnt_row = conn.execute(
            "SELECT COUNT(*) AS c FROM entries WHERE exchange_lay_odds IS NOT NULL"
        ).fetchone()
        overround_row = conn.execute(
            """
            SELECT AVG(s) AS avg_ov FROM (
                SELECT SUM(1.0 / e.decimal_odds) AS s
                FROM races r
                JOIN entries e ON e.race_id = r.race_id
                WHERE r.is_completed = 1 AND r.active_runners = 6 AND e.decimal_odds > 1.05
                GROUP BY r.race_id
                HAVING COUNT(*) = 6
            )
            """
        ).fetchone()

        error_rows = conn.execute(
            """
            SELECT iso_date, track_name, race_number, trap_number, dog_name, win_prob, lose_prob, lay_odds, liability, pnl, error_reason
            FROM backtest_bets
            WHERE status = 'LOST_LAY'
            ORDER BY id DESC
            LIMIT 25
            """
        ).fetchall()

        log_rows = conn.execute(
            "SELECT id, created_at, level, phase, message, meta_json FROM study_logs ORDER BY id DESC LIMIT 40"
        ).fetchall()

    stake_cfg = get_stake_config(settings.db_path)
    bankroll_start = stake_cfg["bankroll_start"]
    base_lay_stake = stake_cfg["lay_stake"]
    won_bets = int(paper_stats["won_bets"] or 0)
    lost_bets = int(paper_stats["lost_bets"] or 0)
    settled_bets = won_bets + lost_bets
    pending_bets = int(paper_stats["pending_bets"] or 0)
    committed_liability = round(float(paper_stats["committed_liability"] or 0.0), 2)
    total_won_amount = round(float(paper_stats["total_won_amount"] or 0.0), 2)
    total_lost_amount = round(float(paper_stats["total_lost_amount"] or 0.0), 2)
    total_pnl = round(float(paper_stats["total_pnl"] or 0.0), 2)
    total_risked = float(paper_stats["total_risked"] or 0.0)
    current_bankroll = round(bankroll_start + total_pnl, 2)
    available_balance = round(max(0.0, current_bankroll - committed_liability), 2)
    lay_stake = resolve_target_stake(
        max(current_bankroll, 10.0),
        base_lay_stake,
        stake_mode=stake_cfg["stake_mode"],
        stake_pct=stake_cfg["stake_pct"],
        stake_floor=stake_cfg["stake_floor"],
        stake_ceiling=stake_cfg["stake_ceiling"],
    )

    bt_total = int(backtest_stats["total_bets"] or 0)
    bt_won = int(backtest_stats["won_bets"] or 0)
    bt_lost = int(backtest_stats["lost_bets"] or 0)
    bt_pnl = round(float(backtest_stats["total_pnl"] or 0.0), 2)
    bt_risked = float(backtest_stats["total_risked"] or 0.0)
    bt_pnls = [float(r["pnl"]) for r in bankroll_rows]
    bt_risk_metrics = compute_portfolio_metrics(bt_pnls, bankroll_start)

    # Bot accuracy curves, error breakdown, and training evolution
    daily_map: dict[str, dict[str, int]] = {}
    err_reason_map: dict[str, dict[str, float]] = {}
    seq_outcomes: list[tuple[str, int]] = []
    for r in bankroll_rows:
        d_iso = str(r["iso_date"] or "")
        is_hit = 1 if r["status"] == "WON_LAY" else 0
        seq_outcomes.append((d_iso, is_hit))
        if d_iso not in daily_map:
            daily_map[d_iso] = {"bets": 0, "hits": 0, "errors": 0}
        daily_map[d_iso]["bets"] += 1
        if is_hit:
            daily_map[d_iso]["hits"] += 1
        else:
            daily_map[d_iso]["errors"] += 1
            reason_key = str(r["error_reason"] or "").strip() or "Sem motivo especificado"
            if reason_key not in err_reason_map:
                err_reason_map[reason_key] = {"count": 0.0, "loss": 0.0}
            err_reason_map[reason_key]["count"] += 1.0
            err_reason_map[reason_key]["loss"] += abs(float(r["pnl"] or 0.0))

    daily_accuracy_curve: list[dict[str, Any]] = []
    cum_bets = 0
    cum_hits = 0
    for d_iso in sorted(daily_map.keys()):
        d_stat = daily_map[d_iso]
        b_cnt = d_stat["bets"]
        h_cnt = d_stat["hits"]
        e_cnt = d_stat["errors"]
        cum_bets += b_cnt
        cum_hits += h_cnt
        hit_pct = round((h_cnt / b_cnt) * 100.0, 2) if b_cnt > 0 else 0.0
        cum_hit_pct = round((cum_hits / cum_bets) * 100.0, 2) if cum_bets > 0 else 0.0
        daily_accuracy_curve.append(
            {
                "iso_date": d_iso,
                "bets": b_cnt,
                "hits": h_cnt,
                "errors": e_cnt,
                "hit_rate_pct": hit_pct,
                "error_rate_pct": round(100.0 - hit_pct, 2),
                "cum_bets": cum_bets,
                "cum_hits": cum_hits,
                "cum_hit_rate_pct": cum_hit_pct,
            }
        )

    rolling_accuracy_curve: list[dict[str, Any]] = []
    if seq_outcomes:
        win_size = min(25, len(seq_outcomes))
        run_cum_hits = 0
        raw_rolling: list[dict[str, Any]] = []
        for idx, (d_iso, hit_flag) in enumerate(seq_outcomes, start=1):
            run_cum_hits += hit_flag
            start_w = max(0, idx - win_size)
            window_slice = seq_outcomes[start_w:idx]
            roll_pct = round((sum(x[1] for x in window_slice) / len(window_slice)) * 100.0, 2)
            cum_pct = round((run_cum_hits / idx) * 100.0, 2)
            raw_rolling.append(
                {
                    "idx": idx,
                    "iso_date": d_iso,
                    "rolling_hit_rate_pct": roll_pct,
                    "cum_hit_rate_pct": cum_pct,
                }
            )
        if len(raw_rolling) <= 100:
            rolling_accuracy_curve = raw_rolling
        else:
            step = max(1, len(raw_rolling) // 100)
            rolling_accuracy_curve = raw_rolling[::step]
            if rolling_accuracy_curve[-1]["idx"] != raw_rolling[-1]["idx"]:
                rolling_accuracy_curve.append(raw_rolling[-1])

    total_err_count = sum(int(v["count"]) for v in err_reason_map.values())
    error_breakdown = sorted(
        [
            {
                "reason": k,
                "count": int(v["count"]),
                "share_pct": round((v["count"] / total_err_count) * 100.0, 1) if total_err_count else 0.0,
                "total_loss_brl": round(v["loss"], 2),
            }
            for k, v in err_reason_map.items()
        ],
        key=lambda x: (-x["count"], -x["total_loss_brl"]),
    )
    try:
        calibration_buckets = json.loads(cal_row["value"]) if cal_row else []
    except Exception:
        calibration_buckets = []
    try:
        adaptive_learning = json.loads(adap_row["value"]) if adap_row else {}
    except Exception:
        adaptive_learning = {}
    exchange_entries_count = int(ex_cnt_row["c"] or 0) if ex_cnt_row else 0
    avg_overround_pct = (
        round(float(overround_row["avg_ov"]) * 100.0, 1)
        if overround_row and overround_row["avg_ov"] is not None
        else None
    )

    latest_model_dict = None
    feature_importances: list[dict[str, Any]] = []
    if latest_model:
        latest_model_dict = dict(latest_model)
        try:
            feature_importances = json.loads(latest_model["feature_importances_json"] or "[]")
        except json.JSONDecodeError:
            feature_importances = []
        latest_model_dict.pop("feature_importances_json", None)

    logs = []
    for lr in reversed(log_rows):
        try:
            meta = json.loads(lr["meta_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        logs.append(
            {
                "id": lr["id"],
                "created_at": lr["created_at"],
                "level": lr["level"],
                "phase": lr["phase"],
                "message": lr["message"],
                "meta": meta,
            }
        )

    model_evo = []
    for mr in reversed(model_history_rows):
        d = dict(mr)
        d["error_rate_pct"] = round(max(0.0, 100.0 - float(d.get("lay_accuracy") or 0.0)), 2)
        model_evo.append(d)

    first_model = model_evo[0] if model_evo else None
    last_model = model_evo[-1] if model_evo else None
    evolution_delta = {}
    if first_model and last_model:
        evolution_delta = {
            "log_loss_delta": round(float(last_model["log_loss"]) - float(first_model["log_loss"]), 4),
            "brier_delta": round(float(last_model["brier_score"]) - float(first_model["brier_score"]), 4),
            "lay_accuracy_delta_pp": round(float(last_model["lay_accuracy"]) - float(first_model["lay_accuracy"]), 2),
            "top1_accuracy_delta_pp": round(float(last_model["top1_accuracy"]) - float(first_model["top1_accuracy"]), 2),
        }

    total_trainings = int(training_agg["total_trainings"] or 0) if training_agg else len(model_evo)
    bt_hit_pct = round((bt_won / bt_total) * 100.0, 2) if bt_total > 0 else 0.0
    bt_err_pct = round(max(0.0, 100.0 - bt_hit_pct), 2) if bt_total > 0 else 0.0
    live_hit_pct = round((won_bets / settled_bets) * 100.0, 2) if settled_bets > 0 else 0.0
    live_err_pct = round(max(0.0, 100.0 - live_hit_pct), 2) if settled_bets > 0 else 0.0

    return {
        "status": dict(coordinator.state),
        "active_date": active_date,
        "available_dates": available_dates,
        "totals": dict(totals) if totals else {},
        "latest_model": latest_model_dict,
        "feature_importances": feature_importances,
        "model_history": model_evo,
        "bot_summary": {
            "total_trainings": total_trainings,
            "first_training_at": training_agg["first_training_at"] if training_agg else None,
            "last_training_at": training_agg["last_training_at"] if training_agg else None,
            "bt_hits": bt_won,
            "bt_errors": bt_lost,
            "bt_total": bt_total,
            "bt_hit_rate_pct": bt_hit_pct,
            "bt_error_rate_pct": bt_err_pct,
            "live_hits": won_bets,
            "live_errors": lost_bets,
            "live_total": settled_bets,
            "live_hit_rate_pct": live_hit_pct,
            "live_error_rate_pct": live_err_pct,
            "rolling_window": min(25, len(seq_outcomes)) if seq_outcomes else 25,
            "evolution_delta": evolution_delta,
            "daily_accuracy_curve": daily_accuracy_curve,
            "rolling_accuracy_curve": rolling_accuracy_curve,
            "error_breakdown": error_breakdown,
        },
        "paper_summary": {
            "start_bankroll": bankroll_start,
            "lay_stake": lay_stake,
            "base_lay_stake": base_lay_stake,
            "stake_mode": stake_cfg["stake_mode"],
            "stake_pct": stake_cfg["stake_pct"],
            "stake_floor": stake_cfg["stake_floor"],
            "stake_ceiling": stake_cfg["stake_ceiling"],
            "training_window_days": stake_cfg["training_window_days"],
            "current_bankroll": current_bankroll,
            "available_balance": available_balance,
            "committed_liability": committed_liability,
            "total_pnl": total_pnl,
            "is_profit": total_pnl >= 0,
            "total_won_amount": total_won_amount,
            "total_lost_amount": total_lost_amount,
            "roi_pct": round((total_pnl / total_risked) * 100.0, 2) if total_risked > 0 else 0.0,
            "total_bets": settled_bets,
            "won_bets": won_bets,
            "lost_bets": lost_bets,
            "pending_bets": pending_bets,
            "live_settled_bets": settled_bets,
            "live_settled_pnl": total_pnl,
            "win_rate_pct": round((won_bets / settled_bets) * 100.0, 2) if settled_bets > 0 else 0.0,
        },
        "backtest_summary": {
            "total_bets": bt_total,
            "won_bets": bt_won,
            "lost_bets": bt_lost,
            "total_pnl": bt_pnl,
            "roi_pct": round((bt_pnl / bt_risked) * 100.0, 2) if bt_risked > 0 else 0.0,
            "win_rate_pct": round((bt_won / bt_total) * 100.0, 2) if bt_total > 0 else 0.0,
            **bt_risk_metrics,
        },
        "calibration_buckets": calibration_buckets,
        "adaptive_learning": adaptive_learning,
        "simulation_rules": {
            "commission_pct": round(settings.exchange_commission * 100.0, 1),
            "spread_pct": round(settings.lay_spread_pct * 100.0, 1),
            "slippage_ticks": settings.lay_slippage_ticks,
            "min_lay_odds": settings.min_lay_odds,
            "max_lay_odds": settings.max_lay_odds,
            "max_risk_pct": round(settings.max_risk_pct_bankroll * 100.0, 1),
            "min_prior_runs": settings.min_prior_runs_for_bet,
            "stake_mode": stake_cfg["stake_mode"],
            "stake_pct": stake_cfg["stake_pct"],
            "stake_floor": stake_cfg["stake_floor"],
            "stake_ceiling": stake_cfg["stake_ceiling"],
            "effective_stake": lay_stake,
            "training_window_days": stake_cfg["training_window_days"],
            "avg_overround_pct": avg_overround_pct,
            "exchange_entries_count": exchange_entries_count,
            "betfair_hist_dir": str(settings.betfair_hist_dir),
        },
        "upcoming_bets": [dict(r) for r in pending_rows],
        "bankroll_curve": [dict(r) for r in bankroll_rows[-120:]],
        "live_curve": [dict(r) for r in live_curve_rows[-120:]],
        "error_audit": [dict(r) for r in error_rows],
        "logs": logs,
    }


@app.get("/api/races")
def get_races(
    selected_date: str | None = Query(default=None, alias="date"),
    track: str | None = Query(default=None),
) -> dict[str, Any]:
    with get_conn(settings.db_path) as conn:
        if not selected_date:
            today_iso = date.today().isoformat()
            has_today = conn.execute(
                "SELECT 1 FROM races WHERE iso_date = ? LIMIT 1", (today_iso,)
            ).fetchone()
            if has_today:
                selected_date = today_iso
            else:
                row = conn.execute("SELECT MAX(iso_date) AS d FROM races").fetchone()
                selected_date = row["d"] if row and row["d"] else today_iso

        track_rows = conn.execute(
            "SELECT DISTINCT track_name FROM races WHERE iso_date = ? ORDER BY track_name ASC",
            (selected_date,),
        ).fetchall()
        tracks = [r["track_name"] for r in track_rows]

        params: list[Any] = [selected_date]
        query = """
            SELECT * FROM races
            WHERE iso_date = ?
        """
        if track and track != "ALL":
            query += " AND track_name = ?"
            params.append(track)
        query += " ORDER BY is_completed ASC, race_time ASC, track_name ASC, race_number ASC"
        race_rows = conn.execute(query, params).fetchall()

        race_ids = [int(r["race_id"]) for r in race_rows]
        if not race_ids:
            return {"date": selected_date, "tracks": tracks, "races": [], "day_summary": {}}

        placeholders = ",".join("?" for _ in race_ids)
        runner_rows = conn.execute(
            f"""
            SELECT
                e.*,
                p.win_prob, p.lose_prob, p.fair_odds, p.predicted_rank,
                p.is_lay_pick, p.lay_score, p.lay_ev, p.reasons_json
            FROM entries e
            LEFT JOIN predictions p
                ON p.race_id = e.race_id AND p.trap_number = e.trap_number
            WHERE e.race_id IN ({placeholders})
            ORDER BY e.race_id ASC, COALESCE(p.predicted_rank, e.trap_number) ASC, e.trap_number ASC
            """,
            race_ids,
        ).fetchall()

        paper_rows = conn.execute(
            f"""
            SELECT race_id, status, pnl, liability, lay_odds, odds_source, placed_before_race, stake, error_reason
            FROM paper_bets
            WHERE race_id IN ({placeholders})
            """,
            race_ids,
        ).fetchall()

        bt_rows = conn.execute(
            f"""
            SELECT race_id, status, pnl, liability, lay_odds, stake, error_reason
            FROM backtest_bets
            WHERE race_id IN ({placeholders})
            """,
            race_ids,
        ).fetchall()

    paper_by_race: dict[int, dict[str, Any]] = {
        int(br["race_id"]): {**dict(br), "placed_before_race": 0, "odds_source": "BACKTEST_SP"}
        for br in bt_rows
    }
    for pr in paper_rows:
        paper_by_race[int(pr["race_id"])] = dict(pr)

    runners_by_race: dict[int, list[dict[str, Any]]] = {rid: [] for rid in race_ids}
    for rr in runner_rows:
        d = dict(rr)
        try:
            payload = json.loads(d.pop("reasons_json") or "{}")
        except json.JSONDecodeError:
            payload = {}
        d["reasons"] = payload.get("reasons", [])
        d["stats"] = payload.get("stats", {})
        runners_by_race[int(d["race_id"])].append(d)

    races_out: list[dict[str, Any]] = []
    day_completed = 0
    day_top1_hits = 0
    day_lay_hits = 0
    day_lay_total = 0
    day_won_amount = 0.0
    day_lost_amount = 0.0
    day_net_pnl = 0.0

    for r in race_rows:
        rd = dict(r)
        rid = int(rd["race_id"])
        runners = runners_by_race.get(rid, [])
        # Sort by predicted_rank if predictions exist
        if any(x.get("predicted_rank") is not None for x in runners):
            ordered = sorted(runners, key=lambda x: x.get("predicted_rank") or 99)
        else:
            ordered = sorted(runners, key=lambda x: x["trap_number"])

        probable_winner = ordered[0] if ordered else None
        podium = ordered[:3]
        lay_pick = next((x for x in ordered if x.get("is_lay_pick") == 1), ordered[-1] if ordered else None)
        actual_winner = next((x for x in runners if x.get("result_position") == 1), None)

        lay_outcome = "PENDENTE"
        top1_hit = None
        if rd["is_completed"] and actual_winner:
            day_completed += 1
            if probable_winner and probable_winner.get("result_position") == 1:
                day_top1_hits += 1
                top1_hit = True
            else:
                top1_hit = False

            if lay_pick:
                day_lay_total += 1
                if lay_pick.get("result_position") != 1:
                    lay_outcome = "ACERTOU_LAY"
                    day_lay_hits += 1
                else:
                    lay_outcome = "ERROU_LAY"

        pb = paper_by_race.get(rid)
        if pb:
            pnl = float(pb.get("pnl") or 0.0)
            if pb.get("status") == "WON_LAY":
                day_won_amount += pnl
                day_net_pnl += pnl
            elif pb.get("status") == "LOST_LAY":
                day_lost_amount += abs(pnl)
                day_net_pnl += pnl

        rd["runners"] = ordered
        rd["probable_winner"] = probable_winner
        rd["probable_podium"] = podium
        rd["lay_pick"] = lay_pick
        rd["actual_winner"] = actual_winner
        rd["lay_outcome"] = lay_outcome
        rd["top1_hit"] = top1_hit
        rd["paper_bet"] = pb
        races_out.append(rd)

    return {
        "date": selected_date,
        "tracks": tracks,
        "races": races_out,
        "day_summary": {
            "total_races": len(races_out),
            "completed_races": day_completed,
            "top1_hits": day_top1_hits,
            "top1_pct": round((day_top1_hits / day_completed) * 100.0, 1) if day_completed else 0.0,
            "lay_hits": day_lay_hits,
            "lay_total": day_lay_total,
            "lay_pct": round((day_lay_hits / day_lay_total) * 100.0, 1) if day_lay_total else 0.0,
            "day_won_amount": round(day_won_amount, 2),
            "day_lost_amount": round(day_lost_amount, 2),
            "day_net_pnl": round(day_net_pnl, 2),
        },
    }


@app.post("/api/admin/checkpoint")
def checkpoint_sqlite() -> dict[str, Any]:
    """Prune old log bloat, flush WAL, and export compressed backup before git commits."""
    prune_database_bloat(settings.db_path)
    with get_conn(settings.db_path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    export_compressed_backup(settings.db_path, settings.db_path.with_name("hound_robot.db.gz"))
    return {"ok": True}


@app.post("/api/study/run")
async def trigger_study(req: StudyTriggerRequest | None = None) -> dict[str, Any]:
    if coordinator.state.get("running"):
        return {"started": False, "message": "Ciclo de estudo já está em execução."}
    days = req.days if req else None
    target_date = req.target_date if req else None
    asyncio.create_task(coordinator.run_study_cycle(days=days, target_date=target_date))
    return {"started": True, "message": "Novo ciclo de estudo iniciado em tempo real."}


@app.post("/api/import/betfair-historical")
async def import_betfair_historical() -> dict[str, Any]:
    res = import_betfair_directory(settings.db_path, settings.betfair_hist_dir)
    if res["entries_updated"] > 0:
        samples, _ = build_chronological_dataset(settings.db_path)
        if len(samples) >= 30:
            bundle = load_latest_model()
            model_name = bundle["model_name"] if bundle else "LogisticCalibrated"
            run_id = bundle["run_id"] if bundle else None
            win_days = int(get_stake_config(settings.db_path).get("training_window_days", 0))
            oos_probs = walk_forward_out_of_sample_probs(
                samples,
                model_name=model_name,
                training_window_days=win_days,
            )
            persist_predictions_and_paper_bets(settings.db_path, samples, oos_probs, run_id)
            cal = compute_calibration_buckets(samples, oos_probs)
            with get_conn(settings.db_path) as conn:
                conn.execute(
                    "INSERT INTO app_settings (key, value) VALUES ('calibration_buckets', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (json.dumps(cal),),
                )
        await coordinator.ws_manager.broadcast(
            {"type": "study_complete", "summary": res, "status": dict(coordinator.state)}
        )
    return res


@app.post("/api/settings/bankroll")
async def update_bankroll_settings(req: BankrollConfigRequest) -> dict[str, Any]:
    cur = get_stake_config(settings.db_path)
    legacy_fixed_call = (
        req.stake_mode is None
        and req.stake_pct is None
        and req.stake_floor is None
        and req.stake_ceiling is None
        and req.training_window_days is None
    )
    if legacy_fixed_call:
        mode = "fixed"
        pct = cur["stake_pct"]
        floor_val = cur["stake_floor"]
        ceiling_val = cur["stake_ceiling"]
        win_days = cur["training_window_days"]
    else:
        mode = req.stake_mode or cur["stake_mode"]
        pct = req.stake_pct if req.stake_pct is not None else cur["stake_pct"]
        floor_val = req.stake_floor if req.stake_floor is not None else cur["stake_floor"]
        ceiling_val = max(
            floor_val,
            req.stake_ceiling if req.stake_ceiling is not None else cur["stake_ceiling"],
        )
        win_days = (
            max(0, int(req.training_window_days))
            if req.training_window_days is not None
            else cur["training_window_days"]
        )

    save_bankroll_config(
        settings.db_path,
        req.bankroll_start,
        req.lay_stake,
        stake_mode=mode,
        stake_pct=pct,
        stake_floor=floor_val,
        stake_ceiling=ceiling_val,
        training_window_days=win_days,
    )
    with get_conn(settings.db_path) as conn:
        if req.reset_live:
            conn.execute("DELETE FROM paper_bets")
        else:
            conn.execute("DELETE FROM paper_bets WHERE status = 'PENDING'")

    def _recompute_blocking() -> dict[str, Any]:
        samples, _ = build_chronological_dataset(settings.db_path)
        summary_out: dict[str, Any] = {}
        if len(samples) >= 30:
            if win_days != cur["training_window_days"]:
                trained = train_and_evaluate(settings.db_path, samples, training_window_days=win_days)
                model_name = trained.model_name
                run_id: int | None = trained.model_run_id
            else:
                bundle = load_latest_model()
                model_name = bundle["model_name"] if bundle else "LogisticCalibrated"
                run_id = bundle["run_id"] if bundle else None
            oos_probs = walk_forward_out_of_sample_probs(
                samples,
                model_name=model_name,
                training_window_days=win_days,
            )
            summary_out = persist_predictions_and_paper_bets(settings.db_path, samples, oos_probs, run_id)
        return summary_out

    summary = await asyncio.to_thread(_recompute_blocking)
    _WINDOW_PREVIEW_CACHE.clear()
    await coordinator.ws_manager.broadcast(
        {"type": "study_complete", "summary": summary, "status": dict(coordinator.state)}
    )
    return {
        "saved": True,
        "bankroll_start": req.bankroll_start,
        "lay_stake": req.lay_stake,
        "stake_mode": mode,
        "stake_pct": pct,
        "stake_floor": floor_val,
        "stake_ceiling": ceiling_val,
        "training_window_days": win_days,
        "summary": summary,
    }


@app.get("/api/analytics/window-preview")
async def preview_rolling_window(days: int = Query(default=14, ge=7, le=180)) -> dict[str, Any]:
    stake_cfg = get_stake_config(settings.db_path)
    with get_conn(settings.db_path) as conn:
        row = conn.execute(
            "SELECT MAX(race_id) AS max_race_id, COUNT(*) AS completed_cnt FROM races WHERE is_completed = 1"
        ).fetchone()
    max_race_id = (
        (int(row["max_race_id"] or 0), int(row["completed_cnt"] or 0))
        if row
        else (0, 0)
    )
    cache_key = (
        max_race_id,
        days,
        stake_cfg["bankroll_start"],
        stake_cfg["lay_stake"],
        stake_cfg["stake_mode"],
        stake_cfg["stake_pct"],
        stake_cfg["stake_floor"],
        stake_cfg["stake_ceiling"],
    )
    cached = _WINDOW_PREVIEW_CACHE.get(cache_key)
    if cached is not None:
        return cached

    def _run_preview() -> dict[str, Any]:
        samples, _ = build_chronological_dataset(settings.db_path)
        return simulate_rolling_window_comparison(settings.db_path, samples, days)

    res = await asyncio.to_thread(_run_preview)
    if len(_WINDOW_PREVIEW_CACHE) >= 32:
        _WINDOW_PREVIEW_CACHE.clear()
    _WINDOW_PREVIEW_CACHE[cache_key] = res
    return res


@app.get("/api/dogs/search")
def search_dogs(q: str = Query(default="", min_length=2)) -> list[dict[str, Any]]:
    like = f"%{q.strip()}%"
    with get_conn(settings.db_path) as conn:
        rows = conn.execute(
            """
            SELECT dog_id, dog_name, MAX(trainer_name) AS trainer_name, COUNT(*) AS runs
            FROM entries
            WHERE dog_id IS NOT NULL AND dog_name LIKE ?
            GROUP BY dog_id, dog_name
            ORDER BY runs DESC, dog_name ASC
            LIMIT 15
            """,
            (like,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/simulate-race")
def simulate_race(req: SimulateRaceRequest) -> dict[str, Any]:
    model_bundle = load_latest_model()
    _, state = build_chronological_dataset(settings.db_path)

    future_dt = "2099-12-31 23:59:59"
    race_meta = {
        "race_id": 999999999,
        "race_dt": future_dt,
        "iso_date": date.today().isoformat(),
        "track_name": req.track_name,
        "race_number": 1,
        "race_distance": req.race_distance,
        "race_class": req.race_class,
    }
    runners_payload = [
        {
            "trap_number": r.trap_number,
            "dog_id": r.dog_id,
            "dog_name": r.dog_name,
            "trainer_name": r.trainer_name,
            "decimal_odds": r.decimal_odds,
            "result_position": None,
        }
        for r in req.runners
    ]
    samples = state.extract_race_features(race_meta, runners_payload)
    X = np.vstack([s.features for s in samples])

    if model_bundle is not None:
        raw_p = model_bundle["estimator"].predict_proba(X)[:, 1]
        model_name = model_bundle["model_name"]
    else:
        raw_p = np.ones(len(samples), dtype=np.float64) / len(samples)
        model_name = "PriorUniforme"

    raw_p = np.clip(raw_p, 1e-4, 0.999)
    probs = raw_p / float(np.sum(raw_p))

    paired = sorted(zip(samples, probs), key=lambda x: float(x[1]), reverse=True)
    lay_sample, _ = select_lay_candidate([(s, float(p)) for s, p in paired])

    results = []
    for rank, (s, p) in enumerate(paired, start=1):
        wp = float(p)
        lp = 1.0 - wp
        is_lay = s.trap_number == lay_sample.trap_number
        results.append(
            {
                "predicted_rank": rank,
                "trap_number": s.trap_number,
                "dog_name": s.dog_name,
                "dog_id": s.dog_id,
                "win_prob_pct": round(wp * 100.0, 2),
                "lose_prob_pct": round(lp * 100.0, 2),
                "fair_odds": round(1.0 / max(wp, 0.005), 2),
                "market_odds": s.decimal_odds,
                "lay_ev": compute_lay_ev(wp, s.decimal_odds),
                "is_lay_pick": is_lay,
                "reasons": explain_runner(s, wp, is_lay),
                "stats": s.summary,
            }
        )

    lay_pick_result = next((r for r in results if r["is_lay_pick"]), results[-1])

    return {
        "model_name": model_name,
        "track_name": req.track_name,
        "race_distance": req.race_distance,
        "race_class": req.race_class,
        "probable_winner": results[0],
        "lay_pick": lay_pick_result,
        "runners": results,
    }


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await coordinator.ws_manager.connect(websocket)
    try:
        with get_conn(settings.db_path) as conn:
            log_rows = conn.execute(
                "SELECT id, created_at, level, phase, message, meta_json FROM study_logs ORDER BY id DESC LIMIT 25"
            ).fetchall()
        logs = []
        for lr in reversed(log_rows):
            try:
                meta = json.loads(lr["meta_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            logs.append(
                {
                    "id": lr["id"],
                    "created_at": lr["created_at"],
                    "level": lr["level"],
                    "phase": lr["phase"],
                    "message": lr["message"],
                    "meta": meta,
                }
            )
        await websocket.send_json(
            {
                "type": "snapshot",
                "status": dict(coordinator.state),
                "logs": logs,
            }
        )
        while True:
            # Keep connection alive; ignore client pings
            await websocket.receive_text()
    except WebSocketDisconnect:
        coordinator.ws_manager.disconnect(websocket)
    except Exception:
        coordinator.ws_manager.disconnect(websocket)

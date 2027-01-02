"""
FastAPI Router for Option Auto Trading (Admin-Only, 403 Forbidden for all others).
"""
from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from typing import Any, Dict, Optional

import pytz
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

import database.user_db as user_db
from live_execution.config import DEFAULT_SETTINGS, TEMPLATES_DIR, AngelExecConfig
from live_execution.contract_mapper import ContractMapper
from live_execution.db import LiveExecDB
from live_execution.hmm_regime_engine import HMMRegimeEngine
from live_execution.shortom_manager import ShortomManager
from live_execution.trade_manager import AutoTradeManager

logger = logging.getLogger("LiveExecRouter")
IST = pytz.timezone("Asia/Kolkata")

router = APIRouter()


def _is_enhance_window_open(now_ist: Optional[datetime] = None) -> bool:
    """Returns True when market is closed (< 09:00 IST or >= 16:00 IST, or weekend/holiday)."""
    now_dt = now_ist or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = IST.localize(now_dt)
    else:
        now_dt = now_dt.astimezone(IST)
    if now_dt.weekday() >= 5:
        return True
    try:
        is_hol, _ = ContractMapper.get_instance().is_market_holiday(now_dt.date())
        if is_hol:
            return True
    except Exception:
        pass
    t = now_dt.time()
    return t < dtime(9, 0) or t >= dtime(16, 0)


def _extract_admin_user(request: Request) -> Dict[str, Any]:
    """
    Strictly verifies Admin role on every page, API, and CSV download.
    Raises HTTP 403 Forbidden for guests, regular users, invalid tokens, or frozen accounts.
    """
    token = ""
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = (request.query_params.get("token") or "").strip()

    if not token:
        raise HTTPException(status_code=403, detail="403 Forbidden: Admin authentication required")

    payload = user_db.decode_access_token(token)
    if not payload:
        raise HTTPException(status_code=403, detail="403 Forbidden: Invalid or expired token")

    user_id = payload.get("sub") or payload.get("id")
    if user_id:
        frozen, reason = user_db.is_user_frozen(user_id)
        if frozen:
            raise HTTPException(status_code=403, detail=f"403 Forbidden: Account frozen ({reason})")

    if str(payload.get("role", "")).lower() != "admin":
        raise HTTPException(status_code=403, detail="403 Forbidden: Admin role required")

    return payload


def _today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _validate_date_str(val: Optional[str], fallback: str) -> str:
    if not val:
        return fallback
    try:
        datetime.strptime(val.strip(), "%Y-%m-%d")
        return val.strip()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid date format '{val}'. Expected YYYY-MM-DD.")


@router.get("/option-auto-trading", response_class=HTMLResponse)
async def option_auto_trading_page(request: Request):
    """Serves the Admin-Only Option Auto Trading Control Panel."""
    _extract_admin_user(request)
    html_file = TEMPLATES_DIR / "option_auto_trading.html"
    if not html_file.exists():
        raise HTTPException(status_code=500, detail="Option Auto Trading template missing")
    return HTMLResponse(content=html_file.read_text(encoding="utf-8"))


@router.get("/api/auto-trade/status")
async def get_auto_trade_status(request: Request):
    """Returns full live/paper switch status, daily P&L totals, settings, positions, signals & trades."""
    admin_user = _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    today = _today_ist()
    angel_cfg = AngelExecConfig()

    settings = db.get_settings()
    daily_pnl = db.get_daily_pnl_state(today)
    open_trades = db.get_open_trades()
    try:
        from live_execution.option_feed import OptionPremiumFeed
        from live_execution.trade_manager import AutoTradeManager
        feed = OptionPremiumFeed.get_instance()
        live_spot = float(getattr(AutoTradeManager.get_instance(), "_last_spot_price", 0.0) or 0.0)
        if live_spot <= 0.0:
            try:
                from engine.background_engine import BackgroundTradingEngine
                _bg_s = BackgroundTradingEngine.get_instance()
                if _bg_s is not None and not _bg_s.latest_df_5m.empty:
                    live_spot = float(_bg_s.latest_df_5m["close"].iloc[-1])
            except Exception:
                pass
        for ot in open_trades:
            if live_spot > 0.0:
                ot["live_spot"] = round(live_spot, 2)
            ltp = feed.get_option_ltp(ot.get("angel_symbol", ""), ot.get("angel_token", ""))
            if ltp is not None and ltp > 0:
                ot["live_ltp"] = round(float(ltp), 2)
                live_p = (float(ltp) - float(ot["entry_premium"])) * int(ot["quantity"])
                h_sym = str(ot.get("hedge_symbol") or "").strip()
                h_tok = str(ot.get("hedge_token") or "").strip()
                h_qty = int(ot.get("hedge_qty") or 0)
                h_ent = float(ot.get("hedge_entry_premium") or 0.0)
                if h_sym and h_tok and h_qty > 0:
                    h_ltp = feed.get_option_ltp(h_sym, h_tok)
                    if h_ltp is not None and h_ltp > 0:
                        live_p += (h_ent - float(h_ltp)) * h_qty
                ot["live_pnl"] = round(live_p, 2)
    except Exception:
        pass
    recent_trades = db.get_trades(date_from=today, date_to=today, limit=100)
    recent_signals = db.get_signals(date_from=today, date_to=today, limit=200)
    from live_execution.hmm_regime_engine import DOWN_REGIMES, GroupAHMMRegimeEngine, UP_REGIMES, consensus_bc_regime
    hmm_status = HMMRegimeEngine.get_instance().get_status()
    hmm_a_eng = GroupAHMMRegimeEngine.get_instance()
    hmm_a_map = hmm_a_eng.get_recent_regime_map()
    hmm_a_conf_map = hmm_a_eng.get_recent_conf_map()
    if not hmm_a_map and hmm_a_eng.is_loaded:
        try:
            from engine.background_engine import BackgroundTradingEngine
            _bg = BackgroundTradingEngine.get_instance()
            if _bg is not None and not _bg.latest_df_5m.empty and len(_bg.latest_df_5m) >= 340:
                hmm_a_eng.warmup(_bg.latest_df_5m)
                hmm_a_map = hmm_a_eng.get_recent_regime_map()
                hmm_a_conf_map = hmm_a_eng.get_recent_conf_map()
        except Exception:
            pass
    raw_recent = hmm_status.get("recent_24h") or db.get_hmm_regimes_24h()
    recent_regimes = []
    for _r in raw_recent:
        item = dict(_r)
        _ts_k = str(item.get("timestamp") or "")
        _old_lbl = str(item.get("regime_label") or "")
        _new_lbl = hmm_a_map.get(_ts_k, "")
        _comb = consensus_bc_regime(_old_lbl, _new_lbl)
        item["new_regime_label"] = _new_lbl
        item["new_confidence"] = hmm_a_conf_map.get(_ts_k)
        item["new_direction"] = HMMRegimeEngine.regime_direction(_new_lbl) if _new_lbl else ""
        item["combine_direction"] = "UP" if _comb in UP_REGIMES else ("DOWN" if _comb in DOWN_REGIMES else "-----")
        recent_regimes.append(item)
    contract_status = ContractMapper.get_instance().get_status()

    return JSONResponse(
        content={
            "status": "ok",
            "admin_username": admin_user.get("username", "admin"),
            "date": today,
            "ist_time": datetime.now(IST).strftime("%H:%M:%S"),
            "live_trading_on": db.get_live_switch(),
            "group_live_switches": db.get_group_live_switches(),
            "paused": bool(settings.get("paused", False)),
            "emergency_stopped": bool(settings.get("emergency_stopped", False)),
            "angel_configured": angel_cfg.is_configured,
            "enhance_controls_unlocked": _is_enhance_window_open(),
            "settings": settings,
            "daily_pnl": daily_pnl,
            "open_trades": open_trades,
            "recent_trades": recent_trades,
            "recent_signals": recent_signals,
            "recent_regimes": recent_regimes,
            "hmm_status": hmm_status,
            "contract_status": contract_status,
        }
    )


@router.post("/api/auto-trade/contracts/refresh")
async def refresh_contracts_endpoint(request: Request):
    """Refreshes Angel One NIFTY option instrument master (Admin-Only)."""
    _extract_admin_user(request)
    mapper = ContractMapper.get_instance()
    ok = mapper.refresh_instruments(force=True)
    if not ok:
        raise HTTPException(status_code=502, detail=f"Instrument refresh failed: {mapper.last_error}")
    return JSONResponse(content={"status": "ok", "contract_status": mapper.get_status()})


@router.get("/api/auto-trade/contracts/preview")
async def preview_contract_endpoint(
    request: Request,
    spot: Optional[float] = Query(default=None),
    direction: str = Query(default="UP"),
):
    """Previews the exact matched Angel One ATM option contract (Admin-Only)."""
    _extract_admin_user(request)
    mapper = ContractMapper.get_instance()
    if spot is None:
        try:
            from engine.background_engine import BackgroundTradingEngine
            eng = BackgroundTradingEngine.get_instance()
            with eng.state_lock:
                if not eng.latest_df_5m.empty:
                    spot = float(eng.latest_df_5m["close"].iloc[-1])
        except Exception:
            spot = None
    if spot is None or spot <= 0:
        raise HTTPException(status_code=400, detail="Provide ?spot=<nifty_price> or wait for 5m NIFTY cache")
    try:
        matched = mapper.resolve_contract(spot_price=spot, direction=direction)
        return JSONResponse(content={"status": "ok", "contract": matched.to_dict()})
    except Exception as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.post("/api/auto-trade/hmm/warmup")
async def warmup_hmm_endpoint(request: Request):
    """Triggers causal HMM warm-up on closed 5m candles from the live market engine (Admin-Only)."""
    _extract_admin_user(request)
    from engine.background_engine import BackgroundTradingEngine
    from temp_storage.cache_manager import sanitize_intraday_df

    eng = BackgroundTradingEngine.get_instance()
    with eng.state_lock:
        df_5m = eng.latest_df_5m.copy() if not eng.latest_df_5m.empty else None
    if df_5m is None or df_5m.empty:
        raise HTTPException(status_code=503, detail="5m candle cache is empty; cannot warm up HMM yet.")

    df_5m = sanitize_intraday_df(df_5m, "5m")
    # Exclude currently forming 5m bucket so only closed bars are evaluated
    now_ist = datetime.now(IST)
    curr_bucket = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
    closed_df = df_5m[df_5m.index < curr_bucket] if len(df_5m) > 0 else df_5m
    from live_execution.hmm_regime_engine import GroupAHMMRegimeEngine, HMMRegimeEngine
    added = HMMRegimeEngine.get_instance().warmup(closed_df, max_backfill_bars=75)
    added_a = GroupAHMMRegimeEngine.get_instance().warmup(closed_df)
    return JSONResponse(
        content={
            "status": "ok",
            "added_regimes": added,
            "group_a_warmup_bars": added_a,
            "hmm_status": HMMRegimeEngine.get_instance().get_status(),
            "hmm_a_health": GroupAHMMRegimeEngine.get_instance().is_healthy,
        }
    )


@router.post("/api/auto-trade/switch")
async def toggle_live_switch(request: Request, body: Dict[str, Any]):
    """
    Toggles 'Today's Live Trading: ON / OFF'.
    Requires explicit confirm=True when turning ON. Affects ONLY new entries.
    """
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    enabled = bool(body.get("enabled", False))
    confirmed = bool(body.get("confirm", False))

    if enabled and not confirmed:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required before turning Today's Live Trading ON.",
        )

    settings = db.get_settings()
    if enabled and settings.get("emergency_stopped"):
        raise HTTPException(
            status_code=400,
            detail="Emergency Stop is active. Clear Emergency Stop before enabling Live Trading.",
        )

    new_state = db.set_live_switch(enabled)
    db.log_signal(
        {
            "source": "ADMIN_CONTROL",
            "direction_or_regime": "SWITCH_ON" if new_state else "SWITCH_OFF",
            "nifty_price": 0.0,
            "switch_status": "ON" if new_state else "OFF",
            "action": "recorded",
            "reason": f"Admin turned Today's Live Trading {'ON' if new_state else 'OFF'}",
        }
    )
    return JSONResponse(content={
        "status": "ok",
        "live_trading_on": new_state,
        "group_live_switches": db.get_group_live_switches(),
    })


@router.post("/api/auto-trade/group-switch")
async def toggle_group_live_switch(request: Request, body: Dict[str, Any]):
    """Toggles Live Trading ON/OFF for an individual group (GROUP_A, GROUP_B, or GROUP_C)."""
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    grp = str(body.get("group") or "").strip().upper()
    if grp not in ("GROUP_A", "GROUP_B", "GROUP_C"):
        raise HTTPException(status_code=400, detail="group must be GROUP_A, GROUP_B, or GROUP_C")
    enabled = bool(body.get("enabled", False))
    confirmed = bool(body.get("confirm", False))
    if enabled and not confirmed:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required before turning group Live Trading ON.")
    settings = db.get_settings()
    if enabled and settings.get("emergency_stopped"):
        raise HTTPException(status_code=400, detail="Emergency Stop is active. Clear Emergency Stop first.")
    switches = db.set_group_live_switch(grp, enabled)
    db.log_signal({
        "source": "ADMIN_CONTROL",
        "direction_or_regime": f"{grp}_SWITCH_{'ON' if enabled else 'OFF'}",
        "nifty_price": 0.0,
        "switch_status": "ON" if db.get_live_switch() else "OFF",
        "action": "recorded",
        "reason": f"Admin turned {grp} Live Trading {'ON' if enabled else 'OFF'}",
    })
    return JSONResponse(content={
        "status": "ok",
        "live_trading_on": db.get_live_switch(),
        "group_live_switches": switches,
    })


@router.post("/api/auto-trade/pause")
async def pause_new_entries(request: Request):
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    settings = db.update_settings({"paused": True})
    return JSONResponse(content={"status": "ok", "paused": bool(settings["paused"])})


@router.post("/api/auto-trade/resume")
async def resume_new_entries(request: Request):
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    settings = db.update_settings({"paused": False, "emergency_stopped": False})
    return JSONResponse(
        content={
            "status": "ok",
            "paused": bool(settings["paused"]),
            "emergency_stopped": bool(settings["emergency_stopped"]),
        }
    )


@router.post("/api/auto-trade/emergency-stop")
async def trigger_emergency_stop(request: Request):
    """
    Blocks all new entries immediately and sets Live Trading OFF.
    If close_open=True (default), also market-exits all open LIVE & PAPER positions.
    """
    _extract_admin_user(request)
    close_open = True
    try:
        body = await request.json()
        if isinstance(body, dict) and "close_open" in body:
            close_open = bool(body["close_open"])
    except Exception:
        pass

    db = LiveExecDB.get_instance()
    db.set_live_switch(False)
    settings = db.update_settings({"emergency_stopped": True, "paused": True})
    exit_res = {"closed": 0, "failed": 0}
    if close_open:
        exit_res = AutoTradeManager.get_instance().force_exit_all(reason="EMERGENCY_STOP")
    db.log_signal(
        {
            "source": "ADMIN_CONTROL",
            "direction_or_regime": "EMERGENCY_STOP",
            "nifty_price": 0.0,
            "switch_status": "OFF",
            "action": "recorded",
            "reason": f"Emergency Stop triggered (close_open={close_open}, closed={exit_res['closed']}, failed={exit_res['failed']})",
        }
    )
    return JSONResponse(
        content={
            "status": "ok",
            "emergency_stopped": bool(settings["emergency_stopped"]),
            "live_trading_on": False,
            "force_exit": exit_res,
        }
    )


@router.post("/api/auto-trade/trades/{trade_id}/exit")
async def manual_exit_trade(trade_id: str, request: Request):
    """Manually exits a single OPEN LIVE or PAPER trade from the Admin UI."""
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    open_trades = db.get_open_trades()
    target = next((t for t in open_trades if t["trade_id"] == trade_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Open trade '{trade_id}' not found")

    ok = AutoTradeManager.get_instance().exit_trade(target, exit_reason="MANUAL_ADMIN_EXIT")
    if not ok:
        raise HTTPException(status_code=502, detail=f"Failed to exit trade '{trade_id}' on Angel One")
    return JSONResponse(content={"status": "ok", "trade_id": trade_id, "exit_reason": "MANUAL_ADMIN_EXIT"})


@router.get("/api/auto-trade/check-margin")
async def check_auto_trade_margin(request: Request, min_required: float = Query(default=100000.0)):
    """Checks live Angel One available F&O margin against min_required."""
    _extract_admin_user(request)
    from live_execution.angel_executor import AngelOrderExecutor
    m_ok, avail_cash, m_err = AngelOrderExecutor.get_instance().check_available_margin(float(min_required))
    return JSONResponse(
        content={
            "ok": bool(m_ok),
            "available_cash": round(float(avail_cash), 2),
            "min_required": float(min_required),
            "error": str(m_err or ""),
        }
    )


@router.post("/api/auto-trade/settings")
async def save_auto_trade_settings(request: Request, body: Dict[str, Any]):
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()

    validated: Dict[str, Any] = {}
    int_positive_fields = (
        "lots",
        "group_a_lots",
        "group_a_max_open",
        "group_b_lots",
        "group_b_max_open",
        "group_c_lots",
        "group_c_max_open",
    )
    int_nonneg_fields = ("max_trades_per_day", "max_sl_per_group_per_day", "group_c_cooldown_bars")
    float_positive_fields = (
        "group_a_target",
        "group_a_hard_sl",
        "group_b_target",
        "group_b_candle_sl",
        "group_b_hard_sl",
        "group_c_target",
        "group_c_hard_sl",
        "daily_profit_limit",
        "daily_loss_limit",
    )
    float_nonneg_fields = (
        "group_a_tsl_activate",
        "group_a_tsl_trail",
        "group_b_tsl_activate",
        "group_b_tsl_trail",
        "group_c_tsl_activate",
        "group_c_tsl_trail",
        "post_tp_trail",
    )

    for f in int_positive_fields:
        if f in body:
            val = int(body[f])
            if val < 1 or val > 50:
                raise HTTPException(status_code=400, detail=f"{f} must be between 1 and 50")
            validated[f] = val

    for f in int_nonneg_fields:
        if f in body:
            val = int(body[f])
            if val < 0:
                raise HTTPException(status_code=400, detail=f"{f} cannot be negative (0 = Unlimited)")
            validated[f] = val

    for f in float_positive_fields:
        if f in body:
            val = float(body[f])
            if val <= 0:
                raise HTTPException(status_code=400, detail=f"{f} must be greater than 0")
            validated[f] = round(val, 2)

    for f in float_nonneg_fields:
        if f in body:
            val = float(body[f])
            if val < 0:
                raise HTTPException(status_code=400, detail=f"{f} cannot be negative (0 = OFF)")
            validated[f] = round(val, 2)

    cur_settings = db.get_settings()
    enhance_changed = False
    if "enhance_distup_plus1" in body and bool(body["enhance_distup_plus1"]) != bool(cur_settings.get("enhance_distup_plus1", False)):
        enhance_changed = True
    if "enhance_vix_strike" in body and bool(body["enhance_vix_strike"]) != bool(cur_settings.get("enhance_vix_strike", False)):
        enhance_changed = True
    if "use_broker_sl" in body and bool(body["use_broker_sl"]) != bool(cur_settings.get("use_broker_sl", False)):
        enhance_changed = True
    if "broker_sl_delta" in body and round(float(body["broker_sl_delta"]), 2) != round(float(cur_settings.get("broker_sl_delta", 0.55) or 0.55), 2):
        enhance_changed = True

    if enhance_changed and not _is_enhance_window_open():
        raise HTTPException(
            status_code=400,
            detail="Enhance & Broker SL controls can only be changed when market is closed (before 09:00 IST or after 16:00 IST).",
        )

    if "enhance_distup_plus1" in body:
        turn_on_enh1 = bool(body["enhance_distup_plus1"])
        if turn_on_enh1 and not bool(cur_settings.get("enhance_distup_plus1", False)):
            from live_execution.angel_executor import AngelOrderExecutor
            m_ok, avail_cash, m_err = AngelOrderExecutor.get_instance().check_available_margin(100000.0)
            if not m_ok:
                raise HTTPException(
                    status_code=400,
                    detail=f"Minimum ₹1,00,000 Angel One balance required to enable Enhance 1 (+1 Lot) (current: ₹{avail_cash:,.2f}; {m_err})",
                )
        validated["enhance_distup_plus1"] = turn_on_enh1

    if "enhance_vix_strike" in body:
        turn_on_vix = bool(body["enhance_vix_strike"])
        if turn_on_vix and not bool(cur_settings.get("enhance_vix_strike", False)):
            from live_execution.angel_executor import AngelOrderExecutor
            m_ok, avail_cash, m_err = AngelOrderExecutor.get_instance().check_available_margin(300000.0)
            if not m_ok:
                raise HTTPException(
                    status_code=400,
                    detail=f"Minimum ₹3,00,000 Angel One balance required to enable VIX Strike Engine (current: ₹{avail_cash:,.2f}; {m_err})",
                )
        validated["enhance_vix_strike"] = turn_on_vix

    if "use_broker_sl" in body:
        validated["use_broker_sl"] = bool(body["use_broker_sl"])

    if "broker_sl_delta" in body:
        d_val = round(float(body["broker_sl_delta"]), 2)
        if d_val < 0.30 or d_val > 1.20:
            raise HTTPException(status_code=400, detail="broker_sl_delta must be between 0.30 and 1.20")
        validated["broker_sl_delta"] = d_val

    updated = db.update_settings(validated)
    return JSONResponse(content={"status": "ok", "settings": updated})


@router.post("/api/auto-trade/settings/reset")
async def reset_auto_trade_settings(request: Request):
    """Resets Admin Risk & Strategy Settings back to original DEFAULT_SETTINGS (Admin-Only)."""
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    updated = db.update_settings(DEFAULT_SETTINGS)
    return JSONResponse(content={"status": "ok", "settings": updated})


@router.get("/api/auto-trade/download/transactions")
async def download_transactions_csv(
    request: Request,
    date: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
):
    """Downloads Trade CSV for today, a single date, or a date range (Admin-Only)."""
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    today = _today_ist()
    if date:
        d1 = _validate_date_str(date, today)
        d2 = d1
    else:
        d1 = _validate_date_str(date_from, today)
        d2 = _validate_date_str(date_to, d1)
    if d2 < d1:
        d1, d2 = d2, d1

    csv_text = db.export_trades_csv_text(d1, d2)
    fname = f"option_transactions_{d1}.csv" if d1 == d2 else f"option_transactions_{d1}_to_{d2}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/api/auto-trade/download/signals")
async def download_signals_csv(
    request: Request,
    date: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
):
    """Downloads Signal CSV (including ignored/cancelled signals) for today, single date, or range (Admin-Only)."""
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    today = _today_ist()
    if date:
        d1 = _validate_date_str(date, today)
        d2 = d1
    else:
        d1 = _validate_date_str(date_from, today)
        d2 = _validate_date_str(date_to, d1)
    if d2 < d1:
        d1, d2 = d2, d1

    csv_text = db.export_signals_csv_text(d1, d2)
    fname = f"option_signals_{d1}.csv" if d1 == d2 else f"option_signals_{d1}_to_{d2}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# =============================================================================
# SHORTOM ISOLATED API ENDPOINTS (Admin-Only)
# =============================================================================

@router.get("/api/auto-trade/shortom/state")
async def get_shortom_state(request: Request):
    """Returns isolated Shortom strategy state, settings, CPR preview, and trades."""
    _extract_admin_user(request)
    return JSONResponse(ShortomManager.get_instance().get_dashboard_state())


@router.post("/api/auto-trade/shortom/live-switch")
async def toggle_shortom_live_switch(request: Request):
    """Toggles Shortom Live Trading: ON / OFF independently of PF9_4."""
    _extract_admin_user(request)
    body = await request.json()
    enabled = bool(body.get("enabled", False))
    confirmed = bool(body.get("confirmed", False))
    if enabled and not confirmed:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required before turning Shortom Live Trading ON.",
        )
    db = LiveExecDB.get_instance()
    new_state = db.set_shortom_live_enabled(enabled)
    return JSONResponse({"shortom_live_on": new_state})


@router.post("/api/auto-trade/shortom/settings")
async def save_shortom_settings(request: Request):
    """Updates Shortom strategy settings (no daily limits)."""
    _extract_admin_user(request)
    body = await request.json()
    updates: Dict[str, Any] = {}
    if "lots" in body:
        updates["lots"] = max(1, min(50, int(body["lots"])))
    if "cpr_threshold_pct" in body:
        updates["cpr_threshold_pct"] = max(0.0, float(body["cpr_threshold_pct"]))
    if "combined_sl_rupees" in body:
        updates["combined_sl_rupees"] = max(100.0, float(body["combined_sl_rupees"]))
    for tk in ("entry_start_time", "entry_end_time", "force_exit_time"):
        if tk in body and isinstance(body[tk], str) and ":" in body[tk]:
            updates[tk] = body[tk].strip()
    if "paused" in body:
        updates["paused"] = bool(body["paused"])
    if "emergency_stopped" in body:
        updates["emergency_stopped"] = bool(body["emergency_stopped"])

    saved = LiveExecDB.get_instance().update_shortom_settings(updates)
    return JSONResponse({"status": "saved", "settings": saved})


@router.post("/api/auto-trade/shortom/settings/reset")
async def reset_shortom_settings(request: Request):
    """Resets Shortom settings to defaults."""
    _extract_admin_user(request)
    saved = LiveExecDB.get_instance().reset_shortom_settings()
    return JSONResponse({"status": "reset", "settings": saved})


@router.post("/api/auto-trade/shortom/pause")
async def toggle_shortom_pause(request: Request):
    """Pauses or resumes Shortom daily entries."""
    _extract_admin_user(request)
    body = await request.json()
    paused = bool(body.get("paused", False))
    updates: Dict[str, Any] = {"paused": paused}
    if not paused:
        updates["emergency_stopped"] = False
    saved = LiveExecDB.get_instance().update_shortom_settings(updates)
    return JSONResponse({"status": "ok", "settings": saved})


@router.post("/api/auto-trade/shortom/emergency-stop")
async def trigger_shortom_emergency_stop(request: Request):
    """Turns Shortom Live OFF, pauses Shortom, and closes any open Shortom straddle."""
    _extract_admin_user(request)
    closed = ShortomManager.get_instance().emergency_stop_all()
    return JSONResponse({"status": "stopped", "closed_count": closed})


@router.post("/api/auto-trade/shortom/close-trade/{trade_id}")
async def close_shortom_trade(trade_id: str, request: Request):
    """Manually closes an open Shortom straddle."""
    _extract_admin_user(request)
    closed = ShortomManager.get_instance().manual_close_trade(trade_id, reason="MANUAL_CLOSE")
    if not closed:
        raise HTTPException(status_code=404, detail="Open Shortom trade not found")
    return JSONResponse({"status": "closed", "trade": closed})


@router.get("/api/auto-trade/shortom/download/transactions")
async def download_shortom_transactions_csv(
    request: Request,
    date: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
):
    """Downloads Shortom Transactions CSV for today, single date, or date range (Admin-Only)."""
    _extract_admin_user(request)
    today = _today_ist()
    if date:
        d1 = _validate_date_str(date, today)
        d2 = d1
    else:
        d1 = _validate_date_str(date_from, today)
        d2 = _validate_date_str(date_to, d1)
    if d2 < d1:
        d1, d2 = d2, d1
    csv_text = LiveExecDB.get_instance().export_shortom_trades_csv_text(d1, d2)
    fname = f"shortom_transactions_{d1}.csv" if d1 == d2 else f"shortom_transactions_{d1}_to_{d2}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/api/auto-trade/shortom/download/signals")
async def download_shortom_signals_csv(
    request: Request,
    date: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
):
    """Downloads Shortom Signals CSV (including SKIPPED CPR days) (Admin-Only)."""
    _extract_admin_user(request)
    today = _today_ist()
    if date:
        d1 = _validate_date_str(date, today)
        d2 = d1
    else:
        d1 = _validate_date_str(date_from, today)
        d2 = _validate_date_str(date_to, d1)
    if d2 < d1:
        d1, d2 = d2, d1
    csv_text = LiveExecDB.get_instance().export_shortom_signals_csv_text(d1, d2)
    fname = f"shortom_signals_{d1}.csv" if d1 == d2 else f"shortom_signals_{d1}_to_{d2}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


def _fetch_angel_cash_safe() -> Optional[float]:
    try:
        from live_execution.angel_executor import AngelOrderExecutor
        ok, avail, _ = AngelOrderExecutor.get_instance().check_available_margin(0.0)
        if ok or avail > 0:
            return float(avail)
    except Exception:
        pass
    return None


@router.get("/api/auto-trade/capital-summary")
async def get_capital_summary(request: Request, sync_angel: int = Query(0)):
    """Returns capital manager state, Angel One cash, open positions, withdrawal ledger & pending tasks (Admin-Only)."""
    _extract_admin_user(request)
    db = LiveExecDB.get_instance()
    st = db.get_capital_state()
    angel_cash = None
    if sync_angel == 1 or not st.get("last_sync_at"):
        angel_cash = _fetch_angel_cash_safe()
    summary = db.evaluate_capital_and_tasks(angel_cash=angel_cash)
    return JSONResponse(content={"status": "ok", **summary})


@router.post("/api/auto-trade/capital-task/action")
async def act_on_capital_task(request: Request):
    """Completes (applies lot/C-live/withdrawal sync) or dismisses a pending capital manager task (Admin-Only)."""
    _extract_admin_user(request)
    body = await request.json()
    task_id = str(body.get("task_id") or "").strip()
    action = str(body.get("action") or "").upper().strip()
    if not task_id or action not in ("COMPLETE", "DISMISS"):
        raise HTTPException(status_code=400, detail="Valid task_id and action (COMPLETE/DISMISS) required")
    angel_cash_after = _fetch_angel_cash_safe() if action == "COMPLETE" else None
    try:
        summary = LiveExecDB.get_instance().resolve_capital_task(task_id, action, angel_cash_after=angel_cash_after)
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))
    return JSONResponse(content={"status": "ok", **summary})


@router.post("/api/auto-trade/capital-start")
async def update_capital_start(request: Request):
    """Updates starting capital baseline (default ₹34,999) (Admin-Only)."""
    _extract_admin_user(request)
    body = await request.json()
    amt = float(body.get("start_capital", 34999.0))
    db = LiveExecDB.get_instance()
    db.update_start_capital(amt)
    summary = db.evaluate_capital_and_tasks(angel_cash=None)
    return JSONResponse(content={"status": "ok", **summary})

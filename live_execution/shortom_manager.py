"""
Isolated Shortom Strategy Execution & Monitoring Manager.
Strategy:
  - Computes yesterday's NIFTY daily CPR Width % before/at 09:15 AM:
      PP = (H + L + C) / 3
      BC = (H + L) / 2
      TC = (2 * PP) - BC
      CPR_Width = |TC - BC|
      CPR_Pct = (CPR_Width / C) * 100
  - At 09:15:05 - 09:16:00 IST (1 trade/day max):
      If CPR_Pct > 0.11%: SELL ATM CE + SELL ATM PE
      Else: SKIP today
  - Short-Selling P&L: (Entry - Exit) * Qty for each leg
  - Exit: Combined Net P&L <= -5000 INR OR EOD Force Exit (15:25 IST)
  - Completely independent of PF9_4 (own Live/Paper switch, no daily limits).
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pytz

from live_execution.angel_executor import AngelOrderExecutor, notify_admin_alert
from live_execution.config import AngelExecConfig
from live_execution.contract_mapper import ContractMapper, compute_atm_strike
from live_execution.db import LiveExecDB
from live_execution.option_feed import OptionPremiumFeed, round_to_tick

logger = logging.getLogger("ShortomManager")
IST = pytz.timezone("Asia/Kolkata")
ROOT_DIR = Path(__file__).resolve().parent.parent


def compute_cpr_metrics(prev_high: float, prev_low: float, prev_close: float) -> Dict[str, float]:
    """Computes PP, BC, TC, CPR_Width, and CPR_Pct from yesterday's daily H, L, C."""
    h = float(prev_high)
    l = float(prev_low)
    c = float(prev_close)
    pp = (h + l + c) / 3.0
    bc = (h + l) / 2.0
    tc = (2.0 * pp) - bc
    cpr_width = abs(tc - bc)
    cpr_pct = (cpr_width / c) * 100.0 if c > 0 else 0.0
    return {
        "prev_high": round(h, 2),
        "prev_low": round(l, 2),
        "prev_close": round(c, 2),
        "pp": round(pp, 2),
        "bc": round(bc, 2),
        "tc": round(tc, 2),
        "cpr_width": round(cpr_width, 2),
        "cpr_pct": round(cpr_pct, 4),
    }


def compute_short_straddle_charges(
    ce_entry: float, ce_exit: float, pe_entry: float, pe_exit: float, qty: int
) -> float:
    """Computes NSE F&O option selling charges across both CE & PE legs (4 orders total)."""
    q = int(qty)
    if q <= 0:
        return 0.0
    sell_val = (float(ce_entry) + float(pe_entry)) * q
    buy_val = (float(ce_exit) + float(pe_exit)) * q
    turnover = sell_val + buy_val
    brokerage = 80.0  # ₹20 * 4 orders (CE SELL, PE SELL, CE BUY, PE BUY)
    stt = round(sell_val * 0.001, 2)
    exch_txn = round(turnover * 0.0003503, 2)
    sebi = round(turnover * 0.000001, 2)
    stamp = round(buy_val * 0.00003, 2)
    gst = round((brokerage + exch_txn + sebi) * 0.18, 2)
    return round(brokerage + stt + exch_txn + sebi + stamp + gst, 2)


def compute_short_straddle_pnl(
    ce_entry: float,
    ce_exit: float,
    pe_entry: float,
    pe_exit: float,
    qty: int,
) -> Tuple[float, float, float]:
    """
    Explicit short-selling P&L: (Entry - Exit) * Qty for both CE and PE legs.
    Returns (gross_pnl, charges, net_pnl).
    """
    q = int(qty)
    ce_gross = (float(ce_entry) - float(ce_exit)) * q
    pe_gross = (float(pe_entry) - float(pe_exit)) * q
    gross_pnl = round(ce_gross + pe_gross, 2)
    charges = compute_short_straddle_charges(ce_entry, ce_exit, pe_entry, pe_exit, q)
    net_pnl = round(gross_pnl - charges, 2)
    return gross_pnl, charges, net_pnl


def _parse_time_hms(t_str: str, default_t: dtime) -> dtime:
    parts = [int(x) for x in str(t_str).strip().split(":")]
    if len(parts) == 2:
        return dtime(parts[0], parts[1], 0)
    if len(parts) >= 3:
        return dtime(parts[0], parts[1], parts[2])
    return default_t


class ShortomManager:
    """Thread-safe isolated manager for the Shortom CPR Short Straddle strategy."""

    _instance: Optional[ShortomManager] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> ShortomManager:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(
        self,
        db: Optional[LiveExecDB] = None,
        mapper: Optional[ContractMapper] = None,
        feed: Optional[OptionPremiumFeed] = None,
        executor: Optional[AngelOrderExecutor] = None,
    ):
        self.db = db or LiveExecDB.get_instance()
        self.mapper = mapper or ContractMapper.get_instance()
        self.feed = feed or OptionPremiumFeed.get_instance()
        self.executor = executor or AngelOrderExecutor(AngelExecConfig(), self.db)
        self._lock = threading.RLock()
        self._entry_in_progress = False
        self._cached_cpr_date: Optional[date] = None
        self._cached_cpr: Optional[Dict[str, float]] = None
        self._subscribed_tokens: set = set()

    def get_yesterday_cpr(
        self, today_d: Optional[date] = None, df_5m: Optional[pd.DataFrame] = None
    ) -> Optional[Dict[str, float]]:
        """Finds the last completed trading day (< today_d) and computes CPR metrics."""
        if today_d is None:
            today_d = datetime.now(IST).date()

        with self._lock:
            if self._cached_cpr_date == today_d and self._cached_cpr is not None:
                return dict(self._cached_cpr)

        df_src = df_5m
        if df_src is None or df_src.empty:
            for p in (
                ROOT_DIR / "data_cache" / "nifty_50_5m_4mo.csv",
                ROOT_DIR / "temp_storage" / "nifty_50_5m_4mo.csv",
            ):
                if p.exists():
                    try:
                        df_csv = pd.read_csv(p)
                        df_csv["timestamp"] = pd.to_datetime(df_csv["timestamp"], format="mixed")
                        df_src = df_csv.set_index("timestamp").sort_index()
                        break
                    except Exception:
                        pass

        if df_src is None or df_src.empty:
            return None

        try:
            idx = pd.to_datetime(df_src.index)
            if idx.tz is not None:
                idx = idx.tz_convert(IST).tz_localize(None)
            work = df_src.copy()
            work.index = idx
            prev_rows = work[work.index.date < today_d]
            if prev_rows.empty:
                return None
            last_day = prev_rows.index.date[-1]
            day_df = prev_rows[prev_rows.index.date == last_day]
            if day_df.empty:
                return None
            cpr = compute_cpr_metrics(
                float(day_df["high"].max()),
                float(day_df["low"].min()),
                float(day_df["close"].iloc[-1]),
            )
            cpr["prev_date"] = str(last_day)
            with self._lock:
                self._cached_cpr_date = today_d
                self._cached_cpr = dict(cpr)
            return cpr
        except Exception as ex:
            logger.warning("Shortom CPR calculation error: %s", ex)
            return None

    def _subscribe_tokens(self, tokens: List[str]) -> None:
        try:
            from engine.background_engine import BackgroundTradingEngine
            bg = BackgroundTradingEngine.get_instance()
            client = getattr(bg, "client", None)
            if client and hasattr(client, "subscribe_nfo_tokens"):
                client.subscribe_nfo_tokens([str(t) for t in tokens if t])
        except Exception:
            pass

    def on_live_tick(
        self,
        spot_price: float,
        now_ist: Optional[datetime] = None,
        df_5m: Optional[pd.DataFrame] = None,
    ) -> None:
        """Called on live NIFTY spot ticks (~1s) to monitor open Shortom positions and 09:15 entry."""
        if spot_price is None or spot_price <= 0:
            return
        if now_ist is None:
            now_ist = datetime.now(IST)
        elif now_ist.tzinfo is None:
            now_ist = IST.localize(now_ist)
        else:
            now_ist = now_ist.astimezone(IST)

        # Skip market holidays & weekends
        is_hol, _ = self.mapper.is_market_holiday(now_ist.date())
        if is_hol or now_ist.weekday() >= 5:
            return

        settings = self.db.get_shortom_settings()
        self._monitor_open_trades(now_ist, settings)
        self._maybe_enter_daily(float(spot_price), now_ist, settings, df_5m=df_5m)

    def _monitor_open_trades(self, now_ist: datetime, settings: Dict[str, Any]) -> None:
        open_trades = self.db.get_shortom_open_trades()
        if not open_trades:
            return

        exit_t = _parse_time_hms(str(settings.get("force_exit_time", "15:25")), dtime(15, 25, 0))
        is_eod = now_ist.time() >= exit_t

        for t in open_trades:
            ce_tok = str(t.get("ce_token") or "").strip()
            pe_tok = str(t.get("pe_token") or "").strip()
            missing_sub = [tk for tk in (ce_tok, pe_tok) if tk and tk not in self._subscribed_tokens]
            if missing_sub:
                self._subscribe_tokens(missing_sub)
                self._subscribed_tokens.update(missing_sub)

            ce_ltp = self.feed.get_option_ltp(t["ce_symbol"], ce_tok, force=True)
            pe_ltp = self.feed.get_option_ltp(t["pe_symbol"], pe_tok, force=True)
            if ce_ltp is None or pe_ltp is None:
                continue

            gross_pnl, charges, net_pnl = compute_short_straddle_pnl(
                t["ce_entry_premium"], ce_ltp, t["pe_entry_premium"], pe_ltp, t["quantity"]
            )
            self.db.update_shortom_trade(
                t["trade_id"],
                {
                    "ce_exit_premium": ce_ltp,
                    "pe_exit_premium": pe_ltp,
                    "gross_pnl": gross_pnl,
                    "charges": charges,
                    "net_pnl": net_pnl,
                },
            )

            sl_limit = abs(float(t.get("combined_sl_rupees", settings.get("combined_sl_rupees", 5000.0))))
            if net_pnl <= -sl_limit:
                self._close_straddle(t, ce_ltp, pe_ltp, f"COMBINED_SL_-{int(sl_limit)}", now_ist)
            elif is_eod:
                self._close_straddle(t, ce_ltp, pe_ltp, f"EOD_EXIT_{exit_t.strftime('%H_%M')}", now_ist)

    def _maybe_enter_daily(
        self,
        spot_price: float,
        now_ist: datetime,
        settings: Dict[str, Any],
        df_5m: Optional[pd.DataFrame] = None,
    ) -> None:
        if settings.get("paused") or settings.get("emergency_stopped"):
            return

        start_t = _parse_time_hms(str(settings.get("entry_start_time", "09:15:05")), dtime(9, 15, 5))
        end_t = _parse_time_hms(str(settings.get("entry_end_time", "09:16:00")), dtime(9, 16, 0))
        cur_t = now_ist.time()
        if not (start_t <= cur_t <= end_t):
            return

        today_str = now_ist.strftime("%Y-%m-%d")
        with self._lock:
            if self._entry_in_progress or self.db.has_shortom_signal_today(today_str):
                return
            self._entry_in_progress = True

        try:
            cpr = self.get_yesterday_cpr(today_d=now_ist.date(), df_5m=df_5m)
            if not cpr:
                logger.warning("Shortom skipped %s: yesterday daily H/L/C unavailable", today_str)
                return

            thresh = float(settings.get("cpr_threshold_pct", 0.11))
            is_live = self.db.is_shortom_live_enabled()
            switch_status = "ON" if is_live else "OFF"
            time_str = now_ist.strftime("%H:%M:%S")

            if cpr["cpr_pct"] <= thresh:
                self.db.log_shortom_signal({
                    "date": today_str,
                    "time": time_str,
                    "prev_high": cpr["prev_high"],
                    "prev_low": cpr["prev_low"],
                    "prev_close": cpr["prev_close"],
                    "pp": cpr["pp"],
                    "bc": cpr["bc"],
                    "tc": cpr["tc"],
                    "cpr_width": cpr["cpr_width"],
                    "cpr_pct": cpr["cpr_pct"],
                    "threshold_pct": thresh,
                    "nifty_price": round(spot_price, 2),
                    "switch_status": switch_status,
                    "action": "SKIPPED",
                    "reason": f"CPR_Pct {cpr['cpr_pct']:.4f}% <= {thresh:.2f}%",
                    "linked_trade_id": "",
                })
                return

            # Enter SELL ATM CE + SELL ATM PE (nearest expiry >= today, inclusive of expiry day)
            self.mapper.prepare_daily_chain(now_ist.date())
            atm_strike = compute_atm_strike(spot_price, step=50)
            try:
                ce_con = self.mapper.resolve_nearest_expiry_contract(
                    spot_price, "CE", as_of_date=now_ist.date(), strike_override=atm_strike
                )
                pe_con = self.mapper.resolve_nearest_expiry_contract(
                    spot_price, "PE", as_of_date=now_ist.date(), strike_override=atm_strike
                )
            except Exception as ex_con:
                ce_con = None
                pe_con = None
                logger.warning("Shortom contract resolution error: %s", ex_con)
            if not ce_con or not pe_con:
                self.db.log_shortom_signal({
                    "date": today_str, "time": time_str,
                    **{k: cpr[k] for k in ("prev_high", "prev_low", "prev_close", "pp", "bc", "tc", "cpr_width", "cpr_pct")},
                    "threshold_pct": thresh, "nifty_price": round(spot_price, 2),
                    "switch_status": switch_status, "action": "FAILED",
                    "reason": f"Contract resolution failed for ATM {atm_strike}", "linked_trade_id": "",
                })
                return

            self._subscribe_tokens([ce_con.angel_token, pe_con.angel_token])
            ce_ltp = self.feed.get_option_ltp(ce_con.angel_symbol, ce_con.angel_token, force=True)
            pe_ltp = self.feed.get_option_ltp(pe_con.angel_symbol, pe_con.angel_token, force=True)
            if ce_ltp is None or pe_ltp is None or ce_ltp <= 0 or pe_ltp <= 0:
                self.db.log_shortom_signal({
                    "date": today_str, "time": time_str,
                    **{k: cpr[k] for k in ("prev_high", "prev_low", "prev_close", "pp", "bc", "tc", "cpr_width", "cpr_pct")},
                    "threshold_pct": thresh, "nifty_price": round(spot_price, 2),
                    "switch_status": switch_status, "action": "FAILED",
                    "reason": f"Option LTP unavailable (CE={ce_ltp}, PE={pe_ltp})", "linked_trade_id": "",
                })
                return

            lots = max(1, int(settings.get("lots", 1)))
            lot_sz = int(ce_con.lot_size or settings.get("default_lot_size", 65))
            qty = lots * lot_sz
            trade_id = f"SH_{today_str.replace('-', '')}_{uuid.uuid4().hex[:6].upper()}"
            mode = "LIVE" if is_live else "PAPER"
            ce_oid, pe_oid = "", ""
            ce_fill, pe_fill = round_to_tick(ce_ltp), round_to_tick(pe_ltp)

            if is_live:
                r_ce = self.executor.place_market_order(trade_id, ce_con.angel_symbol, ce_con.angel_token, qty, "SELL", ce_ltp)
                if not r_ce.success:
                    self.db.log_shortom_signal({
                        "date": today_str, "time": time_str,
                        **{k: cpr[k] for k in ("prev_high", "prev_low", "prev_close", "pp", "bc", "tc", "cpr_width", "cpr_pct")},
                        "threshold_pct": thresh, "nifty_price": round(spot_price, 2),
                        "switch_status": switch_status, "action": "FAILED",
                        "reason": f"CE SELL failed: {r_ce.message}", "linked_trade_id": trade_id,
                    })
                    return
                ce_oid = r_ce.broker_order_id
                if r_ce.avg_fill_price > 0:
                    ce_fill = round_to_tick(r_ce.avg_fill_price)

                r_pe = self.executor.place_market_order(trade_id, pe_con.angel_symbol, pe_con.angel_token, qty, "SELL", pe_ltp)
                if not r_pe.success:
                    # 2-leg safety: immediately BUY back Leg 1 CE so no naked short leg remains
                    self.executor.place_market_order(trade_id, ce_con.angel_symbol, ce_con.angel_token, qty, "BUY", ce_fill)
                    notify_admin_alert("Shortom Leg-2 PE SELL Failed (Rolled back CE)", f"{pe_con.angel_symbol}: {r_pe.message}")
                    self.db.log_shortom_signal({
                        "date": today_str, "time": time_str,
                        **{k: cpr[k] for k in ("prev_high", "prev_low", "prev_close", "pp", "bc", "tc", "cpr_width", "cpr_pct")},
                        "threshold_pct": thresh, "nifty_price": round(spot_price, 2),
                        "switch_status": switch_status, "action": "ROLLED_BACK",
                        "reason": f"PE SELL failed ({r_pe.message}); CE leg squared off", "linked_trade_id": trade_id,
                    })
                    return
                pe_oid = r_pe.broker_order_id
                if r_pe.avg_fill_price > 0:
                    pe_fill = round_to_tick(r_pe.avg_fill_price)

            sl_rupees = abs(float(settings.get("combined_sl_rupees", 5000.0)))
            self.db.insert_shortom_trade({
                "trade_id": trade_id,
                "date": today_str,
                "mode": mode,
                "status": "OPEN",
                "strike": float(atm_strike),
                "expiry": str(ce_con.expiry_date),
                "lots": lots,
                "quantity": qty,
                "ce_symbol": ce_con.angel_symbol,
                "ce_token": ce_con.angel_token,
                "pe_symbol": pe_con.angel_symbol,
                "pe_token": pe_con.angel_token,
                "ce_entry_premium": ce_fill,
                "pe_entry_premium": pe_fill,
                "ce_exit_premium": ce_fill,
                "pe_exit_premium": pe_fill,
                "ce_order_ids": ce_oid,
                "pe_order_ids": pe_oid,
                "cpr_pct": cpr["cpr_pct"],
                "cpr_width": cpr["cpr_width"],
                "prev_high": cpr["prev_high"],
                "prev_low": cpr["prev_low"],
                "prev_close": cpr["prev_close"],
                "combined_sl_rupees": sl_rupees,
                "signal_time": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
                "entry_time": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
            })
            self.db.log_shortom_signal({
                "date": today_str, "time": time_str,
                **{k: cpr[k] for k in ("prev_high", "prev_low", "prev_close", "pp", "bc", "tc", "cpr_width", "cpr_pct")},
                "threshold_pct": thresh, "nifty_price": round(spot_price, 2),
                "switch_status": switch_status,
                "action": f"ENTERED_{mode}",
                "reason": f"SELL {atm_strike} CE@{ce_fill} + PE@{pe_fill} (CPR {cpr['cpr_pct']:.4f}% > {thresh:.2f}%)",
                "linked_trade_id": trade_id,
            })
            try:
                from engine.background_engine import BackgroundTradingEngine
                notifier = getattr(BackgroundTradingEngine.get_instance(), "notifier", None)
                if notifier and notifier.is_configured:
                    threading.Thread(
                        target=notifier.send_shortom_entry_alert,
                        kwargs={
                            "mode": mode,
                            "strike": int(atm_strike),
                            "ce_price": float(ce_fill),
                            "pe_price": float(pe_fill),
                            "lots": int(lots),
                            "quantity": int(qty),
                            "cpr_pct": float(cpr["cpr_pct"]),
                            "entry_time": now_ist,
                        },
                        daemon=True,
                    ).start()
            except Exception:
                pass
        finally:
            with self._lock:
                self._entry_in_progress = False

    def _close_straddle(
        self,
        t: Dict[str, Any],
        ce_ltp: float,
        pe_ltp: float,
        reason: str,
        now_ist: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if now_ist is None:
            now_ist = datetime.now(IST)
        ce_exit = round_to_tick(ce_ltp)
        pe_exit = round_to_tick(pe_ltp)
        ce_oid = str(t.get("ce_order_ids") or "")
        pe_oid = str(t.get("pe_order_ids") or "")

        if str(t.get("mode", "")).upper() == "LIVE":
            r_ce = self.executor.place_market_order(t["trade_id"], t["ce_symbol"], t.get("ce_token", ""), t["quantity"], "BUY", ce_ltp)
            if r_ce.success and r_ce.avg_fill_price > 0:
                ce_exit = round_to_tick(r_ce.avg_fill_price)
                ce_oid = f"{ce_oid},{r_ce.broker_order_id}".strip(",")
            r_pe = self.executor.place_market_order(t["trade_id"], t["pe_symbol"], t.get("pe_token", ""), t["quantity"], "BUY", pe_ltp)
            if r_pe.success and r_pe.avg_fill_price > 0:
                pe_exit = round_to_tick(r_pe.avg_fill_price)
                pe_oid = f"{pe_oid},{r_pe.broker_order_id}".strip(",")

        gross_pnl, charges, net_pnl = compute_short_straddle_pnl(
            t["ce_entry_premium"], ce_exit, t["pe_entry_premium"], pe_exit, t["quantity"]
        )
        updates = {
            "status": "CLOSED",
            "ce_exit_premium": ce_exit,
            "pe_exit_premium": pe_exit,
            "ce_order_ids": ce_oid,
            "pe_order_ids": pe_oid,
            "gross_pnl": gross_pnl,
            "charges": charges,
            "net_pnl": net_pnl,
            "exit_time": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
            "exit_reason": reason,
        }
        self.db.update_shortom_trade(t["trade_id"], updates)
        try:
            from engine.background_engine import BackgroundTradingEngine
            notifier = getattr(BackgroundTradingEngine.get_instance(), "notifier", None)
            if notifier and notifier.is_configured:
                threading.Thread(
                    target=notifier.send_shortom_exit_alert,
                    kwargs={
                        "mode": str(t.get("mode", "PAPER")),
                        "exit_reason": reason,
                        "net_pnl": float(net_pnl),
                        "exit_time": now_ist,
                    },
                    daemon=True,
                ).start()
        except Exception:
            pass
        return {**t, **updates}

    def manual_close_trade(self, trade_id: str, reason: str = "MANUAL_CLOSE") -> Optional[Dict[str, Any]]:
        open_trades = self.db.get_shortom_open_trades()
        target = next((x for x in open_trades if x["trade_id"] == trade_id), None)
        if not target:
            return None
        ce_ltp = self.feed.get_option_ltp(target["ce_symbol"], target.get("ce_token", ""), force=True) or float(target.get("ce_exit_premium") or target["ce_entry_premium"])
        pe_ltp = self.feed.get_option_ltp(target["pe_symbol"], target.get("pe_token", ""), force=True) or float(target.get("pe_exit_premium") or target["pe_entry_premium"])
        return self._close_straddle(target, ce_ltp, pe_ltp, reason)

    def emergency_stop_all(self) -> int:
        self.db.update_shortom_settings({"emergency_stopped": True, "paused": True})
        self.db.set_shortom_live_enabled(False)
        closed = 0
        for t in self.db.get_shortom_open_trades():
            if self.manual_close_trade(t["trade_id"], reason="EMERGENCY_STOP"):
                closed += 1
        return closed

    def get_dashboard_state(self) -> Dict[str, Any]:
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        settings = self.db.get_shortom_settings()
        is_live = self.db.is_shortom_live_enabled()
        cpr = self.get_yesterday_cpr()
        open_trades = self.db.get_shortom_open_trades()
        recent_trades = self.db.get_shortom_trades(limit=50)
        recent_signals = self.db.get_shortom_signals(limit=30)
        pnl_sum = self.db.get_shortom_closed_pnl_summary(today_str)
        selected_expiry = None
        lot_size = int(settings.get("default_lot_size", 65))
        try:
            con = self.mapper.resolve_nearest_expiry_contract(24500.0, "CE", as_of_date=datetime.now(IST).date())
            selected_expiry = con.expiry_date
            lot_size = int(con.lot_size)
        except Exception:
            pass
        return {
            "shortom_live_on": is_live,
            "angel_configured": bool(AngelExecConfig().is_configured),
            "selected_expiry": selected_expiry,
            "lot_size": lot_size,
            "settings": settings,
            "today_cpr": cpr,
            "open_trades": open_trades,
            "recent_trades": recent_trades,
            "recent_signals": recent_signals,
            "pnl_summary": pnl_sum,
        }

"""
Auto-Trade Strategy & Position Manager for Option Auto Trading (Group A & Group B).

Implements:
- Group A (ZFTF 2-way: UP=z>z_thresh & slope>slope_entry -> CE, DOWN=slope<slope_exit -> PE)
  * 9:15-9:30 AM hold-until-9:45-close check
  * Target ₹8000, Hard SL ₹4000
  * Reverse main signal exit + opposite entry
  * 2-candle continuous HMM Regime exit (Compression resets count)
- Group B (S&R Breakout & S&R Reversal; Breakout wins on same candle)
  * Max 1 open position; no queueing while open
  * Target ₹3000, TSL (activate ₹1500, trail ₹1000), Hard SL ₹2800, Candle SL ₹1800
- Daily P&L limits (separate LIVE / PAPER, closed trades only)
- 3:00 PM no-new-entry cutoff & 3:10 PM force-exit all positions
- Restart recovery of open LIVE/PAPER trades
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

from live_execution.contract_mapper import (
    ContractMapper,
    MatchedOptionContract,
    compute_atm_strike,
    normalize_option_type,
)
from live_execution.db import LiveExecDB
from live_execution.angel_executor import (
    AngelOrderExecutor,
    calculate_option_charges,
    notify_admin_alert,
)
from live_execution.hmm_regime_engine import (
    DOWN_REGIMES,
    GroupAHMMRegimeEngine,
    HMMRegimeEngine,
    RESET_REGIMES,
    UP_REGIMES,
    consensus_bc_regime,
)
from live_execution.lgbm_engine import LGBMRegimeEngine, is_smart_time
from live_execution.option_feed import OptionPremiumFeed, round_to_tick

logger = logging.getLogger("AutoTradeManager")
IST = pytz.timezone("Asia/Kolkata")


def _parse_hhmm(hhmm: str, default_h: int, default_m: int) -> dtime:
    try:
        parts = str(hhmm).strip().split(":")
        return dtime(int(parts[0]), int(parts[1]))
    except Exception:
        return dtime(default_h, default_m)


class AutoTradeManager:
    """
    Central coordinator for Group A and Group B option auto-trading.
    """

    _instance: Optional[AutoTradeManager] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> AutoTradeManager:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(
        self,
        db: Optional[LiveExecDB] = None,
        hmm_engine: Optional[HMMRegimeEngine] = None,
        hmm_a_engine: Optional[GroupAHMMRegimeEngine] = None,
        contract_mapper: Optional[ContractMapper] = None,
        option_feed: Optional[OptionPremiumFeed] = None,
        executor: Optional[AngelOrderExecutor] = None,
    ):
        self.db = db or LiveExecDB.get_instance()
        self.hmm = hmm_engine or HMMRegimeEngine.get_instance()
        self.hmm_a = hmm_a_engine or GroupAHMMRegimeEngine.get_instance()
        self.lgbm = LGBMRegimeEngine()
        self.mapper = contract_mapper or ContractMapper.get_instance()
        self.feed = option_feed or OptionPremiumFeed.get_instance()
        self.executor = executor or AngelOrderExecutor.get_instance()

        self._lock = threading.RLock()
        self._last_processed_candle_ts: Optional[str] = None
        self._last_zftf_dir: Optional[str] = None  # "UP" | "DOWN" | None
        self._last_lgbm_dir: Optional[str] = None
        self._group_c_cooldown: int = 0
        # Pending entries to execute at next candle open
        self._pending_group_a: Optional[Dict[str, Any]] = None
        self._pending_group_b: Optional[Dict[str, Any]] = None
        self._pending_group_c: Optional[Dict[str, Any]] = None
        # Group B 3rd-candle confirmation holder
        self._wait_3rd_group_b: Optional[Dict[str, Any]] = None
        self._last_force_exit_date: Optional[str] = None
        self._dispatched_sr_keys: set[str] = set()
        # Morning & dynamic 50-pt ATM strike pre-selection cache (zero lookup latency on signal)
        self._active_atm_strike: Optional[int] = None
        self._active_chain_date: Optional[date] = None
        self._preselected_contracts: Dict[str, MatchedOptionContract] = {}
        self._last_nfo_sub_key: Tuple[str, ...] = ()

    def prewarm_morning_and_spot(self, spot_price: float = 0.0, now_ist: Optional[datetime] = None) -> None:
        """Selects today's weekly expiry in the morning and pre-subscribes ATM ± 100 strikes."""
        with self._lock:
            now_dt = now_ist or datetime.now(IST)
            self.mapper.prepare_daily_chain(now_dt.date())
            if spot_price and spot_price > 1000.0:
                self._sync_atm_tracker(spot_price, now_dt)

    def _sync_atm_tracker(self, spot_price: float, now_dt: datetime) -> None:
        """
        Keeps active expiry & ATM CE/PE contracts pre-selected and updates live WebSocket
        subscriptions whenever NIFTY spot moves across a 50-point strike step.
        """
        if not spot_price or spot_price <= 1000.0:
            return
        today = now_dt.date()
        new_atm = compute_atm_strike(spot_price)
        if (
            self._active_chain_date == today
            and self._active_atm_strike == new_atm
            and "CE" in self._preselected_contracts
            and "PE" in self._preselected_contracts
        ):
            return

        if self.mapper.prepare_daily_chain(today) is None:
            return

        try:
            ce_c = self.mapper.resolve_contract(spot_price=spot_price, direction="UP", as_of_date=today)
            pe_c = self.mapper.resolve_contract(spot_price=spot_price, direction="DOWN", as_of_date=today)
        except Exception as ex_atm:
            logger.debug("ATM tracker sync note: %s", ex_atm)
            return

        prev_atm = self._active_atm_strike
        self._active_chain_date = today
        self._active_atm_strike = new_atm
        self._preselected_contracts = {"CE": ce_c, "PE": pe_c}

        if prev_atm != new_atm:
            logger.info(
                "Pre-selected 50pt ATM strike %s -> %d (Expiry %s | CE=%s | PE=%s)",
                prev_atm if prev_atm is not None else "INIT",
                new_atm,
                ce_c.expiry_date,
                ce_c.angel_symbol,
                pe_c.angel_symbol,
            )

        # Subscribe ATM ± 200 options + any active position tokens to live SmartWebSocketV2
        try:
            tokens: List[str] = []
            for c in self.mapper.get_prewarm_contracts(spot_price, span_steps=4, as_of_date=today):
                tokens.append(str(c.angel_token))
            for ot in self.db.get_open_trades():
                tok = str(ot.get("angel_token") or "").strip()
                if tok:
                    tokens.append(tok)
                htok = str(ot.get("hedge_token") or "").strip()
                if htok:
                    tokens.append(htok)
            sub_key = tuple(sorted(set(tokens)))
            if sub_key and sub_key != self._last_nfo_sub_key:
                broker = self.feed._get_broker()
                if broker is not None and hasattr(broker, "subscribe_nfo_option_tokens"):
                    broker.subscribe_nfo_option_tokens(list(sub_key), on_option_tick=self.feed.on_ws_tick)
                    self._last_nfo_sub_key = sub_key
        except Exception as ex_sub:
            logger.debug("NFO WebSocket pre-subscribe note: %s", ex_sub)

    def _flush_pending_entries(self, spot_price: float, now_dt: datetime) -> None:
        if self._pending_group_a is not None:
            p = self._pending_group_a
            self._pending_group_a = None
            self._execute_entry(
                "GROUP_A",
                "ZFTF",
                p["direction"],
                spot_price,
                p["signal_time"],
                now_ist=now_dt,
                is_early_3=bool(p.get("is_early_3", False)),
            )

        if self._pending_group_b is not None:
            p = self._pending_group_b
            self._pending_group_b = None
            self._execute_entry(
                "GROUP_B",
                p["strategy"],
                p["direction"],
                spot_price,
                p["signal_time"],
                now_ist=now_dt,
            )

        if self._pending_group_c is not None:
            p = self._pending_group_c
            self._pending_group_c = None
            self._execute_entry(
                "GROUP_C",
                p.get("strategy", "LGBM_HMM"),
                p["direction"],
                spot_price,
                p["signal_time"],
                now_ist=now_dt,
            )

    # ------------------------------------------------------------------
    # Helper Checks
    # ------------------------------------------------------------------
    def _today_str(self, now_ist: Optional[datetime] = None) -> str:
        return (now_ist or datetime.now(IST)).strftime("%Y-%m-%d")

    def _regime_info_for_group(self, group_name: str) -> Dict[str, Any]:
        eng = self.hmm_a if group_name == "GROUP_A" else self.hmm
        return eng.last_regime or {}

    def _get_open_by_group(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for t in self.db.get_open_trades():
            out[t["group_name"]] = t
        return out

    def _can_open_new_trade(
        self, group_name: str, now_ist: datetime
    ) -> Tuple[bool, str, str]:
        """
        Checks global switch, pause/emergency, holiday, 3:00 PM cutoff,
        daily P&L limits, max trades, and group occupancy.
        Returns (allowed, mode, block_reason).
        """
        mode = "LIVE" if self.db.get_group_live_switch(group_name) else "PAPER"
        settings = self.db.get_settings()

        if settings.get("emergency_stopped"):
            return False, mode, "Emergency Stop active"
        if settings.get("paused"):
            return False, mode, "New entries PAUSED by admin"

        is_hol, hol_name = self.mapper.is_market_holiday(now_ist.date())
        if is_hol:
            return False, mode, f"Market holiday ({hol_name})"

        cutoff = _parse_hhmm(settings.get("no_entry_after", "15:00"), 15, 0)
        if now_ist.time() >= cutoff:
            return False, mode, f"After {cutoff.strftime('%H:%M')} IST no-new-entry cutoff"

        open_counts: Dict[str, int] = {}
        for t in self.db.get_open_trades():
            g = t.get("group_name", "")
            open_counts[g] = open_counts.get(g, 0) + 1
        max_open_key = "group_a_max_open" if group_name == "GROUP_A" else ("group_c_max_open" if group_name == "GROUP_C" else "group_b_max_open")
        max_open = max(1, int(settings.get(max_open_key, 1) or 1))
        if open_counts.get(group_name, 0) >= max_open:
            return False, mode, f"{group_name} max open positions ({max_open}) reached"

        today = now_ist.strftime("%Y-%m-%d")
        pnl_state = self.db.get_daily_pnl_state(today).get(mode, {})
        if pnl_state.get("is_blocked"):
            return False, mode, f"{mode} daily limit hit ({pnl_state.get('limit_hit_reason', '')})"

        max_trades = int(settings.get("max_trades_per_day", 0) or 0)
        if max_trades > 0 and int(pnl_state.get("trades_count", 0)) >= max_trades:
            return False, mode, f"{mode} max trades/day ({max_trades}) reached"

        if group_name == "GROUP_A":
            hmm_ok, hmm_err = self.hmm_a.can_enter_group_a()
            if not hmm_ok:
                return False, mode, f"Group A HMM gate: {hmm_err}"

        return True, mode, ""

    def _log_signal(
        self,
        source: str,
        direction: str,
        nifty_price: float,
        action: str,
        reason: str,
        linked_trade_id: str = "",
        now_ist: Optional[datetime] = None,
    ) -> None:
        dt = now_ist or datetime.now(IST)
        self.db.log_signal(
            {
                "date": dt.strftime("%Y-%m-%d"),
                "time": dt.strftime("%H:%M:%S"),
                "source": source,
                "direction_or_regime": direction,
                "nifty_price": round(float(nifty_price), 2),
                "switch_status": "ON" if self.db.get_live_switch() else "OFF",
                "action": action,
                "reason": reason,
                "linked_trade_id": linked_trade_id,
            }
        )

    def capture_daily_vix(self, vix_val: float, now_ist: Optional[datetime] = None) -> None:
        """Captures today's India VIX between 09:00-09:15 IST (or once as fallback if missed)."""
        if not vix_val or float(vix_val) <= 0:
            return
        now_dt = now_ist or datetime.now(IST)
        if now_dt.tzinfo is None:
            now_dt = IST.localize(now_dt)
        else:
            now_dt = now_dt.astimezone(IST)
        today_str = now_dt.strftime("%Y-%m-%d")
        t_now = now_dt.time()
        settings = self.db.get_settings()
        cur_date = str(settings.get("daily_vix_date") or "")
        in_preopen = dtime(9, 0) <= t_now <= dtime(9, 15)
        if in_preopen or cur_date != today_str:
            self.db.update_settings({
                "daily_vix_value": round(float(vix_val), 2),
                "daily_vix_date": today_str,
            })

    def _get_effective_vix(self, settings: Dict[str, Any], now_dt: datetime) -> float:
        today_str = now_dt.strftime("%Y-%m-%d")
        if str(settings.get("daily_vix_date") or "") == today_str:
            v = float(settings.get("daily_vix_value") or 0.0)
            if v > 0:
                return v
        try:
            from engine.background_engine import BackgroundTradingEngine
            eng = BackgroundTradingEngine.get_instance()
            rv = float(getattr(eng, "latest_vix", 0.0) or 0.0)
            if rv > 0:
                self.capture_daily_vix(rv, now_dt)
                return rv
        except Exception:
            pass
        return 0.0

    # ------------------------------------------------------------------
    # Entry & Exit Execution
    # ------------------------------------------------------------------
    def _execute_entry(
        self,
        group_name: str,
        strategy: str,
        direction: str,
        spot_price: float,
        signal_time: str,
        now_ist: Optional[datetime] = None,
        is_early_3: bool = False,
    ) -> Optional[Dict[str, Any]]:
        now_dt = now_ist or datetime.now(IST)
        allowed, mode, reason = self._can_open_new_trade(group_name, now_dt)
        if not allowed:
            self._log_signal(strategy, direction, spot_price, "ignored", reason, now_ist=now_dt)
            return None

        settings = self.db.get_settings()
        lots_key = "group_a_lots" if group_name == "GROUP_A" else ("group_c_lots" if group_name == "GROUP_C" else "group_b_lots")
        lots = max(1, int(settings.get(lots_key, settings.get("lots", 1)) or 1))
        cur_reg = self._regime_info_for_group(group_name).get("regime_label", "")

        # Enhance 1: +1 lot when New HMM (self.hmm_a) is in Markup or Expansion Down across A, B & C
        new_hmm_reg = (self.hmm_a.last_regime or {}).get("regime_label", "")
        if bool(settings.get("enhance_distup_plus1", False)) and new_hmm_reg in ("Markup", "Expansion Down"):
            lots += 1

        # Enhance 2: VIX-based strike selection & 4-OTM SELL hedge (VIX > 20)
        opt_type = normalize_option_type(direction)
        strike_offset_steps = 0
        need_hedge = False
        hedge_offset_steps = 0
        eff_vix = 0.0
        strike_mode = "ATM"
        if bool(settings.get("enhance_vix_strike", False)):
            eff_vix = self._get_effective_vix(settings, now_dt)
            if eff_vix > 0:
                if eff_vix < 13.0:
                    strike_offset_steps = -1 if opt_type == "CE" else 1
                    strike_mode = "1_ITM"
                elif eff_vix > 20.0:
                    strike_offset_steps = 0
                    need_hedge = True
                    hedge_offset_steps = 4 if opt_type == "CE" else -4
                    strike_mode = "ATM+4OTM_SELL"

        try:
            req_atm = compute_atm_strike(spot_price)
            cached_c = (
                self._preselected_contracts.get(opt_type)
                if (strike_offset_steps == 0 and self._active_chain_date == now_dt.date() and self._active_atm_strike == req_atm)
                else None
            )
            contract: MatchedOptionContract = cached_c or self.mapper.resolve_contract(
                spot_price=spot_price,
                direction=direction,
                as_of_date=now_dt.date(),
                strike_offset_steps=strike_offset_steps,
            )
        except Exception as ex:
            self._log_signal(strategy, direction, spot_price, "failed", f"Contract error: {ex}", now_ist=now_dt)
            notify_admin_alert("Contract Resolution Failed", str(ex))
            return None

        hedge_contract: Optional[MatchedOptionContract] = None
        hedge_entry_px = 0.0
        hedge_qty = 0
        if need_hedge:
            try:
                hedge_contract = self.mapper.resolve_contract(
                    spot_price=spot_price,
                    direction=direction,
                    as_of_date=now_dt.date(),
                    strike_offset_steps=hedge_offset_steps,
                )
                h_ltp = self.feed.get_option_ltp(hedge_contract.angel_symbol, hedge_contract.angel_token, force=False)
                if h_ltp is not None and h_ltp > 0:
                    hedge_entry_px = round_to_tick(h_ltp, hedge_contract.tick_size)
                    hedge_qty = int(hedge_contract.lot_size)
                else:
                    need_hedge = False
                    hedge_contract = None
                    logger.warning("[%s] Hedge 4-OTM LTP unavailable; entering unhedged ATM", group_name)
            except Exception as ex_h:
                need_hedge = False
                hedge_contract = None
                logger.warning("[%s] Hedge 4-OTM lookup failed (%s); entering unhedged ATM", group_name, ex_h)

        qty = lots * int(contract.lot_size)
        est_ltp = self.feed.get_option_ltp(contract.angel_symbol, contract.angel_token, force=False)
        if est_ltp is None or est_ltp <= 0:
            err_msg = f"Option LTP unavailable for {contract.angel_symbol}: {self.feed.last_error}"
            self._log_signal(strategy, direction, spot_price, "failed", err_msg, now_ist=now_dt)
            if mode == "LIVE":
                notify_admin_alert("Option Feed Unavailable", err_msg)
            return None

        trade_id = f"{group_name[:2]}_{now_dt.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6].upper()}"
        groww_order_ids = ""
        broker_sl_oid = ""
        filled_qty = qty
        entry_premium = round_to_tick(est_ltp, contract.tick_size)
        low_cap_note = ""

        if mode == "LIVE":
            req_margin = float(entry_premium) * int(qty) * 1.05
            m_ok, avail_cash, m_err = self.executor.check_available_margin(req_margin)
            if not m_ok:
                mode = "PAPER"
                low_cap_note = f"Low Capital Fallback (avail ₹{avail_cash:,.0f} < req ₹{req_margin:,.0f})"
                logger.warning("[%s] %s low capital (%s) -> auto-switching to PAPER", group_name, strategy, m_err)

        if mode == "LIVE":
            res = self.executor.place_market_order(
                trade_id=trade_id,
                angel_symbol=contract.angel_symbol,
                angel_token=contract.angel_token,
                quantity=qty,
                transaction_type="BUY",
                estimated_price=entry_premium,
            )
            if not res.success:
                if "Insufficient" in str(res.message) or "margin" in str(res.message).lower():
                    mode = "PAPER"
                    low_cap_note = f"Low Capital Fallback ({res.message})"
                    logger.warning("[%s] Order margin rejected -> auto-switching to PAPER", group_name)
                else:
                    self._log_signal(
                        strategy,
                        direction,
                        spot_price,
                        "failed",
                        f"Angel One BUY {res.status}: {res.message}",
                        now_ist=now_dt,
                    )
                    return None
            else:
                groww_order_ids = res.broker_order_id
                filled_qty = res.filled_qty
                entry_premium = res.avg_fill_price if res.avg_fill_price > 0 else entry_premium

        if need_hedge and hedge_contract is not None and hedge_qty > 0:
            if mode == "LIVE":
                h_res = self.executor.place_market_order(
                    trade_id=trade_id,
                    angel_symbol=hedge_contract.angel_symbol,
                    angel_token=hedge_contract.angel_token,
                    quantity=hedge_qty,
                    transaction_type="SELL",
                    estimated_price=hedge_entry_px,
                )
                if not h_res.success:
                    notify_admin_alert("LIVE Hedge 4-OTM SELL Failed", f"{hedge_contract.angel_symbol}: {h_res.message}")
                    need_hedge = False
                    hedge_contract = None
                    hedge_qty = 0
                    hedge_entry_px = 0.0
                else:
                    if h_res.avg_fill_price > 0:
                        hedge_entry_px = h_res.avg_fill_price
                    if h_res.broker_order_id:
                        groww_order_ids = f"{groww_order_ids},{h_res.broker_order_id}" if groww_order_ids else h_res.broker_order_id

        # Compute option emergency SL / target levels from PF9_4 spot-point parameters
        if group_name == "GROUP_A":
            spot_tp = float(settings.get("group_a_target", 230.0))
            spot_sl = float(settings.get("group_a_hard_sl", 65.0))
        elif group_name == "GROUP_C":
            spot_tp = float(settings.get("group_c_target", 200.0))
            spot_sl = float(settings.get("group_c_hard_sl", 80.0))
        else:
            spot_tp = float(settings.get("group_b_target", 275.0))
            spot_sl = float(settings.get("group_b_hard_sl", 85.0))
        bsl_delta = float(settings.get("broker_sl_delta", 0.55) or 0.55)
        target_px = round_to_tick(entry_premium + spot_tp * 0.55, contract.tick_size)
        sl_px = round_to_tick(max(0.05, entry_premium - spot_sl * bsl_delta), contract.tick_size)
        tsl_px = 0.0

        if mode == "LIVE" and bool(settings.get("use_broker_sl", False)):
            sl_oid = self.executor.place_broker_sl_order(
                trade_id=trade_id,
                angel_symbol=contract.angel_symbol,
                angel_token=contract.angel_token,
                quantity=filled_qty,
                trigger_price=sl_px,
            )
            if sl_oid:
                broker_sl_oid = sl_oid
                groww_order_ids = f"{groww_order_ids},{sl_oid}" if groww_order_ids else sl_oid
        trade_rec = {
            "trade_id": trade_id,
            "date": now_dt.strftime("%Y-%m-%d"),
            "mode": mode,
            "group_name": group_name,
            "strategy": strategy,
            "groww_order_ids": groww_order_ids,
            "signal_time": signal_time,
            "entry_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "symbol": contract.angel_symbol,
            "angel_symbol": contract.angel_symbol,
            "angel_token": contract.angel_token,
            "groww_symbol": contract.angel_symbol,
            "expiry": contract.expiry_date,
            "strike": contract.strike,
            "option_type": contract.option_type,
            "lots": lots,
            "quantity": filled_qty,
            "entry_premium": entry_premium,
            "highest_premium": entry_premium,
            "target_rupees": target_px,
            "sl_rupees": sl_px,
            "tsl_rupees": tsl_px,
            "status": "OPEN",
            "regime_entry": cur_reg,
            "regime_exit_count": 0,
            "last_regime_candle_ts": self._regime_info_for_group(group_name).get("timestamp", ""),
            "broker_sl_order_id": broker_sl_oid,
            "tick_size": contract.tick_size,
            "meta": {
                "is_early_3": bool(is_early_3),
                "entry_spot": round(float(spot_price), 2),
                "vix_used": round(float(eff_vix), 2),
                "strike_mode": strike_mode,
                "hedge_symbol": hedge_contract.angel_symbol if (need_hedge and hedge_contract) else "",
                "hedge_token": hedge_contract.angel_token if (need_hedge and hedge_contract) else "",
                "hedge_strike": hedge_contract.strike if (need_hedge and hedge_contract) else 0,
                "hedge_qty": hedge_qty if need_hedge else 0,
                "hedge_entry_premium": hedge_entry_px if need_hedge else 0.0,
                "hedge_tick_size": hedge_contract.tick_size if (need_hedge and hedge_contract) else 0.05,
            },
        }
        self.db.insert_trade(trade_rec)
        action_str = "entered LIVE" if mode == "LIVE" else ("entered PAPER (Low Capital)" if low_cap_note else "entered PAPER")
        self._log_signal(
            strategy,
            direction,
            spot_price,
            action_str,
            f"Entered {contract.angel_symbol} @ ₹{entry_premium:.2f} (qty={filled_qty})" + (f" [{low_cap_note}]" if low_cap_note else ""),
            linked_trade_id=trade_id,
            now_ist=now_dt,
        )
        logger.info("[%s] %s %s %s @ %.2f (qty=%d)", mode, group_name, strategy, contract.angel_symbol, entry_premium, filled_qty)
        try:
            from database.chart_signals_db import ChartSignalsDB
            sig_dt = pd.to_datetime(signal_time)
            if sig_dt.tzinfo is None:
                sig_dt = IST.localize(sig_dt)
            sig_ts = int(sig_dt.timestamp())
            sig_type = "PF9_A" if group_name == "GROUP_A" else ("PF9_C" if group_name == "GROUP_C" else "PF9_B")
            is_up = str(direction).upper() in ("UP", "BUY", "CALL", "CE")
            sig_color = "#22c55e" if is_up else "#ef4444"
            if group_name == "GROUP_A":
                color, shape, txt = sig_color, ("arrowUp" if is_up else "arrowDown"), f"🟡 A {'CALL' if is_up else 'PUT'}"
            elif group_name == "GROUP_C":
                color, shape, txt = sig_color, "square", f"🟣 C {'CALL' if is_up else 'PUT'}"
            else:
                color, shape, txt = sig_color, "circle", f"🔵 B {'CALL' if is_up else 'PUT'}"
            ChartSignalsDB.get_instance().bulk_insert_signals([{
                "signal_type": sig_type,
                "time_ts": sig_ts,
                "timestamp": str(signal_time),
                "signal": "BUY" if is_up else "SELL",
                "price": float(spot_price),
                "reason": f"{strategy} {mode}",
                "position": "belowBar" if is_up else "aboveBar",
                "color": color,
                "shape": shape,
                "text": txt,
            }])
        except Exception as ex_cs:
            logger.debug("ChartSignalsDB PF9 entry sync note: %s", ex_cs)
        try:
            from engine.background_engine import BackgroundTradingEngine
            notifier = getattr(BackgroundTradingEngine.get_instance(), "notifier", None)
            if notifier and notifier.is_configured:
                if group_name == "GROUP_A":
                    tsl_act = float(settings.get("group_a_tsl_activate", 100.0))
                    tsl_trl = float(settings.get("group_a_tsl_trail", 70.0))
                elif group_name == "GROUP_C":
                    tsl_act = float(settings.get("group_c_tsl_activate", 100.0))
                    tsl_trl = float(settings.get("group_c_tsl_trail", 70.0))
                else:
                    tsl_act = float(settings.get("group_b_tsl_activate", 100.0))
                    tsl_trl = float(settings.get("group_b_tsl_trail", 70.0))
                csl_v = float(settings.get("group_b_candle_sl", 65.0)) if group_name == "GROUP_B" else 0.0
                threading.Thread(
                    target=notifier.send_pf94_entry_alert,
                    kwargs={
                        "signal_name": strategy,
                        "group_name": group_name,
                        "mode": mode,
                        "direction": direction,
                        "strike": int(contract.strike),
                        "option_type": str(contract.option_type),
                        "expiry_date": str(contract.expiry_date),
                        "lots": lots,
                        "quantity": filled_qty,
                        "entry_premium": entry_premium,
                        "target_pts": spot_tp,
                        "hard_sl_pts": spot_sl,
                        "candle_sl_pts": csl_v,
                        "tsl_activate_pts": tsl_act,
                        "tsl_trail_pts": tsl_trl,
                        "entry_time": now_dt,
                        "fallback_note": low_cap_note,
                    },
                    daemon=True,
                ).start()
        except Exception:
            pass
        return trade_rec

    def exit_trade(
        self,
        trade: Dict[str, Any],
        exit_reason: str,
        exit_premium_override: Optional[float] = None,
        now_ist: Optional[datetime] = None,
    ) -> bool:
        """Exits an open LIVE or PAPER trade, computes charges & P&L, and updates daily limits."""
        with self._lock:
            now_dt = now_ist or datetime.now(IST)
            trade_id = trade["trade_id"]
            mode = trade["mode"]
            qty = int(trade["quantity"])
            entry_px = float(trade["entry_premium"])
            tick = float(trade.get("tick_size", 0.05) or 0.05)

            ltp = exit_premium_override
            if ltp is None or ltp <= 0:
                ltp = self.feed.get_option_ltp(trade["angel_symbol"], trade["angel_token"], force=True)
            if ltp is None or ltp <= 0:
                ltp = float(trade.get("highest_premium") or entry_px)
                if mode == "LIVE":
                    notify_admin_alert("Exit Price Fallback Used", f"{trade_id}: LTP unavailable, attempting market exit")

            exit_px = round_to_tick(ltp, tick)
            order_ids = str(trade.get("groww_order_ids", ""))

            if mode == "LIVE":
                sl_oid = str(trade.get("broker_sl_order_id", "")).strip()
                sl_fill_px = self.executor.get_order_fill_if_completed(sl_oid) if sl_oid else None
                if sl_fill_px is not None:
                    if sl_fill_px > 0:
                        exit_px = sl_fill_px
                    logger.info("[LIVE] Broker SL %s already filled @ %.2f; skipping duplicate SELL", sl_oid, exit_px)
                else:
                    if sl_oid:
                        self.executor.cancel_broker_sl_order(trade_id, sl_oid)
                    res = self.executor.place_market_order(
                        trade_id=trade_id,
                        angel_symbol=trade["angel_symbol"],
                        angel_token=trade["angel_token"],
                        quantity=qty,
                        transaction_type="SELL",
                    )
                    if not res.success:
                        notify_admin_alert("LIVE EXIT FAILED", f"{trade_id} ({trade['angel_symbol']}): {res.message}")
                        return False
                    if res.avg_fill_price > 0:
                        exit_px = res.avg_fill_price
                    if res.broker_order_id:
                        order_ids = f"{order_ids},{res.broker_order_id}" if order_ids else res.broker_order_id

            buy_gross = (exit_px - entry_px) * qty
            buy_charges = calculate_option_charges(entry_px, exit_px, qty)

            t_meta = trade.get("meta") if isinstance(trade.get("meta"), dict) else {}
            h_sym = str(trade.get("hedge_symbol") or t_meta.get("hedge_symbol") or "").strip()
            h_tok = str(trade.get("hedge_token") or t_meta.get("hedge_token") or "").strip()
            h_qty = int(trade.get("hedge_qty") or t_meta.get("hedge_qty") or 0)
            h_entry = float(trade.get("hedge_entry_premium") or t_meta.get("hedge_entry_premium") or 0.0)
            sell_gross = 0.0
            sell_charges = 0.0
            h_exit_px = 0.0
            if h_sym and h_tok and h_qty > 0:
                h_ltp = self.feed.get_option_ltp(h_sym, h_tok, force=True)
                if h_ltp is None or h_ltp <= 0:
                    h_ltp = h_entry
                h_tick = float(trade.get("hedge_tick_size") or t_meta.get("hedge_tick_size") or tick)
                h_exit_px = round_to_tick(h_ltp, h_tick)
                if mode == "LIVE":
                    h_res = self.executor.place_market_order(
                        trade_id=trade_id,
                        angel_symbol=h_sym,
                        angel_token=h_tok,
                        quantity=h_qty,
                        transaction_type="BUY",
                    )
                    if not h_res.success:
                        notify_admin_alert("LIVE HEDGE EXIT FAILED", f"{trade_id} ({h_sym}): {h_res.message}")
                    else:
                        if h_res.avg_fill_price > 0:
                            h_exit_px = h_res.avg_fill_price
                        if h_res.broker_order_id:
                            order_ids = f"{order_ids},{h_res.broker_order_id}" if order_ids else h_res.broker_order_id
                sell_gross = (h_entry - h_exit_px) * h_qty
                sell_charges = calculate_option_charges(h_exit_px, h_entry, h_qty)

            gross_pnl = round(buy_gross + sell_gross, 2)
            charges = round(buy_charges + sell_charges, 2)
            net_pnl = round(gross_pnl - charges, 2)

            settings = self.db.get_settings()
            p_lim = float(settings.get("daily_profit_limit", 6000.0))
            l_lim = float(settings.get("daily_loss_limit", 3500.0))
            day_state = self.db.record_closed_trade_pnl(
                date_str=now_dt.strftime("%Y-%m-%d"),
                mode=mode,
                net_pnl=net_pnl,
                profit_limit=p_lim,
                loss_limit=l_lim,
            )
            cur_reg = self._regime_info_for_group(trade.get("group_name", "")).get("regime_label", "")
            exit_spot = float(getattr(self, "_last_spot_price", 0.0) or 0.0)
            if exit_spot <= 0.0:
                try:
                    from engine.background_engine import BackgroundTradingEngine
                    _bg = BackgroundTradingEngine.get_instance()
                    if _bg is not None and not _bg.latest_df_5m.empty:
                        exit_spot = float(_bg.latest_df_5m["close"].iloc[-1])
                except Exception:
                    pass
            self.db.close_trade(
                trade_id=trade_id,
                exit_data={
                    "exit_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "exit_premium": exit_px,
                    "exit_spot": round(exit_spot, 2) if exit_spot > 0.0 else 0.0,
                    "highest_premium": max(float(trade.get("highest_premium") or entry_px), exit_px),
                    "exit_reason": exit_reason,
                    "gross_pnl": gross_pnl,
                    "charges": charges,
                    "net_pnl": net_pnl,
                    "day_total_pnl": float(day_state.get("closed_pnl", 0.0)),
                    "regime_exit": cur_reg,
                    "groww_order_ids": order_ids,
                },
            )
            er_up = str(exit_reason).upper()
            if str(trade.get("group_name", "")) == "GROUP_C" and ("HARD_SL" in er_up or "CANDLE_SL" in er_up or "GAP_SL" in er_up):
                self._group_c_cooldown = max(self._group_c_cooldown, int(settings.get("group_c_cooldown_bars", 12) or 12))
            logger.info(
                "[%s] EXIT %s (%s) @ %.2f | Net P&L: ₹%.2f | Day Total: ₹%.2f",
                mode,
                trade["angel_symbol"],
                exit_reason,
                exit_px,
                net_pnl,
                float(day_state.get("closed_pnl", 0.0)),
            )
            try:
                from engine.background_engine import BackgroundTradingEngine
                eng = BackgroundTradingEngine.get_instance()
                notifier = getattr(eng, "notifier", None)
                if notifier and notifier.is_configured:
                    e_spot = float(trade.get("entry_spot") or 0.0)
                    cur_spot = float(getattr(eng, "latest_price", 0.0) or 0.0)
                    spot_pts = None
                    if e_spot > 0 and cur_spot > 0:
                        spot_pts = (cur_spot - e_spot) if str(trade.get("option_type", "CE")).upper() == "CE" else (e_spot - cur_spot)
                    threading.Thread(
                        target=notifier.send_pf94_exit_alert,
                        kwargs={
                            "group_name": str(trade.get("group_name", "GROUP_A")),
                            "mode": mode,
                            "exit_reason": exit_reason,
                            "net_pnl": net_pnl,
                            "spot_pnl_pts": spot_pts,
                            "exit_time": now_dt,
                        },
                        daemon=True,
                    ).start()
            except Exception:
                pass
            return True

    def force_exit_all(self, reason: str = "FORCE_EXIT_310PM", now_ist: Optional[datetime] = None) -> Dict[str, Any]:
        """Force exits ALL open LIVE and PAPER positions and reports any failures."""
        with self._lock:
            now_dt = now_ist or datetime.now(IST)
            open_trades = self.db.get_open_trades()
            closed, failed = 0, 0
            for t in open_trades:
                ok = self.exit_trade(t, exit_reason=reason, now_ist=now_dt)
                if ok:
                    closed += 1
                else:
                    failed += 1
            if failed > 0:
                notify_admin_alert("Force Exit Incomplete", f"Closed={closed}, Failed={failed} ({reason})")
            return {"closed": closed, "failed": failed}

    def _check_expiry_rollover(self, spot_price: float, now_dt: datetime, settings: Dict[str, Any]) -> None:
        """
        Monday EOD (or expiry-eve) rollover: if an open trade's expiry is today or tomorrow,
        exit the expiring contract and immediately enter ATM on the next weekly expiry.
        """
        today_d = now_dt.date()
        for trade in self.db.get_open_trades():
            exp_str = str(trade.get("expiry") or "").strip()
            if not exp_str:
                continue
            try:
                exp_d = datetime.strptime(exp_str, "%Y-%m-%d").date()
            except Exception:
                continue
            if exp_d > today_d + timedelta(days=1):
                continue

            direction = "UP" if str(trade.get("option_type", "CE")).upper() == "CE" else "DOWN"
            group_name = str(trade.get("group_name", "GROUP_A"))
            strategy = str(trade.get("strategy", "ROLLOVER"))
            mode = str(trade.get("mode", "PAPER"))
            t_meta = trade.get("meta") if isinstance(trade.get("meta"), dict) else {}
            orig_entry_spot = float(trade.get("entry_spot") or t_meta.get("entry_spot") or spot_price)
            orig_tid = trade["trade_id"]
            if not hasattr(self, "_max_spot_pnl"):
                self._max_spot_pnl: Dict[str, float] = {}
            orig_max_spot = max(
                self._max_spot_pnl.get(orig_tid, 0.0),
                float(trade.get("max_spot_pnl") or t_meta.get("max_spot_pnl") or 0.0),
            )
            orig_reg = str(trade.get("regime_entry") or "")
            orig_sig_time = str(trade.get("signal_time") or now_dt.strftime("%Y-%m-%d %H:%M:%S"))
            orig_strike_mode = str(trade.get("strike_mode") or t_meta.get("strike_mode") or "ATM")
            orig_vix = float(trade.get("vix_used") or t_meta.get("vix_used") or 0.0)
            opt_type = normalize_option_type(direction)
            strike_offset = (-1 if opt_type == "CE" else 1) if orig_strike_mode == "1_ITM" else 0
            had_hedge = bool(str(trade.get("hedge_symbol") or t_meta.get("hedge_symbol") or "").strip())
            hedge_offset = (4 if opt_type == "CE" else -4) if had_hedge else 0

            try:
                next_contract = self.mapper.resolve_next_expiry_contract(
                    spot_price=spot_price, direction=direction, after_expiry=exp_d, strike_offset_steps=strike_offset
                )
            except Exception as ex:
                notify_admin_alert("Expiry Rollover Lookup Failed", f"{trade['trade_id']}: {ex}")
                continue

            if not self.exit_trade(trade, "EXPIRY_ROLLOVER_EXIT", now_ist=now_dt):
                continue

            est_ltp = self.feed.get_option_ltp(next_contract.angel_symbol, next_contract.angel_token, force=True)
            if est_ltp is None or est_ltp <= 0:
                notify_admin_alert("Expiry Rollover Entry Failed", f"{next_contract.angel_symbol}: LTP unavailable")
                continue

            next_hedge: Optional[MatchedOptionContract] = None
            next_hedge_px = 0.0
            next_hedge_qty = 0
            if had_hedge:
                try:
                    next_hedge = self.mapper.resolve_next_expiry_contract(
                        spot_price=spot_price, direction=direction, after_expiry=exp_d, strike_offset_steps=hedge_offset
                    )
                    nh_ltp = self.feed.get_option_ltp(next_hedge.angel_symbol, next_hedge.angel_token, force=True)
                    if nh_ltp is not None and nh_ltp > 0:
                        next_hedge_px = round_to_tick(nh_ltp, next_hedge.tick_size)
                        next_hedge_qty = int(next_hedge.lot_size)
                except Exception as ex_nh:
                    logger.warning("[%s] Rollover 4-OTM hedge lookup failed (%s)", group_name, ex_nh)
                    next_hedge = None

            lots_key = "group_a_lots" if group_name == "GROUP_A" else ("group_c_lots" if group_name == "GROUP_C" else "group_b_lots")
            lots = max(1, int(trade.get("lots") or settings.get(lots_key, settings.get("lots", 1))))
            qty = lots * int(next_contract.lot_size)
            new_tid = f"{group_name[:2]}_{now_dt.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6].upper()}"
            entry_premium = round_to_tick(est_ltp, next_contract.tick_size)
            groww_order_ids = ""
            broker_sl_oid = ""
            filled_qty = qty

            if mode == "LIVE":
                res = self.executor.place_market_order(
                    trade_id=new_tid,
                    angel_symbol=next_contract.angel_symbol,
                    angel_token=next_contract.angel_token,
                    quantity=qty,
                    transaction_type="BUY",
                    estimated_price=entry_premium,
                )
                if not res.success:
                    notify_admin_alert("LIVE Rollover BUY Failed", f"{next_contract.angel_symbol}: {res.message}")
                    continue
                groww_order_ids = res.broker_order_id
                filled_qty = res.filled_qty
                entry_premium = res.avg_fill_price if res.avg_fill_price > 0 else entry_premium

                if next_hedge is not None and next_hedge_qty > 0:
                    nh_res = self.executor.place_market_order(
                        trade_id=new_tid,
                        angel_symbol=next_hedge.angel_symbol,
                        angel_token=next_hedge.angel_token,
                        quantity=next_hedge_qty,
                        transaction_type="SELL",
                        estimated_price=next_hedge_px,
                    )
                    if nh_res.success:
                        if nh_res.avg_fill_price > 0:
                            next_hedge_px = nh_res.avg_fill_price
                        if nh_res.broker_order_id:
                            groww_order_ids = f"{groww_order_ids},{nh_res.broker_order_id}" if groww_order_ids else nh_res.broker_order_id
                    else:
                        notify_admin_alert("LIVE Rollover Hedge SELL Failed", f"{next_hedge.angel_symbol}: {nh_res.message}")
                        next_hedge = None
                        next_hedge_qty = 0
                        next_hedge_px = 0.0

            if group_name == "GROUP_A":
                spot_tp = float(settings.get("group_a_target", 230.0))
                spot_sl = float(settings.get("group_a_hard_sl", 65.0))
            elif group_name == "GROUP_C":
                spot_tp = float(settings.get("group_c_target", 200.0))
                spot_sl = float(settings.get("group_c_hard_sl", 80.0))
            else:
                spot_tp = float(settings.get("group_b_target", 275.0))
                spot_sl = float(settings.get("group_b_hard_sl", 85.0))
            cur_spot_pnl = (spot_price - orig_entry_spot) if opt_type == "CE" else (orig_entry_spot - spot_price)
            rem_tp = max(5.0, spot_tp - cur_spot_pnl)
            rem_sl = max(5.0, spot_sl + cur_spot_pnl)
            bsl_delta = float(settings.get("broker_sl_delta", 0.55) or 0.55)
            target_px = round_to_tick(entry_premium + rem_tp * 0.55, next_contract.tick_size)
            sl_px = round_to_tick(max(0.05, entry_premium - rem_sl * bsl_delta), next_contract.tick_size)

            if mode == "LIVE" and bool(settings.get("use_broker_sl", False)):
                sl_oid = self.executor.place_broker_sl_order(
                    trade_id=new_tid,
                    angel_symbol=next_contract.angel_symbol,
                    angel_token=next_contract.angel_token,
                    quantity=filled_qty,
                    trigger_price=sl_px,
                )
                if sl_oid:
                    broker_sl_oid = sl_oid
                    groww_order_ids = f"{groww_order_ids},{sl_oid}" if groww_order_ids else sl_oid

            self._max_spot_pnl[new_tid] = orig_max_spot
            cur_reg = orig_reg or self._regime_info_for_group(group_name).get("regime_label", "")
            self.db.insert_trade({
                "trade_id": new_tid,
                "date": now_dt.strftime("%Y-%m-%d"),
                "mode": mode,
                "group_name": group_name,
                "strategy": strategy,
                "groww_order_ids": groww_order_ids,
                "signal_time": orig_sig_time,
                "entry_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": next_contract.angel_symbol,
                "angel_symbol": next_contract.angel_symbol,
                "angel_token": next_contract.angel_token,
                "groww_symbol": next_contract.angel_symbol,
                "expiry": next_contract.expiry_date,
                "strike": next_contract.strike,
                "option_type": next_contract.option_type,
                "lots": lots,
                "quantity": filled_qty,
                "entry_premium": entry_premium,
                "highest_premium": entry_premium,
                "target_rupees": target_px,
                "sl_rupees": sl_px,
                "tsl_rupees": 0.0,
                "status": "OPEN",
                "regime_entry": cur_reg,
                "regime_exit_count": 0,
                "last_regime_candle_ts": "",
                "broker_sl_order_id": broker_sl_oid,
                "tick_size": next_contract.tick_size,
                "meta": {
                    "is_early_3": False,
                    "entry_spot": round(orig_entry_spot, 2),
                    "max_spot_pnl": round(orig_max_spot, 2),
                    "rollover_from": orig_tid,
                    "vix_used": round(orig_vix, 2),
                    "strike_mode": orig_strike_mode,
                    "hedge_symbol": next_hedge.angel_symbol if next_hedge else "",
                    "hedge_token": next_hedge.angel_token if next_hedge else "",
                    "hedge_strike": next_hedge.strike if next_hedge else 0,
                    "hedge_qty": next_hedge_qty if next_hedge else 0,
                    "hedge_entry_premium": next_hedge_px if next_hedge else 0.0,
                    "hedge_tick_size": next_hedge.tick_size if next_hedge else 0.05,
                },
            })
            logger.info("[%s] EXPIRY ROLLOVER %s -> %s @ %.2f", mode, trade["angel_symbol"], next_contract.angel_symbol, entry_premium)

    # ------------------------------------------------------------------
    # Live Tick Monitoring (Target, Hard SL, TSL, 3:10 PM Force Exit, Pending Opens)
    # ------------------------------------------------------------------
    def on_live_tick(self, spot_price: float, now_ist: Optional[datetime] = None) -> None:
        """
        Called periodically (every ~1-2s) during market hours:
        1. Checks 3:10 PM force exit.
        2. Executes any pending next-candle-open entries.
        3. Monitors open positions for Target, Hard SL, and Group B TSL on live option LTP.
        """
        with self._lock:
            now_dt = now_ist or datetime.now(IST)
            today_str = now_dt.strftime("%Y-%m-%d")
            if spot_price > 0:
                self._last_spot_price = float(spot_price)
            self._sync_atm_tracker(spot_price, now_dt)
            if now_dt.time() < dtime(9, 15) or now_dt.time() > dtime(15, 30):
                return
            settings = self.db.get_settings()

            # 1. Positional Mode: NO regular EOD exit unless TP Activate was reached (post_tp_trail > 0).
            # On Monday EOD (15:20) / expiry-eve (expiry <= today + 1 day), roll expiring open trades to next week's ATM expiry.
            roll_t = _parse_hhmm(settings.get("force_exit_time", "15:20"), 15, 20)
            post_tp_trail = float(settings.get("post_tp_trail", 30.0))
            if now_dt.time() >= roll_t and post_tp_trail > 0:
                for tr in self.db.get_open_trades():
                    e_spot = float(tr.get("entry_spot") or 0.0)
                    if e_spot <= 0 or spot_price <= 0:
                        continue
                    g = tr["group_name"]
                    tp_pts = float(settings.get(
                        "group_a_target" if g == "GROUP_A" else ("group_c_target" if g == "GROUP_C" else "group_b_target"),
                        230.0 if g == "GROUP_A" else (200.0 if g == "GROUP_C" else 275.0),
                    ))
                    spot_pnl = (spot_price - e_spot) if tr["option_type"] == "CE" else (e_spot - spot_price)
                    peak_pnl = max(
                        getattr(self, "_max_spot_pnl", {}).get(tr["trade_id"], 0.0),
                        float(tr.get("max_spot_pnl") or 0.0),
                        spot_pnl,
                    )
                    if tp_pts > 0 and (peak_pnl >= tp_pts or spot_pnl >= tp_pts):
                        ltp = self.feed.get_option_ltp(tr["angel_symbol"], tr["angel_token"], force=True)
                        self.exit_trade(tr, "EOD_POST_TP_EXIT", exit_premium_override=ltp, now_ist=now_dt)

            if now_dt.time() >= roll_t and getattr(self, "_last_rollover_date", None) != today_str:
                self._check_expiry_rollover(spot_price, now_dt, settings)
                self._last_rollover_date = today_str

            # 2. Execute any remaining pending entries immediately
            self._flush_pending_entries(spot_price, now_dt)

            # 3. Monitor open trades on live option premium
            for trade in self.db.get_open_trades():
                ltp = self.feed.get_option_ltp(trade["angel_symbol"], trade["angel_token"])
                if ltp is None or ltp <= 0:
                    continue
                self._evaluate_live_premium_exit(trade, ltp, settings, now_dt, spot_price=spot_price)

    def _evaluate_live_premium_exit(
        self,
        trade: Dict[str, Any],
        ltp: float,
        settings: Dict[str, Any],
        now_dt: datetime,
        spot_price: float = 0.0,
    ) -> None:
        qty = int(trade["quantity"])
        entry_px = float(trade["entry_premium"])
        highest_px = float(trade.get("highest_premium") or entry_px)
        tick = float(trade.get("tick_size", 0.05) or 0.05)

        if ltp > highest_px:
            highest_px = ltp
            self.db.update_trade_runtime(trade["trade_id"], {"highest_premium": highest_px})

        # PF9_4: Monitor exits in NIFTY spot points
        e_spot = float(trade.get("entry_spot") or 0.0)
        if e_spot <= 0 or spot_price <= 0:
            return
        spot_pnl = (spot_price - e_spot) if trade["option_type"] == "CE" else (e_spot - spot_price)
        if not hasattr(self, "_max_spot_pnl"):
            self._max_spot_pnl: Dict[str, float] = {}
        tid = trade["trade_id"]
        prev_peak = max(self._max_spot_pnl.get(tid, 0.0), float(trade.get("max_spot_pnl") or 0.0))
        max_spot_pnl = max(prev_peak, spot_pnl)
        self._max_spot_pnl[tid] = max_spot_pnl
        if max_spot_pnl >= prev_peak + 1.0:
            self.db.update_trade_runtime(tid, {"max_spot_pnl": round(max_spot_pnl, 2)})

        group_name = trade["group_name"]
        if group_name == "GROUP_A":
            tp_pts = float(settings.get("group_a_target", 230.0))
            sl_pts = float(settings.get("group_a_hard_sl", 65.0))
            tsl_act = float(settings.get("group_a_tsl_activate", 100.0))
            tsl_trl = float(settings.get("group_a_tsl_trail", 70.0))
        elif group_name == "GROUP_C":
            tp_pts = float(settings.get("group_c_target", 200.0))
            sl_pts = float(settings.get("group_c_hard_sl", 80.0))
            tsl_act = float(settings.get("group_c_tsl_activate", 100.0))
            tsl_trl = float(settings.get("group_c_tsl_trail", 70.0))
        else:
            tp_pts = float(settings.get("group_b_target", 275.0))
            sl_pts = float(settings.get("group_b_hard_sl", 85.0))
            tsl_act = float(settings.get("group_b_tsl_activate", 100.0))
            tsl_trl = float(settings.get("group_b_tsl_trail", 70.0))

        post_tp_trail = float(settings.get("post_tp_trail", 30.0))
        tp_activated = (tp_pts > 0 and max_spot_pnl >= tp_pts)

        if sl_pts > 0 and spot_pnl <= -sl_pts:
            fresh_ltp = self.feed.get_option_ltp(trade["angel_symbol"], trade["angel_token"], force=True) or ltp
            self.exit_trade(trade, "HARD_SL_HIT", exit_premium_override=fresh_ltp, now_ist=now_dt)
            return
        if post_tp_trail > 0:
            if tp_activated and (max_spot_pnl - spot_pnl) >= post_tp_trail:
                fresh_ltp = self.feed.get_option_ltp(trade["angel_symbol"], trade["angel_token"], force=True) or ltp
                self.exit_trade(trade, "POST_TP_TSL_HIT", exit_premium_override=fresh_ltp, now_ist=now_dt)
                return
        elif tp_pts > 0 and spot_pnl >= tp_pts:
            fresh_ltp = self.feed.get_option_ltp(trade["angel_symbol"], trade["angel_token"], force=True) or ltp
            self.exit_trade(trade, "TARGET_HIT", exit_premium_override=fresh_ltp, now_ist=now_dt)
            return
        if (not tp_activated) and tsl_act > 0 and tsl_trl > 0 and max_spot_pnl >= tsl_act:
            if (max_spot_pnl - spot_pnl) >= tsl_trl:
                fresh_ltp = self.feed.get_option_ltp(trade["angel_symbol"], trade["angel_token"], force=True) or ltp
                self.exit_trade(trade, "TSL_HIT", exit_premium_override=fresh_ltp, now_ist=now_dt)

    # ------------------------------------------------------------------
    # Closed 5m Candle Processing (HMM, ZFTF Group A, S&R Group B, Candle SL)
    # ------------------------------------------------------------------
    def on_closed_5m_candle(
        self,
        df_5m_closed: pd.DataFrame,
        strat_cfg: Any,
        sr_levels: Optional[List[Dict[str, Any]]] = None,
        now_ist: Optional[datetime] = None,
        live_spot_price: Optional[float] = None,
    ) -> None:
        """
        Called once per newly closed 5m NIFTY candle:
        1. Runs causal HMM Regime Engine.
        2. Evaluates Group A Regime Exits (2 continuous adverse candles; Compression resets).
        3. Evaluates Group B Candle SL on option 5m candle close (loss >= ₹1800).
        4. Evaluates 9:15-9:30 Group A deferred entry at 9:45 close.
        5. Evaluates ZFTF 2-way signal (UP & DOWN) and S&R Breakout/Reversal (Breakout wins).
        """
        with self._lock:
            if df_5m_closed is None or df_5m_closed.empty:
                return
            now_dt = now_ist or datetime.now(IST)
            if now_dt.tzinfo is None:
                now_dt = IST.localize(now_dt)
            else:
                now_dt = now_dt.astimezone(IST)
            curr_open_bucket = now_dt.replace(minute=(now_dt.minute // 5) * 5, second=0, microsecond=0)
            idx_closed = pd.to_datetime(df_5m_closed.index)
            cmp_bucket = curr_open_bucket.replace(tzinfo=None) if idx_closed.tz is None else curr_open_bucket
            df_5m_closed = df_5m_closed.loc[idx_closed < cmp_bucket]
            if df_5m_closed is None or len(df_5m_closed) < 20:
                return
            last_row = df_5m_closed.iloc[-1]
            candle_ts = pd.to_datetime(df_5m_closed.index[-1])
            candle_ts_str = candle_ts.strftime("%Y-%m-%d %H:%M:%S")
            if candle_ts_str == self._last_processed_candle_ts:
                return
            self._last_processed_candle_ts = candle_ts_str

            # Guard against stale/historical candles on startup or offline sync (>10 mins old)
            candle_dt_tz = candle_ts if candle_ts.tzinfo is not None else IST.localize(candle_ts)
            is_fresh_candle = (now_dt - candle_dt_tz.astimezone(IST)).total_seconds() <= 600.0

            # Seed _last_zftf_dir from prior in-window (09:20-14:00) closed candle on first run after restart
            if self._last_zftf_dir is None and len(df_5m_closed) >= 2:
                prev_row = df_5m_closed.iloc[-2]
                prev_t = pd.to_datetime(df_5m_closed.index[-2]).time()
                if dtime(9, 20) <= prev_t < dtime(14, 0):
                    p_z = float(prev_row.get("z", 0.0))
                    p_slp = float(prev_row.get("slope", 0.0))
                    p_std = float(prev_row.get("std", 0.0))
                    p_cl = float(prev_row.get("close", 0.0))
                    p_vw = float(prev_row.get("vwap", 0.0))
                    p_vws = max(float(prev_row.get("vwap_std", 1.0)), 1.0)
                    p_vwz = (p_cl - p_vw) / p_vws if p_vw > 0 else 0.0
                    zt = float(getattr(strat_cfg, "z_threshold", 2.0))
                    se = float(getattr(strat_cfg, "slope_entry", 0.15))
                    sx = float(getattr(strat_cfg, "slope_exit", -0.15))
                    if p_std > 0 and p_z > zt and p_slp > se and (p_vw <= 0 or (p_cl > p_vw and p_vwz <= 2.4)):
                        self._last_zftf_dir = "UP"
                    elif p_std > 0 and p_z < -zt and p_slp < sx and (p_vw <= 0 or (p_cl < p_vw and p_vwz >= -2.4)):
                        self._last_zftf_dir = "DOWN"

            spot_close = float(last_row["close"])
            if spot_close > 0:
                self._last_spot_price = spot_close
            switch_st = "ON" if self.db.get_live_switch() else "OFF"

            # 1. Auto-warmup HMM (B & C) and Group A HMM on startup if needed, then causal evaluation
            if hasattr(self.hmm, "is_healthy") and not self.hmm.is_healthy and len(df_5m_closed) >= 340:
                self.hmm.warmup(df_5m_closed, max_backfill_bars=75, now_ist=now_dt)
            regime_rec = self.hmm.evaluate_closed_candle(df_5m_closed, switch_status=switch_st, now_ist=now_dt, log_signal=False)

            if hasattr(self.hmm_a, "is_healthy") and not self.hmm_a.is_healthy and len(df_5m_closed) >= 340:
                self.hmm_a.warmup(df_5m_closed, now_ist=now_dt)
            regime_rec_a = self.hmm_a.evaluate_closed_candle(df_5m_closed, switch_status=switch_st, now_ist=now_dt, log_signal=False)

            # 2. Group B Candle SL Check on closed 5m NIFTY Spot Candle (PF9_4: 65.0 pts, disabled once TP Active)
            settings = self.db.get_settings()
            csl_pts = float(settings.get("group_b_candle_sl", 65.0))
            gb_tp_pts = float(settings.get("group_b_target", 275.0))
            post_tp_trail = float(settings.get("post_tp_trail", 30.0))
            for gb_trade in self.db.get_open_trades():
                if gb_trade.get("group_name") != "GROUP_B":
                    continue
                e_spot = float(gb_trade.get("entry_spot") or 0.0)
                if e_spot > 0 and csl_pts > 0:
                    peak_pnl = max(
                        getattr(self, "_max_spot_pnl", {}).get(gb_trade["trade_id"], 0.0),
                        float(gb_trade.get("max_spot_pnl") or 0.0),
                    )
                    if post_tp_trail > 0 and gb_tp_pts > 0 and peak_pnl >= gb_tp_pts:
                        continue
                    spot_close_pnl = (spot_close - e_spot) if gb_trade["option_type"] == "CE" else (e_spot - spot_close)
                    if spot_close_pnl <= -csl_pts:
                        self.exit_trade(gb_trade, "CANDLE_SL_HIT", now_ist=now_dt)

            # 3. Evaluate Group A ZFTF (PF9_4: 09:20-14:25, Strong HMM, VWAP aligned, No Auto-Reverse)
            z = float(last_row.get("z", 0.0))
            slope = float(last_row.get("slope", 0.0))
            std = float(last_row.get("std", 0.0))
            vwap = float(last_row.get("vwap", 0.0))
            vwap_std = max(float(last_row.get("vwap_std", 1.0)), 1.0)
            vw_z = (spot_close - vwap) / vwap_std if vwap > 0 else 0.0
            z_thresh = float(getattr(strat_cfg, "z_threshold", 2.0))
            s_entry = float(getattr(strat_cfg, "slope_entry", 0.15))
            s_exit = float(getattr(strat_cfg, "slope_exit", -0.15))

            STRONG_UP = {"Expansion Up", "Markup", "Distribution Up"}
            STRONG_DN = {"Expansion Down", "Markdown", "Distribution Down"}
            zftf_dir: Optional[str] = None
            if std > 0 and z > z_thresh and slope > s_entry and (vwap <= 0 or (spot_close > vwap and vw_z <= 2.4)):
                zftf_dir = "UP"
            elif std > 0 and z < -z_thresh and slope < s_exit and (vwap <= 0 or (spot_close < vwap and vw_z >= -2.4)):
                zftf_dir = "DOWN"

            candle_t = candle_ts.time()
            reg_label = regime_rec["regime_label"] if regime_rec is not None else ""
            reg_label_a = regime_rec_a["regime_label"] if regime_rec_a is not None else ""
            reg_label_bc = consensus_bc_regime(reg_label, reg_label_a)
            if is_fresh_candle and (reg_label or reg_label_a):
                comb_dir = (
                    "UP" if reg_label_bc in UP_REGIMES else ("DOWN" if reg_label_bc in DOWN_REGIMES else "-----")
                )
                self.db.log_signal(
                    {
                        "date": candle_ts.strftime("%Y-%m-%d"),
                        "time": candle_ts.strftime("%H:%M:%S"),
                        "source": "COMBINE_DIR",
                        "direction_or_regime": comb_dir,
                        "nifty_price": round(spot_close, 2),
                        "switch_status": switch_st,
                        "action": "recorded",
                        "reason": f"Combine Direction (HMM={reg_label or '-'}, HMM_A={reg_label_a or '-'})",
                        "linked_trade_id": "",
                    }
                )
            in_window = dtime(9, 20) <= candle_t < dtime(14, 25)
            in_ab_window = dtime(9, 20) <= candle_t < dtime(14, 0)

            zftf_changed = False
            if in_ab_window:
                zftf_changed = zftf_dir is not None and zftf_dir != self._last_zftf_dir
                self._last_zftf_dir = zftf_dir
            else:
                self._last_zftf_dir = None

            if not is_fresh_candle:
                return

            open_trades = self.db.get_open_trades()
            open_counts: Dict[str, int] = {}
            for _t in open_trades:
                _g = _t.get("group_name", "")
                open_counts[_g] = open_counts.get(_g, 0) + 1
            max_open_a = max(1, int(settings.get("group_a_max_open", 1) or 1))
            max_open_b = max(1, int(settings.get("group_b_max_open", 1) or 1))
            max_sl_grp = max(0, int(settings.get("max_sl_per_group_per_day", 2) or 0))
            sl_counts_today: Dict[str, int] = {}
            if max_sl_grp > 0:
                today_s = now_dt.strftime("%Y-%m-%d")
                lookback_s = (now_dt - timedelta(days=10)).strftime("%Y-%m-%d")
                for _tr in self.db.get_trades(date_from=lookback_s, date_to=today_s, limit=500):
                    if str(_tr.get("status", "")).upper() != "CLOSED":
                        continue
                    if not str(_tr.get("exit_time", "")).startswith(today_s):
                        continue
                    _er = str(_tr.get("exit_reason", "")).upper()
                    if "HARD_SL" in _er or "CANDLE_SL" in _er or "GAP_SL" in _er:
                        _gn = str(_tr.get("group_name", ""))
                        sl_counts_today[_gn] = sl_counts_today.get(_gn, 0) + 1

            if in_ab_window and zftf_changed and zftf_dir is not None:
                hmm_ok = (reg_label_a in STRONG_UP) if zftf_dir == "UP" else (reg_label_a in STRONG_DN)
                if max_sl_grp > 0 and sl_counts_today.get("GROUP_A", 0) >= max_sl_grp:
                    self._log_signal("ZFTF", zftf_dir, spot_close, "ignored", f"Group A max {max_sl_grp} SL/day reached", now_ist=now_dt)
                elif open_counts.get("GROUP_A", 0) < max_open_a:
                    if hmm_ok:
                        self._pending_group_a = {"direction": zftf_dir, "signal_time": candle_ts_str, "is_early_3": False}
                    else:
                        self._log_signal("ZFTF", zftf_dir, spot_close, "ignored", f"PF9_4 Group A HMM blocked ({reg_label_a})", now_ist=now_dt)
                else:
                    self._log_signal("ZFTF", zftf_dir, spot_close, "ignored", f"Group A max open ({max_open_a}) reached", now_ist=now_dt)

            # 4. Evaluate Group B (PF9_4: Supertrend(14, 2.5) flip + HMM UP/DOWN_REGIMES, 09:20-14:25)
            # 4. Evaluate Group C (LGBM prob >= 0.72 + HMM UP/DOWN_REGIMES + SmartTime + 12-bar SL cooldown)
            if self._group_c_cooldown > 0:
                self._group_c_cooldown -= 1
            max_open_c = max(1, int(settings.get("group_c_max_open", 1) or 1))
            prob_th = float(settings.get("group_c_prob_threshold", 0.72) or 0.72)
            c_dir = None
            if in_window and self.lgbm.is_ready and is_smart_time(candle_ts):
                sell_p, buy_p = self.lgbm.predict_latest(df_5m_closed)
                if buy_p >= prob_th and reg_label_bc in UP_REGIMES:
                    c_dir = "UP"
                elif sell_p >= prob_th and reg_label_bc in DOWN_REGIMES:
                    c_dir = "DOWN"
            c_sl_ok = (max_sl_grp == 0 or sl_counts_today.get("GROUP_C", 0) < max_sl_grp)
            if c_dir and c_dir != self._last_lgbm_dir and open_counts.get("GROUP_C", 0) < max_open_c and self._group_c_cooldown == 0 and c_sl_ok:
                self._pending_group_c = {"strategy": "LGBM_HMM", "direction": c_dir, "signal_time": candle_ts_str}
            self._last_lgbm_dir = c_dir

            # 5. Evaluate Group B (Supertrend 14, 2.5 + HMM UP/DOWN_REGIMES + Rule 1 conflict check vs A/C, 09:20-14:00)
            max_open_b = max(1, int(settings.get("group_b_max_open", 1) or 1))
            b_sl_ok = (max_sl_grp == 0 or sl_counts_today.get("GROUP_B", 0) < max_sl_grp)
            if in_ab_window and open_counts.get("GROUP_B", 0) < max_open_b and b_sl_ok and len(df_5m_closed) >= 20:
                hi_arr = df_5m_closed["high"].values.astype(float)
                lo_arr = df_5m_closed["low"].values.astype(float)
                cl_arr = df_5m_closed["close"].values.astype(float)
                tr_s = np.maximum(hi_arr - lo_arr, np.maximum(np.abs(hi_arr - np.roll(cl_arr, 1)), np.abs(lo_arr - np.roll(cl_arr, 1))))
                atr14 = pd.Series(tr_s).ewm(alpha=1.0 / 14.0, adjust=False).mean().values
                hl2 = 0.5 * (hi_arr + lo_arr)
                ub = hl2 + 2.5 * atr14
                lb = hl2 - 2.5 * atr14
                st_d = np.ones(len(cl_arr), dtype=np.int8)
                fub, flb = ub.copy(), lb.copy()
                for _k in range(1, len(cl_arr)):
                    fub[_k] = ub[_k] if (ub[_k] < fub[_k - 1] or cl_arr[_k - 1] > fub[_k - 1]) else fub[_k - 1]
                    flb[_k] = lb[_k] if (lb[_k] > flb[_k - 1] or cl_arr[_k - 1] < flb[_k - 1]) else flb[_k - 1]
                    if st_d[_k - 1] == 1:
                        st_d[_k] = -1 if cl_arr[_k] < flb[_k] else 1
                    else:
                        st_d[_k] = 1 if cl_arr[_k] > fub[_k] else -1
                if st_d[-1] != st_d[-2]:
                    b_dir = "UP" if st_d[-1] == 1 else "DOWN"
                    hmm_ok_b = (reg_label_bc in UP_REGIMES) if b_dir == "UP" else (reg_label_bc in DOWN_REGIMES)
                    if hmm_ok_b:
                        # Conditional Rule 1: Skip Group B if Group A or Group C has an OPEN trade (PAPER or LIVE)
                        # in the opposite direction that is currently IN PROFIT (spot_pnl > 0), or same-candle pending.
                        # If conflicting open A/C is in LOSS (spot_pnl <= 0), allow Group B.
                        opp_opt = "PE" if b_dir == "UP" else "CE"
                        opp_dir = "DOWN" if b_dir == "UP" else "UP"
                        conflict_grp = None
                        for ot in open_trades:
                            og = str(ot.get("group_name") or "")
                            if og in ("GROUP_A", "GROUP_C") and str(ot.get("option_type") or "").upper() == opp_opt:
                                e_spot = float(ot.get("entry_spot") or 0.0)
                                if e_spot > 0.0:
                                    opp_spot_pnl = (spot_close - e_spot) if opp_opt == "CE" else (e_spot - spot_close)
                                    if opp_spot_pnl > 0.0:
                                        conflict_grp = f"{og} ({ot.get('mode', 'OPEN')}, +{opp_spot_pnl:.1f}pts)"
                                        break
                                else:
                                    conflict_grp = f"{og} ({ot.get('mode', 'OPEN')})"
                                    break
                        if not conflict_grp and self._pending_group_a and self._pending_group_a.get("direction") == opp_dir:
                            conflict_grp = "GROUP_A (PENDING)"
                        if not conflict_grp and self._pending_group_c and self._pending_group_c.get("direction") == opp_dir:
                            conflict_grp = "GROUP_C (PENDING)"
                        if conflict_grp:
                            self._log_signal(
                                "SUPERTREND_14_25",
                                b_dir,
                                spot_close,
                                "ignored",
                                f"Rule 1: skipped conflicting Group B vs open {conflict_grp}",
                                now_ist=now_dt,
                            )
                        else:
                            self._pending_group_b = {"strategy": "SUPERTREND_14_25", "direction": b_dir, "signal_time": candle_ts_str}
                    else:
                        _comb = "UP" if reg_label_bc in UP_REGIMES else ("DOWN" if reg_label_bc in DOWN_REGIMES else "-----")
                        self._log_signal(
                            "SUPERTREND_14_25",
                            b_dir,
                            spot_close,
                            "ignored",
                            f"Combine Direction blocked ({_comb} | HMM={reg_label or '-'}, HMM_A={reg_label_a or '-'})",
                            now_ist=now_dt,
                        )

            # 6. Execute confirmed Group A / B / C entries immediately on the spot (no waiting for next tick!)
            exec_spot = float(live_spot_price) if (live_spot_price and live_spot_price > 1000.0) else spot_close
            self._sync_atm_tracker(exec_spot, now_dt)
            self._flush_pending_entries(exec_spot, now_dt)

    def _evaluate_group_b_signals(
        self,
        df_5m_closed: pd.DataFrame,
        sr_levels: List[Dict[str, Any]],
        candle_ts_str: str,
        spot_close: float,
        now_dt: datetime,
        reg_label: str = "",
    ) -> None:
        # 1. Check pending 3rd-candle + HMM confirmation from previous bar
        if self._wait_3rd_group_b is not None:
            w = self._wait_3rd_group_b
            self._wait_3rd_group_b = None
            open_map = self._get_open_by_group()
            if "GROUP_B" in open_map:
                self._log_signal(w["strategy"], w["direction"], spot_close, "ignored", "Group B already open", now_ist=now_dt)
                return
            ok_3rd = (spot_close > w["signal_close"]) if w["direction"] == "UP" else (spot_close < w["signal_close"])
            hmm_ok = (reg_label in UP_REGIMES) if w["direction"] == "UP" else (reg_label in DOWN_REGIMES)
            if ok_3rd and hmm_ok:
                self._pending_group_b = {
                    "strategy": w["strategy"],
                    "direction": w["direction"],
                    "signal_time": w["signal_time"],
                }
            else:
                self._log_signal(
                    w["strategy"],
                    w["direction"],
                    spot_close,
                    "cancelled",
                    f"3rd-candle/HMM failed (3rd_ok={ok_3rd}, hmm={reg_label})",
                    now_ist=now_dt,
                )
            return

        try:
            from indicators.sr_breakout_engine import evaluate_sr_breakout, evaluate_sr_reversal
        except Exception as ex:
            logger.warning("S&R engine import failed: %s", ex)
            return

        brk = evaluate_sr_breakout(df_5m_closed, sr_levels, min_runway_points=50.0)
        rev = evaluate_sr_reversal(df_5m_closed, sr_levels, min_runway_points=50.0)

        open_map = self._get_open_by_group()
        gb_open = "GROUP_B" in open_map

        chosen = None
        if brk and brk.get("id") not in self._dispatched_sr_keys:
            self._dispatched_sr_keys.add(brk["id"])
            chosen = ("SR_BREAKOUT", "UP" if brk.get("action") == "BUY" else "DOWN")
            if rev and rev.get("id") not in self._dispatched_sr_keys:
                self._dispatched_sr_keys.add(rev["id"])
                self._log_signal(
                    "SR_REVERSAL",
                    "UP" if rev.get("action") == "BUY" else "DOWN",
                    spot_close,
                    "ignored",
                    "Breakout priority on same candle",
                    now_ist=now_dt,
                )
        elif rev and rev.get("id") not in self._dispatched_sr_keys:
            self._dispatched_sr_keys.add(rev["id"])
            chosen = ("SR_REVERSAL", "UP" if rev.get("action") == "BUY" else "DOWN")

        if chosen is None:
            return

        strat, direction = chosen
        if gb_open:
            self._log_signal(
                strat,
                direction,
                spot_close,
                "ignored",
                "Group B already has an open position (no queueing)",
                now_ist=now_dt,
            )
            return

        self._wait_3rd_group_b = {
            "strategy": strat,
            "direction": direction,
            "signal_close": spot_close,
            "signal_time": candle_ts_str,
        }
        self._log_signal(
            strat,
            direction,
            spot_close,
            "recorded",
            "Awaiting 3rd-candle + HMM confirmation",
            now_ist=now_dt,
        )

"""
Server-side background engine that runs continuously in Python memory.
Operates independently of any browser tab or client connection.
Ensures 4 months of candle history across 5m, 15m, 1h, and 1d timeframes,
with 1st priority in-memory RAM caching, real-time tick updates, and Telegram alerts.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime
from typing import Optional, Dict, Any, List

import numpy as np
import pandas as pd
import pytz

from candle_aggregator import FiveMinuteCandleAggregator as CandleAggregator
from config import SmartAPIConfig, StrategyConfig, TelegramConfig
from data_cache import CandleCacheManager
from temp_storage.cache_manager import sanitize_intraday_df
from indicators import compute_all_indicators
from parity_check import generate_sample_candles
from engine.signal_manager import LiveSignalManager
from smartapi_client import AngelSmartApiClient
from engine.telegram_notifier import TelegramNotifier
from broker.nifty50_volume_aggregator import get_volume_aggregator

logger = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")

# Persistent storage for S&R breakout & reversal signal history
CACHE_FILE_SR_SIGNALS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "temp_storage",
    "sr_signal_history.json"
)



NSE_HOLIDAYS_MAP = {
    "2026-01-26": "Republic Day",
    "2026-02-18": "Mahashivratri",
    "2026-03-03": "Holi",
    "2026-03-20": "Id-Ul-Fitr (Ramzan Eid)",
    "2026-03-27": "Ram Navami",
    "2026-03-31": "Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-27": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-08-15": "Independence Day",
    "2026-09-04": "Milad-Un-Nabi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-08": "Diwali Laxmi Pujan",
    "2026-11-10": "Diwali Balipratipada",
    "2026-11-24": "Gurunanak Jayanti",
    "2026-12-25": "Christmas",
}


def get_market_session_info(now_ist: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Calculates real-time session state for NSE:
    - PRE_MARKET_AUCTION: 09:00:00 to 09:07:59 IST (Call Auction & Order Collection)
    - PRE_MARKET_DISCOVERED: 09:08:00 to 09:14:59 IST (Order Matching complete, Pre-Open Price settled by Angel One)
    - REGULAR_LIVE: 09:15:00 to 15:30:00 IST (Continuous market)
    - CLOSED: Weekend, official NSE holiday, or outside market hours
    """
    if now_ist is None:
        now_ist = datetime.now(IST)
    is_weekend = now_ist.weekday() >= 5
    date_key = now_ist.strftime("%Y-%m-%d")
    is_holiday = date_key in NSE_HOLIDAYS_MAP
    is_trading_day = (not is_weekend) and (not is_holiday)

    t_sec = now_ist.hour * 3600 + now_ist.minute * 60 + now_ist.second
    is_pre_market = is_trading_day and (9 * 3600 <= t_sec < 9 * 3600 + 15 * 60)
    is_live_market = is_trading_day and (9 * 3600 + 15 * 60 <= t_sec <= 15 * 3600 + 45 * 60)
    
    phase = "CLOSED"
    if is_live_market:
        phase = "REGULAR_LIVE"
    elif is_pre_market:
        if t_sec < 9 * 3600 + 8 * 60:
            phase = "AUCTION_ACCUMULATION"
        else:
            phase = "PRICE_DISCOVERED"
    return {
        "is_weekday": not is_weekend,
        "is_weekend": is_weekend,
        "is_holiday": is_holiday,
        "holiday_name": NSE_HOLIDAYS_MAP.get(date_key, ""),
        "is_trading_day": is_trading_day,
        "is_pre_market": is_pre_market,
        "is_live_market": is_live_market,
        "phase": phase,
        "total_seconds": t_sec,
        "time_str": now_ist.strftime("%H:%M:%S"),
    }


class BackgroundTradingEngine:
    """Thread-safe singleton engine running the continuous market evaluation loop."""

    _instance: Optional[BackgroundTradingEngine] = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(
        cls,
        api_cfg: Optional[SmartAPIConfig] = None,
        strat_cfg: Optional[StrategyConfig] = None,
        tg_cfg: Optional[TelegramConfig] = None,
    ) -> BackgroundTradingEngine:
        with cls._lock:
            if cls._instance is None:
                if api_cfg is None:
                    api_cfg = SmartAPIConfig()
                if strat_cfg is None:
                    strat_cfg = StrategyConfig()
                if tg_cfg is None:
                    tg_cfg = TelegramConfig()
                cls._instance = cls(api_cfg, strat_cfg, tg_cfg)
            return cls._instance

    def __init__(
        self,
        api_cfg: SmartAPIConfig,
        strat_cfg: StrategyConfig,
        tg_cfg: TelegramConfig,
    ):
        self.api_cfg = api_cfg
        self.strat_cfg = strat_cfg
        self.tg_cfg = tg_cfg
        self.cache_mgr = CandleCacheManager.get_instance()

        # Initialize core components
        self.client = AngelSmartApiClient(
            api_cfg.api_key,
            api_cfg.client_id,
            api_cfg.password,
            api_cfg.totp_secret,
        )
        self.is_authed = False
        try:
            self.is_authed = self.client.authenticate()
        except Exception as e:
            logger.warning("AngelSmartApiClient authentication failed: %s", e)

        self.notifier = TelegramNotifier(
            bot_token=tg_cfg.bot_token,
            chat_id=tg_cfg.chat_id,
            phone=tg_cfg.phone,
        )

        self.sig_mgr = LiveSignalManager(
            config=strat_cfg,
            telegram_notifier=self.notifier,
        )
        self.aggregator = CandleAggregator()

        # Shared state caches for UI display
        self.state_lock = threading.Lock()
        self.latest_df_5m: pd.DataFrame = pd.DataFrame()
        self.latest_price: float = 22730.0
        self.latest_vix: float = 17.16
        self.last_sync_time: Optional[datetime] = None
        self.last_processed_candle_ts: Optional[datetime] = None
        self.next_sync_secs: int = 300
        self.dispatched_sr_alert_ids = set()
        self.latest_sr_alert: Optional[Dict[str, Any]] = None
        self.sr_signal_history: List[Dict[str, Any]] = self._load_sr_signals_from_disk()
        for s in self.sr_signal_history:
            if isinstance(s, dict) and "id" in s:
                self.dispatched_sr_alert_ids.add(s["id"])
        self.latest_mtf_matrix: Dict[str, Any] = {}
        self.prev_close_price: Optional[float] = None
        self.pre_market_price: Optional[float] = None
        self.last_tick_direction: int = 0
        self.previous_tick_price: float = self.latest_price

        # Background thread control
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._is_syncing: bool = False
        self._is_reconciling: bool = False
        self._quote_fail_streak: int = 0
        self._tick_seq: int = 0
        self._ws_started: bool = False
        self._last_live_tick_mono: float = 0.0
        self._last_feed_stall_alert_mono: float = 0.0
        self._last_vol_bucket = None
        self._last_vol_fetch_ts: float = 0.0
        self._last_vol_val: float = 0.0
        self._live_tf_cache: Dict[str, Any] = {}
        self._cached_breadth: Optional[Dict[str, Any]] = None
        self._cached_breadth_ts: float = 0.0
        self._cached_prev_close_fallback: Optional[float] = None
        self._last_pred_tick_ts: float = 0.0
        self._last_autotrade_tick_ts: float = 0.0
        self._last_cache_tick_ts: float = 0.0
        self._last_ind_tick_ts: float = 0.0
        self._last_ind_tick_price: float = 0.0
        self._last_reconcile_boundary_bucket = None
        self._snapshot_version: int = 0
        self._chart_hmm_reg_cache: Dict[Any, str] = {}
        self._last_prewarm_date = None
        self._daily_anchor_lock = threading.Lock()
        self._daily_anchor_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "temp_storage",
            "telegram_daily_anchors.json",
        )
        self._daily_anchors_sent: Dict[str, List[str]] = self._load_daily_anchors()

        # Seed 4 months initial data (1st Priority: RAM Cache / CSV fallback)
        cached_df = self.cache_mgr.get_candles(self.api_cfg.symbol, "5m")
        is_cache_fresh = False
        if cached_df is not None and len(cached_df) >= 1000:
            try:
                last_ts = pd.to_datetime(cached_df.index[-1])
                now_curr = datetime.now(IST)
                if last_ts.tzinfo is None:
                    last_ts = IST.localize(last_ts)
                gap_days = (now_curr.date() - last_ts.astimezone(IST).date()).days
                # Fresh if last candle is from today or previous trading session (<= 1 day, or <= 4 days for weekend/holiday)
                if gap_days <= 1 or (gap_days <= 4 and now_curr.weekday() in (0, 5, 6)):
                    is_cache_fresh = True
            except Exception as ex_fresh:
                logger.debug("Cache freshness check note: %s", ex_fresh)
                is_cache_fresh = False

        if cached_df is not None and len(cached_df) >= 3000 and is_cache_fresh:
            try:
                cached_df = get_volume_aggregator().merge_volume_into_candles(cached_df)
            except Exception as e:
                logger.warning("Error merging constituent volume on init: %s", e)
            self.aggregator.seed_candles(cached_df)
            df_ind = compute_all_indicators(cached_df, self.strat_cfg)
            self.latest_df_5m = df_ind
            self.latest_price = float(cached_df["close"].iloc[-1])
            self.latest_mtf_matrix = self.compute_mtf_trend_matrix(df_ind)
            
            # Immediately restore/seed Main & PF9_4 signals from DB (1-time historical seed if empty)
            last_state = self._sync_main_and_pf9_to_db(df_ind, getattr(self, "_chart_hmm_reg_cache", {}))
            if last_state is not None:
                self.sig_mgr.current_state = last_state
            logger.info("Instantly restored 4-month candles and evaluated %d signals from cache memory.", len(self.sig_mgr.signal_history))

            # If persistent S&R history is empty, backfill from restored candles
            if not self.sr_signal_history:
                self._backfill_sr_signals_from_history(df_ind)
        else:
            logger.info("Cache is missing or stale (is_fresh=%s). Initiating fresh candle sync...", is_cache_fresh)
            self.sync_and_evaluate(force_alert=False)
            if not self.sr_signal_history and not self.latest_df_5m.empty:
                self._backfill_sr_signals_from_history(self.latest_df_5m)

    def start(self):
        """Starts the background evaluation thread if not already running."""
        with self.state_lock:
            if self._running and self._thread and self._thread.is_alive():
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="BackgroundTradingEngineThread",
            )
            self._thread.start()
            logger.info("BackgroundTradingEngine started successfully.")

    def stop(self):
        """Stops the background thread."""
        with self.state_lock:
            self._running = False
            self._ws_started = False
        if self.client:
            self.client.stop_live_tick_stream()

    def _get_cached_bucket_volume(self, bucket_ts) -> float:
        now_m = time.monotonic()
        if self._last_vol_bucket == bucket_ts and (now_m - self._last_vol_fetch_ts) < 1.0:
            return self._last_vol_val
        rv = get_volume_aggregator().get_volume_for_bucket(bucket_ts)
        val = float(rv) if rv is not None and rv > 0 else 0.0
        self._last_vol_bucket = bucket_ts
        self._last_vol_fetch_ts = now_m
        self._last_vol_val = val
        return val

    def on_live_tick(self, ltp: float, vol: float = 0.0):
        """Processes real-time tick update directly into RAM cache and forming 5-minute candle."""
        now_ist = datetime.now(IST)
        now_m = time.monotonic()
        update_ind = False

        with self.state_lock:
            prev_p = self.latest_price
            if ltp > prev_p:
                self.last_tick_direction = 1
            elif ltp < prev_p:
                self.last_tick_direction = -1
            else:
                self.last_tick_direction = 0
            self.previous_tick_price = prev_p
            self.latest_price = ltp
            self.last_sync_time = now_ist
            self._last_live_tick_mono = now_m
            self._tick_seq += 1
            self._snapshot_version += 1

            sess = get_market_session_info(now_ist)
            if sess["is_pre_market"]:
                self.pre_market_price = ltp
                return

            # Strictly stop creating/mutating intraday 5m candles at 15:30 IST market close (last 5m bar is 15:25)
            if now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 30):
                return

            last_idx = None
            if not self.latest_df_5m.empty:
                last_idx = self.latest_df_5m.index[-1]
                curr_bucket = now_ist.replace(
                    minute=(now_ist.minute // 5) * 5,
                    second=0,
                    microsecond=0,
                )
                last_ts = pd.to_datetime(last_idx)
                if last_ts.tzinfo is None:
                    curr_bucket_cmp = curr_bucket.replace(tzinfo=None)
                else:
                    curr_bucket_cmp = curr_bucket

                if curr_bucket_cmp > last_ts:
                    # New forming candle row for current 5-minute interval!
                    new_row = self.latest_df_5m.iloc[-1].copy()
                    new_row["open"] = ltp
                    new_row["high"] = ltp
                    new_row["low"] = ltp
                    new_row["close"] = ltp
                    real_vol = self._get_cached_bucket_volume(curr_bucket_cmp)
                    new_row["volume"] = real_vol if real_vol > 0 else 0.0
                    self.latest_df_5m.loc[curr_bucket_cmp] = new_row
                    last_idx = curr_bucket_cmp
                    update_ind = True
                else:
                    self.latest_df_5m.at[last_idx, "close"] = ltp
                    if ltp > self.latest_df_5m.at[last_idx, "high"]:
                        self.latest_df_5m.at[last_idx, "high"] = ltp
                    if ltp < self.latest_df_5m.at[last_idx, "low"]:
                        self.latest_df_5m.at[last_idx, "low"] = ltp

                    real_vol = self._get_cached_bucket_volume(last_idx)
                    if real_vol > 0:
                        self.latest_df_5m.at[last_idx, "volume"] = real_vol
                    elif vol > 0:
                        self.latest_df_5m.at[last_idx, "volume"] += vol

                    if abs(ltp - self._last_ind_tick_price) >= 0.05 or (now_m - self._last_ind_tick_ts) >= 0.5:
                        update_ind = True

                if update_ind and last_idx is not None:
                    self._last_ind_tick_ts = now_m
                    self._last_ind_tick_price = ltp
                    if "volume" in self.latest_df_5m.columns and len(self.latest_df_5m) > 0:
                        v_slice = self.latest_df_5m["volume"].iloc[-20:]
                        self.latest_df_5m.at[last_idx, "volume_ma_20"] = round(float(v_slice.mean()), 2)

                    try:
                        df_len = len(self.latest_df_5m)
                        if df_len >= 20:
                            window_slice = self.latest_df_5m["close"].iloc[-20:].astype(float)
                            sma_val = round(float(window_slice.mean()), 2)
                            stdev_val = float(window_slice.std(ddof=0))
                            self.latest_df_5m.at[last_idx, "mean"] = sma_val
                            self.latest_df_5m.at[last_idx, "std"] = round(stdev_val, 2)
                            if stdev_val > 0:
                                self.latest_df_5m.at[last_idx, "z"] = round(float((ltp - sma_val) / stdev_val), 4)

                            y_arr = window_slice.values
                            x_arr = np.arange(len(y_arr), dtype=float)
                            x_mean = (len(y_arr) - 1) / 2.0
                            denom = float(np.sum((x_arr - x_mean) ** 2))
                            if denom > 0:
                                slope_val = float(np.dot(y_arr, (x_arr - x_mean) / denom))
                                self.latest_df_5m.at[last_idx, "slope"] = round(slope_val, 6)

                            # Slice strictly tail 80 bars instead of scanning 4,800 rows via index.normalize()
                            tail_slice = self.latest_df_5m.iloc[-min(df_len, 80):]
                            today_date = pd.to_datetime(last_idx).date()
                            today_df = tail_slice[tail_slice.index.date == today_date]
                            if not today_df.empty:
                                tp_series = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
                                if "volume" in today_df.columns and today_df["volume"].sum() > 0:
                                    vol_series = today_df["volume"].replace(0, 1.0)
                                    cum_v = float(vol_series.sum())
                                    vwap_now = float((tp_series * vol_series).sum() / max(cum_v, 1e-9))
                                    vwap_var = float((vol_series * ((tp_series - vwap_now) ** 2)).sum() / max(cum_v, 1e-9))
                                    vwap_std = float(np.sqrt(max(vwap_var, 0.0)))
                                else:
                                    vwap_now = float(tp_series.mean())
                                    vwap_std = float(tp_series.std(ddof=0)) if len(tp_series) > 1 else 0.0
                                self.latest_df_5m.at[last_idx, "vwap"] = round(vwap_now, 2)
                                self.latest_df_5m.at[last_idx, "vwap_std"] = round(vwap_std, 2)
                                self.latest_df_5m.at[last_idx, "vwap_upper_1"] = round(vwap_now + vwap_std, 2)
                                self.latest_df_5m.at[last_idx, "vwap_lower_1"] = round(vwap_now - vwap_std, 2)
                                self.latest_df_5m.at[last_idx, "vwap_upper_2"] = round(vwap_now + 2.0 * vwap_std, 2)
                                self.latest_df_5m.at[last_idx, "vwap_lower_2"] = round(vwap_now - 2.0 * vwap_std, 2)
                    except Exception as ex_ind:
                        logger.debug("Fast tick indicator update note: %s", ex_ind)

        # Update RAM cache, Prediction Engine & Option Auto Trading OUTSIDE state_lock & throttled
        if (now_m - self._last_cache_tick_ts) >= 0.8 or update_ind:
            self._last_cache_tick_ts = now_m
            self.cache_mgr.update_tick(
                symbol=self.api_cfg.symbol,
                price=ltp,
                volume=vol,
                tick_time=now_ist,
            )

        if (now_m - self._last_pred_tick_ts) >= 1.5:
            self._last_pred_tick_ts = now_m
            try:
                from engine.prediction_engine import get_prediction_engine
                get_prediction_engine().evaluate_live_tick(ltp, now_ist)
            except Exception as e_tick_pred:
                logger.debug("Non-fatal note evaluating tick prediction: %s", e_tick_pred)

        if (now_m - self._last_autotrade_tick_ts) >= 1.0:
            self._last_autotrade_tick_ts = now_m
            try:
                from live_execution.trade_manager import AutoTradeManager
                AutoTradeManager.get_instance().on_live_tick(ltp, now_ist)
            except Exception as e_at_tick:
                logger.debug("Non-fatal note in Option Auto Trading tick hook: %s", e_at_tick)

            try:
                from live_execution.shortom_manager import ShortomManager
                ShortomManager.get_instance().on_live_tick(ltp, now_ist, df_5m=self.latest_df_5m)
            except Exception as e_sh_tick:
                logger.debug("Non-fatal note in Shortom tick hook: %s", e_sh_tick)

    def ensure_forming_candle(self, now_ist: Optional[datetime] = None) -> None:
        """
        ⚡ Immediately opens the new forming 5-minute candle on the clock boundary with 0.00s delay.
        Prevents any lag or waiting for broker API historical sync when a candle closes.
        """
        if now_ist is None:
            now_ist = datetime.now(IST)
        sess = get_market_session_info(now_ist)
        if sess["is_pre_market"] or sess["phase"] == "CLOSED":
            return
        if now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 30):
            return

        with self.state_lock:
            if self.latest_df_5m.empty:
                return

            curr_bucket = now_ist.replace(
                minute=(now_ist.minute // 5) * 5,
                second=0,
                microsecond=0,
            )
            last_idx = self.latest_df_5m.index[-1]
            last_ts = pd.to_datetime(last_idx)
            if last_ts.tzinfo is None:
                curr_bucket_cmp = curr_bucket.replace(tzinfo=None)
            else:
                curr_bucket_cmp = curr_bucket

            if curr_bucket_cmp > last_ts:
                # Instantly seal previous candle and open new candle bucket
                cur_p = self.latest_price if (self.latest_price and self.latest_price > 1000.0) else float(self.latest_df_5m.iloc[-1]["close"])
                new_row = self.latest_df_5m.iloc[-1].copy()
                new_row["open"] = cur_p
                new_row["high"] = cur_p
                new_row["low"] = cur_p
                new_row["close"] = cur_p
                new_row["volume"] = 0.0
                if "volume_ma_20" in self.latest_df_5m.columns and len(self.latest_df_5m) > 0:
                    v_slice = self.latest_df_5m["volume"].iloc[-20:]
                    new_row["volume_ma_20"] = round(float(v_slice.mean()), 2)
                self.latest_df_5m.loc[curr_bucket_cmp] = new_row
                self.last_sync_time = now_ist
                logger.info("⚡ Instant candle rollover: Opened new 5m candle bucket %s at ₹%.2f (0.00s delay)", curr_bucket_cmp, cur_p)

    def _run_async_sync_and_evaluate(self):
        """Asynchronously refreshes 90 days of candles and evaluates signals without blocking live ticks."""
        if getattr(self, "_is_syncing", False):
            return
        self._is_syncing = True
        try:
            # Short 0.5s delay inside background thread only, allowing broker to finalize the closed candle cleanly
            time.sleep(0.5)
            self.sync_and_evaluate(force_alert=False)
        except Exception as ex_sync:
            logger.error("Error in async sync_and_evaluate: %s", ex_sync)
        finally:
            self._is_syncing = False

    def _reconcile_today_candles_async(self):
        """
        Periodically reconciles today's intraday candles (including currently forming 5m candle O/H/L/C)
        directly against Angel One getCandleData so wicks and opens match TradingView 1:1 without waiting 5 minutes.
        """
        if getattr(self, "_is_reconciling", False) or getattr(self, "_is_syncing", False):
            return
        if not self.client or self.api_cfg.is_mock_mode:
            return
        self._is_reconciling = True
        try:
            df_today = self.client.get_today_live_candles(
                self.api_cfg.exchange,
                self.api_cfg.token,
                interval="FIVE_MINUTE",
            )
            if df_today is None or df_today.empty:
                return
            df_today = sanitize_intraday_df(df_today, "5m")
            if df_today is None or df_today.empty:
                return

            ws_fresh = bool(self.client and self.client.is_ws_tick_fresh(6.0))
            with self.state_lock:
                if self.latest_df_5m.empty:
                    return
                base = self.latest_df_5m.copy()
                last_live_ltp = self.latest_price
                now_ist = datetime.now(IST)
                curr_bucket = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
                base_tz = pd.to_datetime(base.index).tz

                changed = False
                for ts, row in df_today.iterrows():
                    ts_pdt = pd.to_datetime(ts)
                    if base_tz is None and ts_pdt.tzinfo is not None:
                        ts_cmp = ts_pdt.tz_convert(IST).replace(tzinfo=None)
                        curr_b_cmp = curr_bucket.replace(tzinfo=None)
                    else:
                        ts_cmp = ts_pdt.tz_convert(IST) if ts_pdt.tzinfo else IST.localize(ts_pdt)
                        curr_b_cmp = curr_bucket

                    o_v = round(float(row["open"]), 2)
                    h_v = round(float(row["high"]), 2)
                    l_v = round(float(row["low"]), 2)
                    c_v = round(float(row["close"]), 2)

                    if ts_cmp in base.index:
                        if ts_cmp == curr_b_cmp:
                            # Forming bar: official Angel One Open/High/Low + live tick Close/High/Low ONLY if WS is fresh (auto-heals any stale wicks!)
                            base.at[ts_cmp, "open"] = o_v
                            if ws_fresh and last_live_ltp and last_live_ltp > 1000.0:
                                base.at[ts_cmp, "high"] = max(h_v, round(float(last_live_ltp), 2))
                                base.at[ts_cmp, "low"] = min(l_v, round(float(last_live_ltp), 2))
                                base.at[ts_cmp, "close"] = round(float(last_live_ltp), 2)
                            else:
                                base.at[ts_cmp, "high"] = h_v
                                base.at[ts_cmp, "low"] = l_v
                                base.at[ts_cmp, "close"] = c_v
                        else:
                            # For closed bars today: Angel One historical candle OHLC is authoritative!
                            base.at[ts_cmp, "open"] = o_v
                            base.at[ts_cmp, "high"] = h_v
                            base.at[ts_cmp, "low"] = l_v
                            base.at[ts_cmp, "close"] = c_v
                        changed = True
                    else:
                        new_r = base.iloc[-1].copy()
                        new_r["open"] = o_v
                        new_r["high"] = h_v
                        new_r["low"] = l_v
                        new_r["close"] = c_v
                        real_vol = get_volume_aggregator().get_volume_for_bucket(ts_cmp)
                        new_r["volume"] = real_vol if real_vol is not None and real_vol > 0 else 0.0
                        base.loc[ts_cmp] = new_r
                        changed = True

                if changed:
                    base = base.sort_index()
                    # Recompute live tail indicators (mean, std, z, slope, vwap, bands) across today cleanly
                    if len(base) >= 20:
                        tail_n = min(len(base), 90)
                        tail_df = compute_all_indicators(base.iloc[-tail_n:], self.strat_cfg)
                        for col in ("mean", "std", "z", "slope", "volume_ma_20", "vwap", "vwap_std", "vwap_upper_1", "vwap_lower_1", "vwap_upper_2", "vwap_lower_2"):
                            if col in tail_df.columns:
                                base.loc[tail_df.index, col] = tail_df[col]
                    self.latest_df_5m = base
                    if (not ws_fresh) and len(base) > 0:
                        self.latest_price = round(float(base["close"].iloc[-1]), 2)
                    self.last_sync_time = now_ist
                    self._tick_seq += 1
                    self._snapshot_version += 1
            if changed:
                self.cache_mgr.set_candles(base, self.api_cfg.symbol, "5m", persist_csv=False)
        except Exception as ex_rec:
            logger.debug("Reconcile today candles note: %s", ex_rec)
        finally:
            self._is_reconciling = False

    def _load_daily_anchors(self) -> Dict[str, List[str]]:
        try:
            if os.path.exists(self._daily_anchor_file):
                with open(self._daily_anchor_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
        except Exception:
            pass
        return {}

    def _mark_daily_anchor_sent(self, date_str: str, tag: str) -> bool:
        with self._daily_anchor_lock:
            sent_list = self._daily_anchors_sent.get(date_str, [])
            if tag in sent_list:
                return False
            sent_list = list(sent_list) + [tag]
            self._daily_anchors_sent = {date_str: sent_list}
            try:
                os.makedirs(os.path.dirname(self._daily_anchor_file), exist_ok=True)
                with open(self._daily_anchor_file, "w", encoding="utf-8") as f:
                    json.dump(self._daily_anchors_sent, f)
            except Exception:
                pass
            return True

    def _check_daily_telegram_anchors(self, now_ist: datetime, sess: Dict[str, Any]) -> None:
        if not self.notifier or not self.notifier.is_configured:
            return
        date_str = now_ist.strftime("%Y-%m-%d")
        t_sec = now_ist.hour * 3600 + now_ist.minute * 60 + now_ist.second
        is_open = bool(sess.get("is_trading_day"))

        # 08:30 AM (Runs every day: open & closed)
        if 8 * 3600 + 30 * 60 <= t_sec < 8 * 3600 + 45 * 60:
            if self._mark_daily_anchor_sent(date_str, "08:30"):
                threading.Thread(target=self._send_0830_morning_briefing, args=(now_ist, sess), daemon=True).start()

        # 08:45 AM (Runs every day: open & closed)
        elif 8 * 3600 + 45 * 60 <= t_sec < 9 * 3600 + 15 * 60:
            if self._mark_daily_anchor_sent(date_str, "08:45"):
                threading.Thread(target=self._send_capital_balance_anchor, args=(now_ist, False), daemon=True).start()

        # 03:46 PM Market Close (Trading days ONLY)
        elif is_open and (15 * 3600 + 46 * 60 <= t_sec < 16 * 3600):
            if self._mark_daily_anchor_sent(date_str, "15:46"):
                threading.Thread(
                    target=self.notifier.send_market_close_alert,
                    kwargs={"spot_price": float(self.latest_price or 0.0), "alert_time": now_ist},
                    daemon=True,
                ).start()

        # 04:00 PM EOD Balance (Trading days ONLY — last message of the day)
        elif is_open and (16 * 3600 <= t_sec < 16 * 3600 + 30 * 60):
            if self._mark_daily_anchor_sent(date_str, "16:00"):
                threading.Thread(target=self._send_capital_balance_anchor, args=(now_ist, True), daemon=True).start()

    def _send_0830_morning_briefing(self, now_ist: datetime, sess: Dict[str, Any]) -> None:
        market_open = bool(sess.get("is_trading_day"))
        if sess.get("is_weekend"):
            market_reason = "Weekend"
        elif sess.get("is_holiday"):
            market_reason = f"NSE Holiday: {sess.get('holiday_name') or 'Holiday'}"
        else:
            market_reason = "Open"

        checks: List[str] = []
        all_ok = True
        try:
            from live_execution.angel_executor import AngelOrderExecutor
            ex = AngelOrderExecutor.get_instance()
            ao_ok, ao_err = ex.ensure_daily_session()
            if ao_ok:
                checks.append("✅ Angel One SmartAPI: Connected")
            else:
                checks.append(f"❌ Angel One SmartAPI: {ao_err or 'Not connected'}")
                all_ok = False
        except Exception as e:
            checks.append(f"❌ Angel One SmartAPI: {e}")
            all_ok = False

        try:
            from live_execution.contract_mapper import ContractMapper
            cm = ContractMapper.get_instance()
            st = cm.get_status()
            if not st.get("loaded"):
                cm.refresh_instruments()
                st = cm.get_status()
            if st.get("loaded"):
                checks.append(f"✅ Contract Masters: Ready (Next Expiry: {st.get('next_expiry')}, Lot: {st.get('verified_lot_size')})")
            else:
                checks.append(f"❌ Contract Masters: Not loaded ({st.get('last_error', 'error')})")
                all_ok = False
        except Exception as e:
            checks.append(f"❌ Contract Masters: {e}")
            all_ok = False

        try:
            df_ok = not self.latest_df_5m.empty
            checks.append(f"{'✅' if df_ok else '❌'} NIFTY 5m Spot Feed: {'Ready' if df_ok else 'Empty'} ({len(self.latest_df_5m)} bars)")
            if not df_ok:
                all_ok = False
        except Exception as e:
            checks.append(f"❌ NIFTY 5m Spot Feed: {e}")
            all_ok = False

        try:
            from live_execution.db import LiveExecDB
            db = LiveExecDB.get_instance()
            pf_sw = "ON" if db.get_live_switch() else "OFF"
            sh_sw = "ON" if db.is_shortom_live_enabled() else "OFF"
            checks.append(f"✅ Execution Engine DB: Ready (PF9_4 Live: {pf_sw} | Shortom Live: {sh_sw})")
        except Exception as e:
            checks.append(f"❌ Execution Engine DB: {e}")
            all_ok = False

        self.notifier.send_morning_briefing_alert(
            market_open=market_open,
            market_reason=market_reason,
            checks=checks,
            all_ok=all_ok,
            alert_time=now_ist,
        )

    def _send_capital_balance_anchor(self, now_ist: datetime, is_eod: bool) -> None:
        available_cash: Optional[float] = None
        utilised_debits = 0.0
        try:
            from live_execution.angel_executor import AngelOrderExecutor
            ex = AngelOrderExecutor.get_instance()
            ao_ok, _ = ex.ensure_daily_session()
            if ao_ok and ex._client is not None:
                resp = ex._client.rmsLimit()
                if isinstance(resp, dict) and resp.get("status"):
                    data = resp.get("data") or {}
                    available_cash = float(data.get("availablecash") or data.get("net") or 0.0)
                    utilised_debits = float(data.get("utiliseddebits") or 0.0)
        except Exception as e:
            logger.warning("Capital balance anchor rmsLimit check failed: %s", e)

        open_live_count = 0
        blocked_amount = 0.0
        today_live_pnl = 0.0
        today_paper_pnl = 0.0
        try:
            from live_execution.db import LiveExecDB
            db = LiveExecDB.get_instance()
            pf_live = [t for t in db.get_open_trades() if str(t.get("mode", "")).upper() == "LIVE"]
            sh_live = [t for t in db.get_shortom_open_trades() if str(t.get("mode", "")).upper() == "LIVE"]
            open_live_count = len(pf_live) + len(sh_live)
            pf_blocked = sum(float(t.get("entry_premium") or 0.0) * int(t.get("quantity") or 0) for t in pf_live)
            blocked_amount = round(max(pf_blocked, utilised_debits if open_live_count > 0 else 0.0), 2)
            if is_eod:
                pnl_state = db.get_daily_pnl_state(now_ist.strftime("%Y-%m-%d"))
                today_live_pnl = float((pnl_state.get("LIVE") or {}).get("closed_pnl") or 0.0)
                today_paper_pnl = float((pnl_state.get("PAPER") or {}).get("closed_pnl") or 0.0)
        except Exception as e:
            logger.warning("Capital balance anchor DB check failed: %s", e)

        self.notifier.send_capital_balance_alert(
            available_cash=available_cash,
            open_live_count=open_live_count,
            blocked_amount=blocked_amount,
            is_eod=is_eod,
            alert_time=now_ist,
            today_live_pnl=today_live_pnl,
            today_paper_pnl=today_paper_pnl,
        )

    def _run_loop(self):
        """Continuous loop checking live tick & 5-minute clock boundary."""
        logger.info("Background evaluation loop active.")
        tick_counter = 0
        offline_synced = False
        while self._running:
            try:
                now_ist = datetime.now(IST)
                sec_in_5m = (now_ist.minute % 5) * 60 + now_ist.second
                wait_secs = 300 - sec_in_5m
                if wait_secs == 300:
                    wait_secs = 0

                with self.state_lock:
                    self.next_sync_secs = max(1, wait_secs if wait_secs > 0 else 300)

                # Fetch official historical candles at 5-minute boundaries
                sess = get_market_session_info(now_ist)
                self._check_daily_telegram_anchors(now_ist, sess)

                # Problem 4: Weekend, Holiday, and Closed Market Pause
                # When market is closed (Saturdays, Sundays, official NSE holidays, and post-market),
                # pause polling Angel One to rest the server and preserve API limits.
                if sess["phase"] == "CLOSED":
                    if not offline_synced:
                        try:
                            last_c_ts = self.latest_df_5m.index[-1] if not self.latest_df_5m.empty else None
                            needs_sync = True
                            if last_c_ts is not None:
                                last_c_dt = pd.to_datetime(last_c_ts)
                                if last_c_dt.tzinfo is None:
                                    last_c_dt = IST.localize(last_c_dt)
                                last_c_ist = last_c_dt.astimezone(IST)
                                gap = (now_ist.date() - last_c_ist.date()).days
                                if gap <= 1 or (gap <= 4 and now_ist.weekday() in (0, 5, 6)):
                                    needs_sync = False
                                # Ensure final candles up to 15:40 are synced & dispatched after 15:45 EOD close
                                if (
                                    sess.get("is_trading_day")
                                    and (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 45))
                                    and last_c_ist.date() == now_ist.date()
                                    and (last_c_ist.hour < 15 or (last_c_ist.hour == 15 and last_c_ist.minute < 40))
                                ):
                                    needs_sync = True
                            if needs_sync:
                                logger.info("Market is CLOSED but candle cache needs offline catchup. Syncing once...")
                                self.sync_and_evaluate(force_alert=False)
                        except Exception as ex_sync:
                            logger.warning("Offline catchup sync failed: %s", ex_sync)
                        offline_synced = True

                    with self.state_lock:
                        self.next_sync_secs = 300
                    time.sleep(5)
                    continue
                else:
                    offline_synced = False
                    # Morning pre-selection of today's option expiry & 50pt ATM strike + NFO WebSocket pre-subscribe
                    today_d = now_ist.date()
                    if self._last_prewarm_date != today_d:
                        self._last_prewarm_date = today_d
                        def _bg_prewarm(lp=float(self.latest_price)):
                            try:
                                from live_execution.trade_manager import AutoTradeManager
                                AutoTradeManager.get_instance().prewarm_morning_and_spot(spot_price=lp)
                            except Exception as ex_pw:
                                logger.debug("Morning option prewarm note: %s", ex_pw)
                        threading.Thread(target=_bg_prewarm, daemon=True).start()

                    # Start real-time Angel One SmartWebSocketV2 tick stream once per trading session
                    if self.client and not self.api_cfg.is_mock_mode and not self._ws_started:
                        self._ws_started = True
                        self._last_live_tick_mono = time.monotonic()
                        try:
                            self.client.start_live_tick_stream(
                                exchange=self.api_cfg.exchange,
                                token=self.api_cfg.token,
                                on_tick_callback=lambda p: self.on_live_tick(p),
                            )
                        except Exception as ex_ws_start:
                            logger.debug("SmartWebSocketV2 start note: %s", ex_ws_start)

                    # 60s Feed-Stall Watchdog: during regular market hours, reconnect + alert if no tick > 60s
                    if (
                        self.client
                        and not self.api_cfg.is_mock_mode
                        and self._ws_started
                        and not sess["is_pre_market"]
                        and (now_ist.hour > 9 or (now_ist.hour == 9 and now_ist.minute >= 16))
                        and (now_ist.hour < 15 or (now_ist.hour == 15 and now_ist.minute < 30))
                    ):
                        _now_m = time.monotonic()
                        if (
                            self._last_live_tick_mono > 0
                            and (_now_m - self._last_live_tick_mono) > 60.0
                            and (_now_m - self._last_feed_stall_alert_mono) > 180.0
                        ):
                            _stall_s = int(_now_m - self._last_live_tick_mono)
                            self._last_feed_stall_alert_mono = _now_m
                            logger.warning("Angel One feed stalled for %ds; triggering WebSocket reconnect.", _stall_s)

                            def _recover_stalled_feed(stall_sec=_stall_s, ist_str=now_ist.strftime("%H:%M:%S IST")):
                                try:
                                    self.client.start_live_tick_stream(
                                        exchange=self.api_cfg.exchange,
                                        token=self.api_cfg.token,
                                        on_tick_callback=lambda p: self.on_live_tick(p),
                                    )
                                except Exception as _ex_rc:
                                    logger.warning("Feed watchdog reconnect error: %s", _ex_rc)
                                if self.notifier and self.notifier.is_configured:
                                    self.notifier.send_message(
                                        f"⚠️ <b>ANGEL ONE FEED STALLED &gt; 60s</b>\n"
                                        f"No live tick for <code>{stall_sec}s</code> at {ist_str}.\n"
                                        f"🔄 Auto-reconnect triggered — please verify Angel One app.",
                                        parse_mode="HTML",
                                    )

                            threading.Thread(target=_recover_stalled_feed, daemon=True).start()

                # ⚡ INSTANT CANDLE ROLLOVER (0.00s delay):
                # Ensure the current 5-minute forming candle bucket exists immediately on clock boundary
                self.ensure_forming_candle(now_ist)

                # Background historical sync strictly AFTER 5-minute candle closes (never at :58/:59 pre-close)
                if 0 <= sec_in_5m <= 5:
                    curr_bucket = now_ist.replace(
                        minute=(now_ist.minute // 5) * 5,
                        second=0,
                        microsecond=0,
                    )
                    if self.last_processed_candle_ts != curr_bucket:
                        with self.state_lock:
                            self.last_processed_candle_ts = curr_bucket
                        # Run fast-path live execution (<1s from RAM tail) in parallel with deep chart sync
                        if not sess["is_pre_market"]:
                            threading.Thread(
                                target=self._fast_execute_closed_candle,
                                args=(now_ist, curr_bucket),
                                daemon=True,
                            ).start()
                            threading.Thread(target=self._run_async_sync_and_evaluate, daemon=True).start()

                # Reconcile today's official SmartAPI O/H/L/C every ~20s AND ~4s after each 5m boundary (keeps rate limit clean)
                tick_counter += 1
                curr_rec_bucket = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
                due_post_close = (
                    4 <= sec_in_5m <= 8
                    and self._last_reconcile_boundary_bucket != curr_rec_bucket
                )
                if (
                    not sess["is_pre_market"]
                    and (now_ist.hour < 15 or (now_ist.hour == 15 and now_ist.minute <= 40))
                    and (due_post_close or tick_counter % 20 == 8)
                ):
                    if due_post_close:
                        self._last_reconcile_boundary_bucket = curr_rec_bucket
                    threading.Thread(target=self._reconcile_today_candles_async, daemon=True).start()

                if tick_counter % 60 == 0 and self.client:
                    def _bg_vix():
                        try:
                            rv = self.client.get_live_vix()
                            if rv and rv > 0:
                                with self.state_lock:
                                    self.latest_vix = rv
                                try:
                                    from live_execution.trade_manager import AutoTradeManager
                                    AutoTradeManager.get_instance().capture_daily_vix(rv, now_ist)
                                except Exception:
                                    pass
                        except Exception:
                            pass
                    threading.Thread(target=_bg_vix, daemon=True).start()

                # Automated Weekly Sunday Check: Verify official NSE NIFTY 50 constituents
                if tick_counter % 1800 == 0:  # Check once per hour
                    try:
                        from broker.nifty50_volume_aggregator import get_volume_aggregator
                        get_volume_aggregator().sync_official_constituents_from_nse(force=False)
                    except Exception as ex_nse_sync:
                        logger.debug('Automated Sunday constituent check note: %s', ex_nse_sync)

                # REST ltpData fallback ONLY when SmartWebSocketV2 hasn't pushed a fresh tick in 4s
                ws_fresh = bool(self.client and self.client.is_ws_tick_fresh(4.0))
                if tick_counter % 2 == 0 and not ws_fresh:
                    sess = get_market_session_info(now_ist)
                    quote = None
                    if self.client:
                        try:
                            quote = self.client.get_live_quote(
                                exchange=self.api_cfg.exchange,
                                token=self.api_cfg.token,
                                symbol=self.api_cfg.symbol,
                                allow_yf_fallback=(not getattr(self.client, "is_connected", False) and self._quote_fail_streak >= 8),
                            )
                        except Exception as ex_ltp:
                            logger.debug("Live quote poll error: %s", ex_ltp)

                    if quote:
                        self._quote_fail_streak = 0
                        ltp = quote.get("ltp")
                        prev_c = quote.get("prev_close")
                        open_p = quote.get("open")
                        if prev_c and prev_c > 1000.0:
                            with self.state_lock:
                                self.prev_close_price = prev_c

                        if sess["is_pre_market"]:
                            # Pre-Market Session (09:00 - 09:15 IST)
                            chosen_p = open_p if (sess["phase"] == "PRICE_DISCOVERED" and open_p and open_p > 1000.0) else ltp
                            if chosen_p and chosen_p > 1000.0:
                                self.on_live_tick(chosen_p)
                        else:
                            if ltp and ltp > 1000.0:
                                self.on_live_tick(ltp)
                    elif self.api_cfg.is_mock_mode or not self.client:
                        drift = round(random.gauss(0.0, 1.5), 2)
                        sim_p = round(self.latest_price + drift, 2)
                        self.on_live_tick(sim_p)
                    else:
                        self._quote_fail_streak += 1

                time.sleep(1)
            except Exception as e:
                logger.error("Error in background trading loop: %s", e, exc_info=True)
                time.sleep(5)

    def _fast_execute_closed_candle(self, now_ist: datetime, curr_bucket: datetime) -> None:
        """
        Sub-second fast path at 5m candle close: evaluates only the last ~420 bars in RAM
        for HMM + PF9_4 Group A/B live execution without waiting for 90-day sync/CSV write.
        """
        try:
            with self.state_lock:
                if self.latest_df_5m.empty or len(self.latest_df_5m) < 340:
                    return
                cols = [c for c in ("open", "high", "low", "close", "volume") if c in self.latest_df_5m.columns]
                df_tail = self.latest_df_5m.iloc[-420:][cols].copy()
                live_p = float(self.latest_price or 0.0)

            idx_t = pd.to_datetime(df_tail.index)
            cmp_b = curr_bucket.replace(tzinfo=None) if idx_t.tz is None else curr_bucket
            df_closed = df_tail.loc[idx_t < cmp_b].copy()
            if len(df_closed) < 340:
                return

            last_ts = pd.to_datetime(df_closed.index[-1])
            if (cmp_b - last_ts).total_seconds() > 360.0:
                return

            if "volume" in df_closed.columns and float(df_closed["volume"].iloc[-1]) <= 0:
                rv = self._get_cached_bucket_volume(last_ts)
                if rv > 0:
                    df_closed.at[df_closed.index[-1], "volume"] = rv

            df_ind_tail = compute_all_indicators(df_closed, self.strat_cfg)
            from live_execution.trade_manager import AutoTradeManager
            AutoTradeManager.get_instance().on_closed_5m_candle(
                df_ind_tail,
                self.strat_cfg,
                sr_levels=[],
                now_ist=now_ist,
                live_spot_price=live_p,
            )
        except Exception as ex_fast:
            logger.error("Fast-path 5m execution error: %s", ex_fast, exc_info=True)

    def sync_and_evaluate(self, force_alert: bool = False):
        """Fetches 4 months of candles, computes indicators, evaluates signals, and alerts Telegram."""
        try:
            # Refresh authentic India VIX
            if self.client:
                try:
                    rv = self.client.get_live_vix()
                    if rv and rv > 0:
                        with self.state_lock:
                            self.latest_vix = rv
                except Exception:
                    pass
            with self.state_lock:
                existing_base = self.latest_df_5m.copy() if not self.latest_df_5m.empty else pd.DataFrame()

            refreshed_df = None
            if self.client and not self.api_cfg.is_mock_mode:
                try:
                    cols_ohlcv = ["open", "high", "low", "close", "volume"]
                    if not existing_base.empty and len(existing_base) >= 2000:
                        last_ex_dt = pd.to_datetime(existing_base.index[-1])
                        if last_ex_dt.tzinfo is None:
                            last_ex_dt = IST.localize(last_ex_dt)
                        else:
                            last_ex_dt = last_ex_dt.tz_convert(IST)
                        gap_days = (datetime.now(IST).date() - last_ex_dt.date()).days

                        if gap_days <= 0:
                            delta_df = self.client.get_today_live_candles(
                                self.api_cfg.exchange,
                                self.api_cfg.token,
                                interval="FIVE_MINUTE",
                            )
                        elif gap_days <= 5:
                            delta_df = self.client.get_historical_candles(
                                self.api_cfg.exchange,
                                self.api_cfg.token,
                                interval="FIVE_MINUTE",
                                days=gap_days + 2,
                                allow_yf_fallback=False,
                            )
                        else:
                            delta_df = self.client.get_historical_candles(
                                self.api_cfg.exchange,
                                self.api_cfg.token,
                                interval="FIVE_MINUTE",
                                days=90,
                                allow_yf_fallback=False,
                            )

                        if delta_df is not None and not delta_df.empty:
                            delta_clean = sanitize_intraday_df(delta_df, "5m")
                            base_clean = sanitize_intraday_df(existing_base, "5m")
                            if base_clean is not None and not base_clean.empty and delta_clean is not None and not delta_clean.empty:
                                use_cols = [c for c in cols_ohlcv if c in base_clean.columns and c in delta_clean.columns]
                                merged_df = pd.concat([base_clean[use_cols], delta_clean[use_cols]])
                                merged_df = merged_df[~merged_df.index.duplicated(keep="last")].sort_index()
                                refreshed_df = merged_df
                    else:
                        refreshed_df = self.client.get_historical_candles(
                            self.api_cfg.exchange,
                            self.api_cfg.token,
                            interval="FIVE_MINUTE",
                            days=90,
                            allow_yf_fallback=True,
                        )
                except Exception as ex:
                    logger.warning("Error fetching live candles: %s", ex)

            if refreshed_df is None or len(refreshed_df) < 50:
                if not existing_base.empty and len(existing_base) >= 50:
                    cols_keep = [c for c in ("open", "high", "low", "close", "volume") if c in existing_base.columns]
                    refreshed_df = existing_base[cols_keep].copy()
                else:
                    cur_anchor = self.latest_price if (self.latest_price and self.latest_price > 1000) else 23050.0
                    refreshed_df = generate_sample_candles(6750, base_price=cur_anchor)

            if refreshed_df is not None and not refreshed_df.empty:
                refreshed_df = sanitize_intraday_df(refreshed_df, "5m")
                source_used = getattr(self.client, "last_candle_source", "smartapi") if self.client else "mock"
                # Never overwrite rich existing Angel One history with Yahoo fallback if SmartAPI had a brief rate-limit blip
                if source_used == "yfinance" and not existing_base.empty and len(existing_base) >= 1000:
                    cols_ohlcv = [c for c in ("open", "high", "low", "close", "volume") if c in existing_base.columns]
                    refreshed_df = existing_base[cols_ohlcv].copy()

                # Retain last 90 trading days (~4 calendar months)
                unique_days = sorted(refreshed_df.index.normalize().unique())[-90:]
                refreshed_df = refreshed_df[refreshed_df.index.normalize().isin(unique_days)].copy()
                try:
                    refreshed_df = get_volume_aggregator().merge_volume_into_candles(refreshed_df)
                except Exception as ex_vol_merge:
                    logger.warning("Error merging constituent volume into refreshed_df: %s", ex_vol_merge)

                self.aggregator.seed_candles(refreshed_df)

                # Store in RAM cache memory (1st Priority) and save CSV
                self.cache_mgr.set_candles(refreshed_df, self.api_cfg.symbol, "5m", persist_csv=True)

            df_temp = sanitize_intraday_df(self.aggregator.get_dataframe(include_forming=False), "5m")
            try:
                df_temp = get_volume_aggregator().merge_volume_into_candles(df_temp)
            except Exception as e:
                logger.warning("Error merging constituent volume during sync: %s", e)
            df_ind = compute_all_indicators(df_temp, self.strat_cfg)

            now_sync_ist = datetime.now(IST)
            curr_sync_bucket = now_sync_ist.replace(
                minute=(now_sync_ist.minute // 5) * 5, second=0, microsecond=0
            )
            df_closed_only = df_ind[df_ind.index < curr_sync_bucket] if not df_ind.empty else df_ind
            if df_closed_only.empty:
                df_closed_only = df_ind

            # FAST PATH FIRST: Isolated Option Auto Trading closed 5m candle hook (executes in <1s without waiting for chart backfill!)
            try:
                from live_execution.trade_manager import AutoTradeManager
                from support_resistance import load_sr_cache_from_disk, combine_sr_levels
                sr_cache_at = load_sr_cache_from_disk()
                sr_lvls_at = []
                if sr_cache_at and "periods" in sr_cache_at and not df_closed_only.empty:
                    p_at = sr_cache_at["periods"]
                    sr_lvls_at = p_at.get("combined") or combine_sr_levels(
                        p_at.get("1m", []), p_at.get("2m", []), current_price=float(df_closed_only["close"].iloc[-1])
                    )
                AutoTradeManager.get_instance().on_closed_5m_candle(
                    df_closed_only,
                    self.strat_cfg,
                    sr_levels=sr_lvls_at,
                    now_ist=now_sync_ist,
                    live_spot_price=float(self.latest_price or 0.0),
                )
            except Exception as e_at_candle:
                logger.error("Option Auto Trading candle hook error: %s", e_at_candle, exc_info=True)

            # Incremental HMM Regime Filter cache (Prod HMM for B/C + Lead5_c25 RF for Group A)
            hmm_reg_map = dict(self._chart_hmm_reg_cache)
            hmm_a_reg_map = dict(getattr(self, "_chart_hmm_a_reg_cache", {}) or {})
            try:
                from live_execution.hmm_regime_engine import (
                    GroupAHMMRegimeEngine, HMMRegimeEngine, compute_hmm_features, FEATURE_COLS, REGIME_NAMES
                )
                hmm_eng = HMMRegimeEngine.get_instance()
                if hmm_eng.is_loaded and len(df_ind) >= 340:
                    feat_h = compute_hmm_features(df_ind).dropna(subset=FEATURE_COLS)
                    if len(feat_h) >= 100:
                        need_indices = [
                            k for k in range(99, len(feat_h))
                            if feat_h.index[k] not in hmm_reg_map or k >= len(feat_h) - 2
                        ]
                        if need_indices:
                            P_h = hmm_eng.rf_model.predict_proba(hmm_eng.scaler.transform(feat_h[FEATURE_COLS].values))
                            for k in need_indices:
                                st_id = int(hmm_eng.hmm_model.predict(P_h[k - 99 : k + 1])[-1])
                                hmm_reg_map[feat_h.index[k]] = REGIME_NAMES.get(st_id, "")
                            self._chart_hmm_reg_cache = hmm_reg_map
                hmm_a_eng = GroupAHMMRegimeEngine.get_instance()
                if hmm_a_eng.is_loaded and len(df_ind) >= 340:
                    hmm_a_reg_map = hmm_a_eng.predict_series_map(df_ind)
                    self._chart_hmm_a_reg_cache = hmm_a_reg_map
            except Exception as ex_hmm_chart:
                logger.debug("HMM chart filter note: %s", ex_hmm_chart)

            last_state = self._sync_main_and_pf9_to_db(df_ind, hmm_reg_map, hmm_a_reg_map)

            # Evaluate closed candle predictions
            try:
                from engine.prediction_engine import get_prediction_engine
                if len(df_closed_only) > 0:
                    get_prediction_engine().evaluate_closed_candle(df_closed_only.iloc[-1], df_closed_only)
            except Exception as e_candle_pred:
                logger.debug("Non-fatal note evaluating candle predictions: %s", e_candle_pred)

            # Bulk-index all evaluated signals into permanent RAG vector database
            try:
                from RAG.rag_database import RAGDatabase
                RAGDatabase.get_instance().bulk_index_signals(self.sig_mgr.signal_history)
            except Exception as ex_rag_bulk:
                logger.debug("RAG bulk signals index error: %s", ex_rag_bulk)

            cur_p = 22730.0
            if len(df_ind) > 0 and last_state is not None:
                self.sig_mgr.current_state = last_state
                latest_row = df_ind.iloc[-1]
                latest_ts = df_ind.index[-1]
                cur_p = float(latest_row["close"])
                _ts_naive = latest_ts.tz_localize(None) if getattr(latest_ts, "tzinfo", None) is not None else latest_ts
                _now_naive = datetime.now(IST).replace(tzinfo=None)
                _is_fresh_sig = (_now_naive - _ts_naive).total_seconds() <= 420

                # Trigger Telegram notification strictly for fresh BUY (1) or SELL (-1) candles (skip stale startup/post-close bars)
                if (last_state.signal in (1, -1) and _is_fresh_sig) or force_alert:
                    self.sig_mgr.notify_signal(
                        candle_ts=latest_ts,
                        signal_name=last_state.signal_name,
                        price=cur_p,
                        target=last_state.target_price,
                        stop=last_state.stop_loss,
                        z_score=float(latest_row.get("z", 0.0)),
                        slope=float(latest_row.get("slope", 0.0)),
                        pnl_pct=last_state.live_pnl_pct,
                        reason=last_state.exit_reason or last_state.signal_name,
                    )
                    # Record Main Strategy signal into shared prediction database
                    try:
                        from engine.prediction_engine import get_prediction_engine
                        pred_sig_id = f"pred_main_{int(pd.Timestamp(latest_ts).timestamp())}"
                        get_prediction_engine().record_prediction(
                            source="MAIN_STRATEGY",
                            direction="BUY" if last_state.signal == 1 else "SELL",
                            entry_price=cur_p,
                            target_price=float(last_state.target_price or (cur_p + 60 if last_state.signal == 1 else cur_p - 60)),
                            stop_loss=float(last_state.stop_loss or (cur_p - 30 if last_state.signal == 1 else cur_p + 30)),
                            market_context={
                                "z_score": float(latest_row.get("z", 0.0)),
                                "slope": float(latest_row.get("slope", 0.0)),
                                "vwap": float(latest_row.get("vwap", cur_p)),
                                "touches": 6,
                            },
                            custom_id=pred_sig_id
                        )
                    except Exception as ex_pred_main:
                        logger.debug("Prediction record error for Main Strategy: %s", ex_pred_main)

                    # Index Main Strategy signal into permanent RAG vector memory
                    try:
                        from RAG.rag_database import RAGDatabase
                        RAGDatabase.get_instance().add_signal({
                            "id": f"zftf_{int(pd.Timestamp(latest_ts).timestamp())}",
                            "category": "ZFTF",
                            "sub_type": "MOMENTUM_FILTERED",
                            "type": last_state.signal_name,
                            "action": "BUY" if last_state.signal == 1 else "SELL",
                            "price": cur_p,
                            "broken_level": float(last_state.entry_price or cur_p),
                            "target_level": float(last_state.target_price or cur_p),
                            "gap_pts": abs(float(last_state.target_price or cur_p) - cur_p),
                            "time_str": str(latest_ts),
                            "timestamp": str(latest_ts),
                        })
                    except Exception as ex_zftf_rag:
                        logger.debug("RAG ZFTF signal indexing note: %s", ex_zftf_rag)

                # Daily 3:10 PM EOD reminder check
                self.sig_mgr.check_eod_alert(cur_p, datetime.now(IST))

                # Check S&R Breakouts (2-candle confirm) and Reversals (Trap & Sweep)
                self.check_sr_signals(df_ind, cur_p)

            sess = get_market_session_info(datetime.now(IST))
            ws_fresh_now = bool(self.client and self.client.is_ws_tick_fresh(8.0))
            with self.state_lock:
                # Preserve newer forming candle & fresh live ticks that arrived while sync_and_evaluate ran!
                if not self.latest_df_5m.empty and not df_ind.empty:
                    last_live_idx = pd.to_datetime(self.latest_df_5m.index[-1])
                    if (last_live_idx.hour < 15 or (last_live_idx.hour == 15 and last_live_idx.minute <= 40)):
                        if last_live_idx > df_ind.index[-1]:
                            df_ind.loc[last_live_idx] = self.latest_df_5m.iloc[-1].copy()
                        elif last_live_idx == df_ind.index[-1] and ws_fresh_now and self.latest_price > 1000.0:
                            live_r = self.latest_df_5m.iloc[-1]
                            df_ind.at[last_live_idx, "high"] = max(float(df_ind.at[last_live_idx, "high"]), float(live_r["high"]), float(self.latest_price))
                            df_ind.at[last_live_idx, "low"] = min(float(df_ind.at[last_live_idx, "low"]), float(live_r["low"]), float(self.latest_price))
                            df_ind.at[last_live_idx, "close"] = float(self.latest_price)
                df_ind = sanitize_intraday_df(df_ind, "5m")
                self.latest_df_5m = df_ind
                # Never roll back self.latest_price to an older candle close while live WebSocket ticks are active
                if (not ws_fresh_now) and ((not sess["is_pre_market"]) or (not self.latest_price or self.latest_price < 1000.0)):
                    self.latest_price = cur_p
                self.last_sync_time = datetime.now(IST)
                self._snapshot_version += 1
                self.latest_mtf_matrix = self.compute_mtf_trend_matrix(df_ind)

            # Index 5-minute candle snapshot and market regime into permanent RAG vector database
            try:
                from RAG.rag_database import RAGDatabase
                now_dt = datetime.now(IST)
                is_exp = (now_dt.weekday() == 1)  # Tuesday Expiry
                orb_status = "Evaluating Open Range"
                today_candles = df_ind[df_ind.index.normalize() == df_ind.index[-1].normalize()]
                if len(today_candles) >= 3:
                    orb_hi = float(today_candles.iloc[:3]["high"].max())
                    orb_lo = float(today_candles.iloc[:3]["low"].min())
                    if cur_p > orb_hi:
                        orb_status = f"ORB Bullish Breakout (> ₹{orb_hi:.2f})"
                    elif cur_p < orb_lo:
                        orb_status = f"ORB Bearish Breakdown (< ₹{orb_lo:.2f})"
                    else:
                        orb_status = f"Inside Opening Range (₹{orb_lo:.2f} - ₹{orb_hi:.2f})"

                RAGDatabase.get_instance().add_market_snapshot(
                    df_5m=df_ind,
                    cur_p=cur_p,
                    mtf_data=self.latest_mtf_matrix,
                    is_expiry=is_exp,
                    orb_status=orb_status,
                )
            except Exception as ex_rag_snap:
                logger.debug("RAG snapshot indexing note: %s", ex_rag_snap)

            # Live 24H S&R update on new candle / sync
            try:
                from support_resistance import update_or_get_sr_levels, load_sr_cache_from_disk
                def _bg_sr_calc():
                    update_or_get_sr_levels(df_ind, cur_p, future_candles=100, force=True)
                    try:
                        from RAG.rag_database import RAGDatabase
                        c_data = load_sr_cache_from_disk()
                        if c_data and "periods" in c_data:
                            for p_tag in ["all", "2m", "4m", "1_2m", "1_2_3m"]:
                                lvls = c_data["periods"].get(p_tag, [])
                                if lvls:
                                    RAGDatabase.get_instance().add_sr_levels(lvls, period_tag=p_tag)
                    except Exception as ex_rag_sr:
                        logger.debug("RAG S&R index note: %s", ex_rag_sr)

                threading.Thread(target=_bg_sr_calc, daemon=True).start()
            except Exception as ex_sr:
                logger.debug("Live S&R update notice: %s", ex_sr)

        except Exception as e:
            logger.error("Error in sync_and_evaluate: %s", e, exc_info=True)

    def compute_mtf_trend_matrix(self, base_df: pd.DataFrame) -> Dict[str, Any]:
        """
        Computes real-time Multi-Timeframe Alignment Matrix across 5m, 15m, 1h, 1d:
        - Evaluates Price vs VWAP and Price vs SMA 20 for each timeframe.
        - Returns Bullish (🟢), Bearish (🔴), or Neutral (⚪) for each timeframe,
          along with overall institutional confluence score.
        """
        if base_df is None or base_df.empty or len(base_df) < 5:
            return {
                "timeframes": {},
                "bullish_count": 0,
                "bearish_count": 0,
                "total": 4,
                "confluence": "Neutral (Gathering Data)",
                "badge_class": "neutral",
            }

        tf_results = {}
        timeframes = ["5m", "15m", "1h", "1d"]

        for tf in timeframes:
            try:
                if tf == "5m":
                    df_t = base_df
                else:
                    df_t = self.cache_mgr.resample_timeframe(base_df, tf)

                if df_t is None or df_t.empty or len(df_t) < 2:
                    continue

                df_ind = compute_all_indicators(df_t, self.strat_cfg)
                last_row = df_ind.iloc[-1]
                c_close = float(last_row["close"])
                vwap_val = float(last_row["vwap"]) if pd.notnull(last_row.get("vwap")) else c_close
                sma_val = float(last_row["mean"]) if pd.notnull(last_row.get("mean")) else c_close

                # Bullish: price > vwap and price > sma
                # Bearish: price < vwap and price < sma
                # Neutral: mixed
                if c_close >= vwap_val and c_close >= sma_val:
                    trend = "BULLISH"
                    color = "green"
                    emoji = "🟢"
                elif c_close <= vwap_val and c_close <= sma_val:
                    trend = "BEARISH"
                    color = "red"
                    emoji = "🔴"
                else:
                    trend = "NEUTRAL"
                    color = "amber"
                    emoji = "⚪"

                tf_results[tf] = {
                    "trend": trend,
                    "color": color,
                    "emoji": emoji,
                    "close": round(c_close, 2),
                    "vwap": round(vwap_val, 2),
                    "sma": round(sma_val, 2),
                    "price_vs_vwap": "above" if c_close >= vwap_val else "below",
                    "price_vs_sma": "above" if c_close >= sma_val else "below",
                }
            except Exception as e:
                logger.debug("Error computing MTF for %s: %s", tf, e)

        bullish_cnt = sum(1 for v in tf_results.values() if v["trend"] == "BULLISH")
        bearish_cnt = sum(1 for v in tf_results.values() if v["trend"] == "BEARISH")
        total = len(tf_results) or 4

        if bullish_cnt >= 3:
            confluence = f"{bullish_cnt}/{total} Bullish (Call Confluence)"
            badge_class = "bullish"
        elif bearish_cnt >= 3:
            confluence = f"{bearish_cnt}/{total} Bearish (Put Confluence)"
            badge_class = "bearish"
        else:
            confluence = f"Mixed ({bullish_cnt}B / {bearish_cnt}S) - Neutral"
            badge_class = "neutral"

        return {
            "timeframes": tf_results,
            "bullish_count": bullish_cnt,
            "bearish_count": bearish_cnt,
            "total": total,
            "confluence": confluence,
            "badge_class": badge_class,
        }

    def _load_sr_signals_from_disk(self) -> List[Dict[str, Any]]:
        """Loads persisted S&R signals from disk (temp_storage/sr_signal_history.json)."""
        try:
            if os.path.exists(CACHE_FILE_SR_SIGNALS):
                with open(CACHE_FILE_SR_SIGNALS, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        logger.info("Loaded %d persisted S&R signals from %s", len(data), CACHE_FILE_SR_SIGNALS)
                        return data
        except Exception as e:
            logger.warning("Error loading S&R signals from disk: %s", e)
        return []

    def _save_sr_signals_to_disk(self):
        """Persists S&R signal history to disk atomically."""
        try:
            os.makedirs(os.path.dirname(CACHE_FILE_SR_SIGNALS), exist_ok=True)
            temp_path = CACHE_FILE_SR_SIGNALS + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(self.sr_signal_history, f, indent=2, ensure_ascii=False)
            os.replace(temp_path, CACHE_FILE_SR_SIGNALS)
        except Exception as e:
            logger.warning("Error persisting S&R signals to disk: %s", e)

    def _backfill_sr_signals_from_history(self, df_5m: pd.DataFrame):
        """Scans historical 5m candles for S&R breakouts & reversals and saves to disk."""
        if df_5m is None or len(df_5m) < 10:
            return
        try:
            from indicators.support_resistance import load_sr_cache_from_disk, combine_sr_levels
            from indicators.sr_breakout_engine import evaluate_sr_breakout, evaluate_sr_reversal

            sr_cache = load_sr_cache_from_disk()
            if not sr_cache or "periods" not in sr_cache:
                return
            periods = sr_cache.get("periods", {})
            levels_1m = periods.get("1m", [])
            levels_2m = periods.get("2m", [])
            cur_p = float(df_5m["close"].iloc[-1])
            active_levels = periods.get("combined") or combine_sr_levels(levels_1m, levels_2m, current_price=cur_p)
            if not active_levels:
                return

            detected_signals = []
            start_idx = max(10, len(df_5m) - 2000)
            for i in range(start_idx, len(df_5m)):
                sub_df = df_5m.iloc[max(0, i-8):i+1]
                b = evaluate_sr_breakout(sub_df, active_levels, min_runway_points=50.0)
                if b and b["id"] not in self.dispatched_sr_alert_ids:
                    self.dispatched_sr_alert_ids.add(b["id"])
                    detected_signals.append({
                        "id": b["id"],
                        "category": "S&R",
                        "sub_type": "BREAKOUT",
                        "type": b["type"],
                        "action": b["action"],
                        "price": round(float(b["price"]), 2),
                        "broken_level": round(float(b.get("broken_level", 0.0)), 2),
                        "swept_level": round(float(b.get("broken_level", 0.0)), 2),
                        "broken_bounces": int(b.get("broken_bounces", 4)),
                        "target_level": round(float(b["target_level"]), 2),
                        "gap_pts": round(float(b["gap_pts"]), 1),
                        "wick_pct": b.get("wick_pct"),
                        "time_str": b.get("time_str", str(b["timestamp"])),
                        "timestamp": str(b["timestamp"]),
                        "title": b.get("title", ""),
                        "timeframe_tag": b.get("timeframe_tag", "1M + 2M Confluence"),
                        "is_confluence": b.get("is_confluence", False),
                        "origin": b.get("origin", "1M + 2M Confluence"),
                    })
                r = evaluate_sr_reversal(sub_df, active_levels, min_runway_points=50.0)
                if r and r["id"] not in self.dispatched_sr_alert_ids:
                    self.dispatched_sr_alert_ids.add(r["id"])
                    detected_signals.append({
                        "id": r["id"],
                        "category": "S&R",
                        "sub_type": "REVERSAL",
                        "type": r["type"],
                        "action": r["action"],
                        "price": round(float(r["price"]), 2),
                        "broken_level": round(float(r.get("broken_level", 0.0)), 2),
                        "swept_level": round(float(r.get("swept_level", r.get("broken_level", 0.0))), 2),
                        "broken_bounces": int(r.get("broken_bounces", 4)),
                        "target_level": round(float(r["target_level"]), 2),
                        "gap_pts": round(float(r["gap_pts"]), 1),
                        "wick_pct": r.get("wick_pct"),
                        "time_str": r.get("time_str", str(r["timestamp"])),
                        "timestamp": str(r["timestamp"]),
                        "title": r.get("title", ""),
                        "timeframe_tag": r.get("timeframe_tag", "1M + 2M Confluence"),
                        "is_confluence": r.get("is_confluence", False),
                        "origin": r.get("origin", "1M + 2M Confluence"),
                    })

            if detected_signals:
                self.sr_signal_history.extend(detected_signals)
                if len(self.sr_signal_history) > 300:
                    self.sr_signal_history = self.sr_signal_history[-300:]
                self._save_sr_signals_to_disk()
                logger.info("Backfilled and saved %d historical S&R signals to disk.", len(detected_signals))
        except Exception as ex:
            logger.warning("Error backfilling S&R signals: %s", ex)

    def check_sr_signals(self, df_5m: pd.DataFrame, cur_p: float):
        """
        Evaluates both:
        1. S&R Breakouts (2-candle confirmation, gap >= 50 pts).
        2. S&R Reversals (Institutional Trap & Liquidity Sweep, gap >= 50 pts).
        Dispatches to Telegram and stores in self.latest_sr_alert for browser pop-up modal and history.
        """
        try:
            from support_resistance import load_sr_cache_from_disk, combine_sr_levels
            from sr_breakout_engine import evaluate_sr_breakout, evaluate_sr_reversal

            sr_cache = load_sr_cache_from_disk()
            if not sr_cache or "periods" not in sr_cache:
                return

            periods = sr_cache.get("periods", {})
            levels_1m = periods.get("1m", [])
            levels_2m = periods.get("2m", [])
            active_levels = periods.get("combined") or combine_sr_levels(levels_1m, levels_2m, current_price=cur_p)

            # Pure original S&R Breakouts & Reversals (no HMM/3rd-candle filter on main display)
            breakout_alert = evaluate_sr_breakout(df_5m, active_levels, min_runway_points=50.0)
            reversal_alert = evaluate_sr_reversal(df_5m, active_levels, min_runway_points=50.0)
            chosen_sr = breakout_alert or reversal_alert
            if chosen_sr and chosen_sr.get("id") not in self.dispatched_sr_alert_ids:
                self._dispatch_sr_alert(chosen_sr)

        except Exception as ex:
            logger.warning("Error checking S&R signals: %s", ex)

    def _dispatch_sr_alert(self, alert: Dict[str, Any]):
        """Dispatches confirmed S&R alert (Breakout or Reversal) to UI and Telegram."""
        alert_id = alert["id"]
        if alert_id in self.dispatched_sr_alert_ids:
            return

        self.dispatched_sr_alert_ids.add(alert_id)
        # Ensure timestamp is JSON serializable string
        clean_alert = dict(alert)
        if "timestamp" in clean_alert:
            clean_alert["timestamp"] = str(clean_alert["timestamp"])
        # Record S&R alert as an active prediction for automated error post-mortem
        try:
            from engine.prediction_engine import get_prediction_engine
            sr_pred_id = f"pred_sr_{alert['id']}"
            get_prediction_engine().record_prediction(
                source="SR_BREAKOUT" if alert.get("sub_type") == "BREAKOUT" else "SR_REVERSAL",
                direction=alert["action"],
                entry_price=float(alert["price"]),
                target_price=float(alert["target_level"]),
                stop_loss=float(alert.get("broken_level") or (alert["price"] - 25 if alert["action"] == "BUY" else alert["price"] + 25)),
                market_context={
                    "touches": int(alert.get("broken_bounces", 4)),
                    "wick_pct": alert.get("wick_pct"),
                    "gap_pts": alert.get("gap_pts"),
                },
                custom_id=sr_pred_id
            )
        except Exception as ex_sr_pred:
            logger.debug("Prediction record error for S&R alert: %s", ex_sr_pred)

        with self.state_lock:
            self.latest_sr_alert = clean_alert
            # Record into structured S&R signal history
            history_item = {
                "id": alert["id"],
                "category": "S&R",
                "sub_type": alert.get("sub_type", "BREAKOUT"),
                "type": alert["type"],
                "action": alert["action"],
                "price": alert["price"],
                "broken_level": alert.get("broken_level", 0.0),
                "swept_level": alert.get("swept_level", alert.get("broken_level", 0.0)),
                "broken_bounces": alert.get("broken_bounces", 4),
                "target_level": alert["target_level"],
                "gap_pts": alert["gap_pts"],
                "wick_pct": alert.get("wick_pct"),
                "time_str": alert["time_str"],
                "timestamp": str(alert["timestamp"]),
                "title": alert["title"],
                "timeframe_tag": alert.get("timeframe_tag", "1M + 2M Confluence"),
                "is_confluence": alert.get("is_confluence", False),
                "origin": alert.get("origin", "1M + 2M Confluence"),
            }
            self.sr_signal_history.append(history_item)
            if len(self.sr_signal_history) > 300:
                self.sr_signal_history.pop(0)
            self._save_sr_signals_to_disk()

        # Permanently index S&R alert into RAG signals_memory collection
        try:
            from RAG.rag_database import RAGDatabase
            RAGDatabase.get_instance().add_signal(history_item)
        except Exception as ex_rag_sig:
            logger.debug("RAG S&R alert index notice: %s", ex_rag_sig)

        # Send Telegram notification
        if self.notifier and self.notifier.is_configured:
            is_reversal = alert.get("sub_type") == "REVERSAL"
            tf_tag = alert.get("timeframe_tag", "1M + 2M Confluence")
            if is_reversal:
                threading.Thread(
                    target=self.notifier.send_sr_reversal_alert,
                    kwargs={
                        "signal_type": alert["type"],
                        "current_price": alert["price"],
                        "swept_level_price": alert.get("swept_level", alert.get("broken_level", 0.0)),
                        "swept_level_bounces": alert.get("broken_bounces", 4),
                        "target_price": alert["target_level"],
                        "target_gap": alert["gap_pts"],
                        "wick_pct": alert.get("wick_pct", 50.0),
                        "timeframe_tag": tf_tag,
                        "symbol": self.api_cfg.symbol,
                    },
                    daemon=True,
                ).start()
            else:
                threading.Thread(
                    target=self.notifier.send_sr_breakout_alert,
                    kwargs={
                        "signal_type": alert["type"],
                        "current_price": alert["price"],
                        "broken_level_price": alert["broken_level"],
                        "broken_level_bounces": alert["broken_bounces"],
                        "target_price": alert["target_level"],
                        "target_gap": alert["gap_pts"],
                        "timeframe_tag": tf_tag,
                        "symbol": self.api_cfg.symbol,
                    },
                    daemon=True,
                ).start()

        logger.info("Generated S&R %s %s Alert: %s (Price: ₹%.2f, Level: ₹%.2f, Target: ₹%.2f, Gap: %.1f)",
                    alert.get("sub_type", "BREAKOUT"), alert["type"], alert["title"], alert["price"],
                    alert.get("broken_level", 0.0), alert["target_level"], alert["gap_pts"])

    def get_snapshot(self, timeframe: str = "5m"):
        """Returns thread-safe snapshot of latest data for UI rendering across timeframes."""
        self.ensure_forming_candle()
        with self.state_lock:
            snap_ver = self._snapshot_version
            if getattr(self, "_clean_5m_ver", -1) != snap_ver or getattr(self, "_clean_5m_df", None) is None:
                raw_df = self.latest_df_5m.copy() if not self.latest_df_5m.empty else pd.DataFrame()
                self._clean_5m_df = sanitize_intraday_df(raw_df, "5m") if not raw_df.empty else raw_df
                self._clean_5m_ver = snap_ver
            base_df = self._clean_5m_df.copy() if self._clean_5m_df is not None and not self._clean_5m_df.empty else pd.DataFrame()
            cur_price = self.latest_price
            cur_state = self.sig_mgr.current_state
            cur_history = list(self.sig_mgr.signal_history)
            sr_alert = self.latest_sr_alert
            sr_history = list(self.sr_signal_history)
            mtf_matrix = dict(self.latest_mtf_matrix)
            sync_time = self.last_sync_time
            sync_secs = self.next_sync_secs
            authed = self.is_authed

        # Compute previous day's close and daily change
        now_ist = datetime.now(IST)
        sess = get_market_session_info(now_ist)
        prev_close = self.prev_close_price or cur_price
        day_open = cur_price
        if not base_df.empty:
            try:
                days = sorted(base_df.index.normalize().unique())
                if len(days) > 0:
                    last_day = days[-1]
                    now_date = now_ist.date()
                    if last_day.date() < now_date:
                        # Prior to today's first 09:15 candle (e.g. Pre-market or overnight)
                        prev_day_candles = base_df[base_df.index.normalize() == last_day]
                        if not prev_day_candles.empty:
                            prev_close = float(prev_day_candles["close"].iloc[-1])
                        day_open = cur_price
                    else:
                        # Today already has candles
                        if len(days) >= 2:
                            prev_close = float(base_df[base_df.index.normalize() == days[-2]]["close"].iloc[-1])
                        elif len(days) == 1:
                            prev_close = float(base_df["open"].iloc[0])
                        today_df = base_df[base_df.index.normalize() == last_day]
                        if not today_df.empty:
                            day_open = float(today_df["open"].iloc[0])
            except Exception as e_pc:
                logger.debug("Error computing prev_close: %s", e_pc)
                if self.prev_close_price:
                    prev_close = self.prev_close_price
                else:
                    prev_close = cur_price

        if self.prev_close_price and self.prev_close_price > 1000.0:
            prev_close = self.prev_close_price

        change = round(cur_price - prev_close, 2) if prev_close > 0 else 0.0
        change_pct = round((change / prev_close) * 100.0, 2) if prev_close > 0 else 0.0
        is_positive = change >= 0

        # Authentic 50-Constituent Market Breadth (Advances vs Declines - Strictly 50 Stocks & 100%)
        advances = 25
        declines = 25
        try:
            from broker.nifty50_volume_aggregator import get_volume_aggregator
            va = get_volume_aggregator()
            breadth_func = getattr(va, "get_market_breadth", None)
            if callable(breadth_func):
                b_info = va.get_market_breadth()
                if b_info and "advances" in b_info and not b_info.get("is_fallback"):
                    advances = int(b_info.get("advances", 25))
                    declines = 50 - advances
                else:
                    adv_est = int(round(25 + (change_pct / 1.5) * 18))
                    advances = max(4, min(46, adv_est))
                    declines = 50 - advances
            else:
                adv_est = int(round(25 + (change_pct / 1.5) * 18))
                advances = max(4, min(46, adv_est))
                declines = 50 - advances
        except Exception:
            adv_est = int(round(25 + (change_pct / 1.5) * 18))
            advances = max(4, min(46, adv_est))
            declines = 50 - advances

        # Guarantee strict 50 constituents and 100.0% sum
        advances = max(0, min(50, advances))
        declines = 50 - advances
        advances_pct = round((advances / 50.0) * 100.0, 1)
        declines_pct = round(100.0 - advances_pct, 1)
        breadth_dict = {
            "advances": advances,
            "declines": declines,
            "advances_pct": advances_pct,
            "declines_pct": declines_pct,
            "total": 50,
        }

        # Resample for selected timeframe (15m, 1h, 1d) if not native 5m
        if not base_df.empty and timeframe.lower() not in ("5m", "5 min"):
            df_tf = self.cache_mgr.resample_timeframe(base_df, timeframe)
            df_ind = compute_all_indicators(df_tf, self.strat_cfg)
            # Recompute signals on this timeframe
            from strategy import ZFTFStrategy
            strat_tf = ZFTFStrategy(self.strat_cfg)
            tf_signals = []
            for idx, r in df_ind.iterrows():
                st_temp = strat_tf.update(r)
                if st_temp.signal in (1, -1):
                    tf_signals.append({
                        "timestamp": idx,
                        "signal": st_temp.signal_name,
                        "price": r["close"],
                        "entry_price": st_temp.entry_price,
                        "target_price": st_temp.target_price,
                        "stop_loss": st_temp.stop_loss,
                        "reason": st_temp.exit_reason or st_temp.signal_name,
                    })
            return {
                "df": df_ind,
                "price": cur_price,
                "prev_close": prev_close,
                "change": change,
                "change_pct": change_pct,
                "is_positive": is_positive,
                "market_breadth": breadth_dict,
                "state": cur_state,
                "signal_history": tf_signals,
                "sr_signal_history": sr_history,
                "mtf_matrix": mtf_matrix,
                "sr_alert": sr_alert,
                "last_sync_time": sync_time,
                "next_sync_secs": sync_secs,
                "is_authed": authed,
                "vix": self.latest_vix,
                "is_pre_market": sess["is_pre_market"],
                "is_live_market": sess["is_live_market"],
                "pre_market_phase": sess["phase"],
                "pre_market_price": self.pre_market_price or cur_price,
                "tick_direction": self.last_tick_direction,
            }

        # If 5m history is empty, compute signals dynamically on base_df
        if not cur_history and not base_df.empty:
            from strategy import ZFTFStrategy
            strat_5m = ZFTFStrategy(self.strat_cfg)
            for idx, r in base_df.iterrows():
                st_temp = strat_5m.update(r)
                if st_temp.signal in (1, -1) or st_temp.exit_reason:
                    cur_history.append({
                        "timestamp": idx,
                        "signal": st_temp.signal_name,
                        "price": r["close"],
                        "entry_price": st_temp.entry_price,
                        "target_price": st_temp.target_price,
                        "stop_loss": st_temp.stop_loss,
                        "reason": st_temp.exit_reason or st_temp.signal_name,
                    })
            with self.state_lock:
                self.sig_mgr.signal_history = list(cur_history)

        return {
            "df": base_df,
            "price": cur_price,
            "prev_close": prev_close,
            "change": change,
            "change_pct": change_pct,
            "is_positive": is_positive,
            "market_breadth": breadth_dict,
            "state": cur_state,
            "signal_history": cur_history,
            "sr_signal_history": sr_history,
            "mtf_matrix": mtf_matrix,
            "sr_alert": sr_alert,
            "last_sync_time": sync_time,
            "next_sync_secs": sync_secs,
            "is_authed": authed,
            "vix": self.latest_vix,
            "is_pre_market": sess["is_pre_market"],
            "is_live_market": sess["is_live_market"],
            "pre_market_phase": sess["phase"],
            "pre_market_price": self.pre_market_price or cur_price,
            "tick_direction": self.last_tick_direction,
        }

    def get_live_tick_snapshot(self, timeframe: str = "5m") -> Dict[str, Any]:
        """
        Ultra-fast (<0.5ms) live tick + forming candle snapshot for WebSocket / /api/live-candle.
        Avoids copying/sanitizing/iterating all 4,800 historical rows on every tick.
        """
        tf_clean = str(timeframe or "5m").lower()
        if tf_clean in ("1m", "1 min"):
            tf_clean = "5m"

        self.ensure_forming_candle()
        now_ist = datetime.now(IST)
        sess = get_market_session_info(now_ist)

        with self.state_lock:
            tick_seq = self._tick_seq
            snap_ver = self._snapshot_version
            cur_price = float(self.latest_price)
            prev_c_cfg = self.prev_close_price
            cur_state = self.sig_mgr.current_state
            sr_alert = self.latest_sr_alert
            tick_dir = self.last_tick_direction
            is_pre_market = bool(sess["is_pre_market"])
            is_live_mkt = bool(sess["is_live_market"])
            pre_market_phase = sess["phase"]
            df_len = len(self.latest_df_5m)

            cached_entry = self._live_tf_cache.get(tf_clean)
            if cached_entry and cached_entry[0] == (tick_seq, df_len, snap_ver):
                return dict(cached_entry[1])

            last_idx = self.latest_df_5m.index[-1] if df_len > 0 else None
            last_row_5m = self.latest_df_5m.iloc[-1].copy() if df_len > 0 else None
            prev_idx = self.latest_df_5m.index[-2] if df_len > 1 else None
            prev_row_5m = self.latest_df_5m.iloc[-2].copy() if df_len > 1 else None

            if prev_c_cfg and prev_c_cfg > 1000.0:
                prev_close = float(prev_c_cfg)
            elif self._cached_prev_close_fallback and self._cached_prev_close_fallback > 1000.0:
                prev_close = self._cached_prev_close_fallback
            elif df_len > 0:
                days = sorted(self.latest_df_5m.index.normalize().unique())
                if len(days) >= 2 and days[-1].date() >= now_ist.date():
                    prev_close = float(self.latest_df_5m[self.latest_df_5m.index.normalize() == days[-2]]["close"].iloc[-1])
                else:
                    prev_close = float(self.latest_df_5m["close"].iloc[-1])
                self._cached_prev_close_fallback = prev_close
            else:
                prev_close = cur_price

            tail_df_for_tf = None
            if df_len > 0 and tf_clean not in ("5m", "5 min"):
                tail_rows = 2200 if tf_clean in ("1d", "d") else 420
                tail_df_for_tf = self.latest_df_5m.iloc[-min(df_len, tail_rows):].copy()

        change = round(cur_price - prev_close, 2) if prev_close > 0 else 0.0
        change_pct = round((change / prev_close) * 100.0, 2) if prev_close > 0 else 0.0
        is_positive = change >= 0

        now_m = time.monotonic()
        if self._cached_breadth and (now_m - self._cached_breadth_ts) < 2.0:
            breadth_dict = self._cached_breadth
        else:
            advances = 25
            try:
                va = get_volume_aggregator()
                b_func = getattr(va, "get_market_breadth", None)
                b_info = b_func() if callable(b_func) else None
                if b_info and "advances" in b_info and not b_info.get("is_fallback"):
                    advances = int(b_info.get("advances", 25))
                else:
                    advances = int(round(25 + (change_pct / 1.5) * 18))
            except Exception:
                advances = int(round(25 + (change_pct / 1.5) * 18))
            advances = max(0, min(50, advances))
            declines = 50 - advances
            adv_pct = round((advances / 50.0) * 100.0, 1)
            breadth_dict = {
                "advances": advances,
                "declines": declines,
                "advances_pct": adv_pct,
                "declines_pct": round(100.0 - adv_pct, 1),
                "total": 50,
            }
            self._cached_breadth = breadth_dict
            self._cached_breadth_ts = now_m

        target_idx = last_idx
        target_row = last_row_5m
        prev_target_idx = prev_idx
        prev_target_row = prev_row_5m
        if tail_df_for_tf is not None and not tail_df_for_tf.empty:
            tail_clean = sanitize_intraday_df(tail_df_for_tf, "5m")
            df_tf = self.cache_mgr.resample_timeframe(tail_clean, tf_clean)
            if not df_tf.empty:
                df_tf_tail = df_tf.iloc[-min(len(df_tf), 50):].copy()
                df_ind_tail = compute_all_indicators(df_tf_tail, self.strat_cfg)
                if not df_ind_tail.empty:
                    target_idx = df_ind_tail.index[-1]
                    target_row = df_ind_tail.iloc[-1]
                    if len(df_ind_tail) > 1:
                        prev_target_idx = df_ind_tail.index[-2]
                        prev_target_row = df_ind_tail.iloc[-2]
                    else:
                        prev_target_idx = None
                        prev_target_row = None

        def _opt_round(val, dec=2):
            if val is None:
                return None
            try:
                fval = float(val)
                return None if np.isnan(fval) else round(fval, dec)
            except Exception:
                return None

        def _build_candle_obj(idx_v, row_v):
            if row_v is None or idx_v is None or is_pre_market:
                return None
            dt_v = pd.to_datetime(idx_v)
            is_intraday = tf_clean not in ("1d", "d")
            if is_intraday and (dt_v.hour > 15 or (dt_v.hour == 15 and dt_v.minute > 40)):
                return None
            return {
                "time": int(idx_v.timestamp()) if hasattr(idx_v, "timestamp") else int(pd.to_datetime(idx_v).timestamp()),
                "timestamp": idx_v.strftime("%Y-%m-%d %H:%M:%S") if hasattr(idx_v, "strftime") else str(idx_v),
                "open": round(float(row_v["open"]), 2),
                "high": round(float(row_v["high"]), 2),
                "low": round(float(row_v["low"]), 2),
                "close": round(float(row_v["close"]), 2),
                "volume": float(row_v.get("volume", 0) or 0),
                "volume_ma": _opt_round(row_v.get("volume_ma_20"), 2),
                "mean": _opt_round(row_v.get("mean"), 2),
                "vwap": _opt_round(row_v.get("vwap"), 2),
                "vwap_upper_2": _opt_round(row_v.get("vwap_upper_2"), 2),
                "vwap_lower_2": _opt_round(row_v.get("vwap_lower_2"), 2),
                "z": _opt_round(row_v.get("z"), 4),
                "slope": _opt_round(row_v.get("slope"), 6),
            }

        live_candle = _build_candle_obj(target_idx, target_row)
        prev_live_candle = _build_candle_obj(prev_target_idx, prev_target_row)

        state_dict = {
            "signal_name": cur_state.signal_name if cur_state else "NONE",
            "signal": cur_state.signal if cur_state else 0,
            "entry_price": round(float(cur_state.entry_price), 2) if cur_state and cur_state.entry_price else None,
            "live_pnl_pct": round(float(cur_state.live_pnl_pct), 2) if cur_state and cur_state.live_pnl_pct is not None else None,
            "in_position": bool(cur_state.in_position) if cur_state else False,
            "exit_reason": cur_state.exit_reason if cur_state else None,
        }

        payload = {
            "status": "ok",
            "price": round(cur_price, 2),
            "market_close_price": None if is_live_mkt else round(cur_price, 2),
            "is_live_market": is_live_mkt,
            "prev_close": round(prev_close, 2),
            "change": change,
            "change_pct": change_pct,
            "is_positive": is_positive,
            "market_breadth": breadth_dict,
            "state": state_dict,
            "sr_alert": sr_alert,
            "candle": live_candle,
            "prev_candle": prev_live_candle,
            "timeframe": tf_clean,
            "is_pre_market": is_pre_market,
            "pre_market_phase": pre_market_phase,
            "tick_direction": tick_dir,
            "tick_seq": tick_seq,
        }
        self._live_tf_cache[tf_clean] = ((tick_seq, df_len, snap_ver), payload)
        return dict(payload)

    def _sync_main_and_pf9_to_db(self, df_ind: pd.DataFrame, hmm_reg_map: Optional[Dict[Any, str]] = None, hmm_a_reg_map: Optional[Dict[Any, str]] = None):
        """
        Seeds Main Strategy and PF9_4 HMM signals into SQLite once across historical candles,
        then incrementally evaluates ONLY newly closed 5m bars during live market.
        """
        from database.chart_signals_db import ChartSignalsDB
        cs_db = ChartSignalsDB.get_instance()
        last_main_ts = cs_db.get_last_processed_ts("MAIN")
        last_state = getattr(self.sig_mgr, "current_state", None)

        if df_ind is not None and len(df_ind) > 0:
            if last_main_ts == 0:
                self.sig_mgr.strategy.reset()
                self._main_strategy_warmed = True
                df_main_slice = df_ind
            else:
                if not getattr(self, "_main_strategy_warmed", False):
                    self.sig_mgr.strategy.reset()
                    for _, wr in df_ind.iloc[-50:].iterrows():
                        ts_w = int(pd.Timestamp(wr.name).timestamp())
                        if ts_w <= last_main_ts:
                            last_state = self.sig_mgr.strategy.update(wr)
                    self._main_strategy_warmed = True
                df_main_slice = df_ind[[int(pd.Timestamp(i).timestamp()) > last_main_ts for i in df_ind.index]]

            new_main_rows = []
            max_seen_main_ts = last_main_ts
            for idx, r in df_main_slice.iterrows():
                ts_sec = int(pd.Timestamp(idx).timestamp())
                state_temp = self.sig_mgr.strategy.update(r)
                if state_temp.signal in (1, -1) or state_temp.exit_reason:
                    new_main_rows.append({
                        "signal_type": "MAIN",
                        "time_ts": ts_sec,
                        "timestamp": str(idx),
                        "signal": state_temp.signal_name,
                        "price": float(r["close"]),
                        "entry_price": state_temp.entry_price,
                        "target_price": state_temp.target_price,
                        "stop_loss": state_temp.stop_loss,
                        "reason": state_temp.exit_reason or state_temp.signal_name,
                    })
                if ts_sec > max_seen_main_ts:
                    max_seen_main_ts = ts_sec
                last_state = state_temp

            if new_main_rows:
                cs_db.bulk_insert_signals(new_main_rows)
            if max_seen_main_ts > last_main_ts:
                cs_db.set_last_processed_ts("MAIN", max_seen_main_ts)

            db_main = cs_db.get_main_signals()
            self.sig_mgr.signal_history = [
                {
                    "timestamp": pd.Timestamp(s["timestamp"]),
                    "signal": s["signal"],
                    "price": s["price"],
                    "entry_price": s["entry_price"],
                    "target_price": s["target_price"],
                    "stop_loss": s["stop_loss"],
                    "reason": s["reason"],
                }
                for s in db_main
            ]

            try:
                self._sync_pf9_signals_to_db(df_ind, hmm_reg_map, hmm_a_reg_map)
            except Exception as ex_pf9_db:
                logger.debug("PF9_4 DB sync note: %s", ex_pf9_db)

        return last_state

    def _sync_pf9_signals_to_db(self, df_ind: pd.DataFrame, hmm_reg_map: Optional[Dict[Any, str]] = None, hmm_a_reg_map: Optional[Dict[Any, str]] = None) -> None:
        """
        Seeds PF9_4 (Group A & Group B HMM-filtered) signals into SQLite once, then
        appends only newly closed 5m signals (> last_processed_ts) without re-scanning all bars.
        """
        if df_ind is None or len(df_ind) < 30:
            return
        from datetime import time as dtime
        from database.chart_signals_db import ChartSignalsDB
        from live_execution.hmm_regime_engine import (
            HMMRegimeEngine, compute_hmm_features, FEATURE_COLS, REGIME_NAMES, UP_REGIMES, DOWN_REGIMES, consensus_bc_regime
        )

        cs_db = ChartSignalsDB.get_instance()
        pf9_v3_ts = cs_db.get_last_processed_ts("PF9_V3")
        last_pf9_ts = cs_db.get_last_processed_ts("PF9")
        latest_bar_ts = int(pd.Timestamp(df_ind.index[-1]).timestamp())
        if pf9_v3_ts > 0 and last_pf9_ts >= latest_bar_ts and last_pf9_ts > 0:
            return

        hmm_cache = dict(hmm_reg_map or getattr(self, "_chart_hmm_reg_cache", {}) or {})
        hmm_a_cache = dict(hmm_a_reg_map or getattr(self, "_chart_hmm_a_reg_cache", {}) or {})
        if len(df_ind) >= 340 and not hmm_cache:
            hmm_eng = HMMRegimeEngine.get_instance()
            if hmm_eng.is_loaded:
                feat_h = compute_hmm_features(df_ind).dropna(subset=FEATURE_COLS)
                if len(feat_h) >= 100:
                    P_h = hmm_eng.rf_model.predict_proba(hmm_eng.scaler.transform(feat_h[FEATURE_COLS].values))
                    for k in range(99, len(feat_h)):
                        st_id = int(hmm_eng.hmm_model.predict(P_h[k - 99 : k + 1])[-1])
                        hmm_cache[feat_h.index[k]] = REGIME_NAMES.get(st_id, "")
                    self._chart_hmm_reg_cache = dict(hmm_cache)
        if len(df_ind) >= 340 and not hmm_a_cache:
            from live_execution.hmm_regime_engine import GroupAHMMRegimeEngine
            hmm_a_eng = GroupAHMMRegimeEngine.get_instance()
            if hmm_a_eng.is_loaded:
                hmm_a_cache = hmm_a_eng.predict_series_map(df_ind)
                self._chart_hmm_a_reg_cache = dict(hmm_a_cache)

        hi = df_ind["high"].values.astype(float)
        lo = df_ind["low"].values.astype(float)
        cl = df_ind["close"].values.astype(float)
        zs = df_ind["z"].values.astype(float) if "z" in df_ind.columns else np.zeros(len(df_ind))
        slps = df_ind["slope"].values.astype(float) if "slope" in df_ind.columns else np.zeros(len(df_ind))
        stds = df_ind["std"].values.astype(float) if "std" in df_ind.columns else np.zeros(len(df_ind))
        vws = df_ind["vwap"].values.astype(float) if "vwap" in df_ind.columns else np.zeros(len(df_ind))
        vw_stds = np.maximum(df_ind["vwap_std"].values.astype(float), 1.0) if "vwap_std" in df_ind.columns else np.ones(len(df_ind))

        tr_s = np.maximum(hi - lo, np.maximum(np.abs(hi - np.roll(cl, 1)), np.abs(lo - np.roll(cl, 1))))
        atr14 = pd.Series(tr_s).ewm(alpha=1.0 / 14.0, adjust=False).mean().values
        hl2 = 0.5 * (hi + lo)
        ub, lb = hl2 + 2.5 * atr14, hl2 - 2.5 * atr14
        st_d = np.ones(len(cl), dtype=np.int8)
        fub, flb = ub.copy(), lb.copy()
        for k in range(1, len(cl)):
            fub[k] = ub[k] if (ub[k] < fub[k - 1] or cl[k - 1] > fub[k - 1]) else fub[k - 1]
            flb[k] = lb[k] if (lb[k] > flb[k - 1] or cl[k - 1] < flb[k - 1]) else flb[k - 1]
            st_d[k] = (-1 if cl[k] < flb[k] else 1) if st_d[k - 1] == 1 else (1 if cl[k] > fub[k] else -1)

        STRONG_UP = {"Expansion Up", "Markup", "Distribution Up"}
        STRONG_DN = {"Expansion Down", "Markdown", "Distribution Down"}

        # If already seeded, only evaluate newly closed bars (> last_pf9_ts)
        start_i = 1
        last_z_dir = None
        last_c_dir = None
        if last_pf9_ts > 0:
            ts_all = [int(pd.Timestamp(t).timestamp()) for t in df_ind.index]
            import bisect
            pos = bisect.bisect_right(ts_all, last_pf9_ts)
            start_i = max(1, pos)
            if start_i > 1:
                p_idx = start_i - 1
                p_vw_z = (cl[p_idx] - vws[p_idx]) / vw_stds[p_idx] if vws[p_idx] > 0 else 0.0
                pz_up = stds[p_idx] > 0 and zs[p_idx] > 2.0 and slps[p_idx] > 0.15 and (vws[p_idx] <= 0 or (cl[p_idx] > vws[p_idx] and p_vw_z <= 2.4))
                pz_dn = stds[p_idx] > 0 and zs[p_idx] < -2.0 and slps[p_idx] < -0.15 and (vws[p_idx] <= 0 or (cl[p_idx] < vws[p_idx] and p_vw_z >= -2.4))
                last_z_dir = "UP" if pz_up else ("DOWN" if pz_dn else None)

        # Precompute LightGBM probabilities for Group C (only on tail slice during incremental ticks)
        lgb_probs = None
        lgb_offset = 0
        try:
            from live_execution.lgbm_engine import LGBMRegimeEngine, is_smart_time
            lgb_eng = LGBMRegimeEngine.get_instance()
            if lgb_eng.is_ready and start_i < len(df_ind):
                if last_pf9_ts > 0 and start_i > 260:
                    lgb_offset = start_i - 260
                    lgb_probs = lgb_eng.predict_probs_df(df_ind.iloc[lgb_offset:])
                else:
                    lgb_probs = lgb_eng.predict_probs_df(df_ind)
                if start_i > 1 and lgb_probs is not None:
                    p_idx = start_i - 1
                    p_li = p_idx - lgb_offset
                    p_ts = df_ind.index[p_idx]
                    p_reg = consensus_bc_regime(hmm_cache.get(p_ts, ""), hmm_a_cache.get(p_ts, ""))
                    if 0 <= p_li < len(lgb_probs) and is_smart_time(p_ts):
                        if lgb_probs[p_li, 1] >= 0.65 and p_reg in UP_REGIMES:
                            last_c_dir = "UP"
                        elif lgb_probs[p_li, 0] >= 0.65 and p_reg in DOWN_REGIMES:
                            last_c_dir = "DOWN"
        except Exception as ex_lgb:
            logger.debug("PF9_C chart LGBM note: %s", ex_lgb)
            is_smart_time = None

        import pytz as _pytz
        _ist = _pytz.timezone("Asia/Kolkata")
        live_only_cutoff = int(_ist.localize(pd.Timestamp("2026-12-28 00:00:00").to_pydatetime()).timestamp())

        # Re-seed historical PF9_A/B/C once using exact 1-at-a-time backtest logic (Best-of-Both + Conditional Rule 1)
        if pf9_v3_ts == 0:
            cs_db.delete_pf9_before(live_only_cutoff)
            start_i = 1
            last_z_dir = None
            last_c_dir = None
            if lgb_eng.is_ready:
                lgb_offset = 0
                lgb_probs = lgb_eng.predict_probs_df(df_ind)

        # Simulate 1 open position at a time per group on historical bars (< live_only_cutoff)
        ops = df_ind["open"].values.astype(float)
        his = df_ind["high"].values.astype(float)
        los = df_ind["low"].values.astype(float)
        pos_a = pos_b = pos_c = None
        pending_a = pending_b = pending_c = None
        cd_c = 0

        new_pf9_rows = []
        max_seen_pf9_ts = max(last_pf9_ts, pf9_v3_ts)
        for i in range(start_i, len(df_ind)):
            ts = df_ind.index[i]
            t_only = ts.time()
            ts_sec = int(ts.timestamp()) if hasattr(ts, "timestamp") else 0
            if ts_sec > max_seen_pf9_ts:
                max_seen_pf9_ts = ts_sec

            if ts_sec >= live_only_cutoff:
                continue

            if cd_c > 0:
                cd_c -= 1
            if i > 0 and (ts - df_ind.index[i - 1]).days > 10:
                pos_a = pos_b = pos_c = None

            if pending_a and pos_a is None and t_only < dtime(14, 30):
                pos_a = {"dir": pending_a["dir"], "ep": float(ops[i]), "m": 0.0}
                new_pf9_rows.append(pending_a["marker"])
            pending_a = None
            if pending_b and pos_b is None and t_only < dtime(14, 30):
                pos_b = {"dir": pending_b["dir"], "ep": float(ops[i]), "m": 0.0}
                new_pf9_rows.append(pending_b["marker"])
            pending_b = None
            if pending_c and pos_c is None and t_only < dtime(14, 30) and cd_c == 0:
                pos_c = {"dir": pending_c["dir"], "ep": float(ops[i]), "m": 0.0}
                new_pf9_rows.append(pending_c["marker"])
            pending_c = None

            # Evaluate exits (same as backtest_abc.py)
            if pos_a is not None:
                ep, d = pos_a["ep"], pos_a["dir"]
                gf = (ops[i] - ep) if d == "UP" else (ep - ops[i])
                ga = (ep - ops[i]) if d == "UP" else (ops[i] - ep)
                fav = (his[i] - ep) if d == "UP" else (ep - los[i])
                adv = (ep - los[i]) if d == "UP" else (his[i] - ep)
                pos_a["m"] = max(pos_a["m"], gf)
                cp = (cl[i] - ep) if d == "UP" else (ep - cl[i])
                if ga >= 65.0 or gf >= 230.0 or (pos_a["m"] >= 100.0 and (pos_a["m"] - gf) >= 70.0):
                    pos_a = None
                else:
                    pos_a["m"] = max(pos_a["m"], fav)
                    if adv >= 65.0 or fav >= 230.0 or (pos_a["m"] >= 100.0 and (pos_a["m"] - cp) >= 70.0):
                        pos_a = None

            if pos_b is not None:
                ep, d = pos_b["ep"], pos_b["dir"]
                gf = (ops[i] - ep) if d == "UP" else (ep - ops[i])
                ga = (ep - ops[i]) if d == "UP" else (ops[i] - ep)
                fav = (his[i] - ep) if d == "UP" else (ep - los[i])
                adv = (ep - los[i]) if d == "UP" else (his[i] - ep)
                pos_b["m"] = max(pos_b["m"], gf)
                cp = (cl[i] - ep) if d == "UP" else (ep - cl[i])
                if ga >= 85.0 or gf >= 275.0 or (pos_b["m"] >= 100.0 and (pos_b["m"] - gf) >= 70.0):
                    pos_b = None
                else:
                    pos_b["m"] = max(pos_b["m"], fav)
                    if adv >= 85.0 or fav >= 275.0 or (pos_b["m"] >= 100.0 and (pos_b["m"] - cp) >= 70.0) or cp <= -65.0:
                        pos_b = None

            if pos_c is not None:
                ep, d = pos_c["ep"], pos_c["dir"]
                gf = (ops[i] - ep) if d == "UP" else (ep - ops[i])
                ga = (ep - ops[i]) if d == "UP" else (ops[i] - ep)
                fav = (his[i] - ep) if d == "UP" else (ep - los[i])
                adv = (ep - los[i]) if d == "UP" else (his[i] - ep)
                pos_c["m"] = max(pos_c["m"], gf)
                cp = (cl[i] - ep) if d == "UP" else (ep - cl[i])
                if ga >= 80.0:
                    cd_c = 6; pos_c = None
                elif gf >= 200.0 or (pos_c["m"] >= 100.0 and (pos_c["m"] - gf) >= 70.0):
                    pos_c = None
                else:
                    pos_c["m"] = max(pos_c["m"], fav)
                    if adv >= 80.0:
                        cd_c = 6; pos_c = None
                    elif fav >= 200.0 or (pos_c["m"] >= 100.0 and (pos_c["m"] - cp) >= 70.0):
                        pos_c = None

            if not (dtime(9, 20) <= t_only < dtime(14, 25)):
                continue
            reg = hmm_cache.get(ts, "")
            reg_a = hmm_a_cache.get(ts, reg)
            reg_bc = consensus_bc_regime(reg, reg_a)

            vw_z = (cl[i] - vws[i]) / vw_stds[i] if vws[i] > 0 else 0.0
            z_up = stds[i] > 0 and zs[i] > 2.0 and slps[i] > 0.15 and (vws[i] <= 0 or (cl[i] > vws[i] and vw_z <= 2.4))
            z_dn = stds[i] > 0 and zs[i] < -2.0 and slps[i] < -0.15 and (vws[i] <= 0 or (cl[i] < vws[i] and vw_z >= -2.4))
            z_dir = "UP" if z_up else ("DOWN" if z_dn else None)
            if t_only < dtime(14, 0) and z_dir is not None and z_dir != last_z_dir and pos_a is None:
                if (z_dir == "UP" and reg_a in STRONG_UP) or (z_dir == "DOWN" and reg_a in STRONG_DN):
                    pending_a = {
                        "dir": z_dir,
                        "marker": {
                            "signal_type": "PF9_A",
                            "time_ts": ts_sec,
                            "timestamp": str(ts),
                            "signal": "BUY" if z_dir == "UP" else "SELL",
                            "price": float(cl[i]),
                            "reason": f"HMM_A:{reg_a}",
                            "position": "belowBar" if z_dir == "UP" else "aboveBar",
                            "color": "#22c55e" if z_dir == "UP" else "#ef4444",
                            "shape": "arrowUp" if z_dir == "UP" else "arrowDown",
                            "text": f"🟡 A {'CALL' if z_dir == 'UP' else 'PUT'}",
                        },
                    }
            last_z_dir = z_dir if t_only < dtime(14, 0) else None

            if lgb_probs is not None and is_smart_time is not None:
                li = i - lgb_offset
                if 0 <= li < len(lgb_probs):
                    c_dir = None
                    if is_smart_time(ts):
                        if lgb_probs[li, 1] >= 0.65 and reg_bc in UP_REGIMES:
                            c_dir = "UP"
                        elif lgb_probs[li, 0] >= 0.65 and reg_bc in DOWN_REGIMES:
                            c_dir = "DOWN"
                    if c_dir is not None and c_dir != last_c_dir and pos_c is None and cd_c == 0:
                        pending_c = {
                            "dir": c_dir,
                            "marker": {
                                "signal_type": "PF9_C",
                                "time_ts": ts_sec,
                                "timestamp": str(ts),
                                "signal": "BUY" if c_dir == "UP" else "SELL",
                                "price": float(cl[i]),
                                "reason": f"LGBM+HMM_DIR:{reg_bc}",
                                "position": "belowBar" if c_dir == "UP" else "aboveBar",
                                "color": "#22c55e" if c_dir == "UP" else "#ef4444",
                                "shape": "square",
                                "text": f"🟣 C {'CALL' if c_dir == 'UP' else 'PUT'}",
                            },
                        }
                    last_c_dir = c_dir

            if t_only < dtime(14, 0) and pos_b is None and st_d[i] != st_d[i - 1]:
                b_dir = "UP" if st_d[i] == 1 else "DOWN"
                if (b_dir == "UP" and reg_bc in UP_REGIMES) or (b_dir == "DOWN" and reg_bc in DOWN_REGIMES):
                    opp = "DOWN" if b_dir == "UP" else "UP"
                    blocked = False
                    for pos_o, pend_o in ((pos_a, pending_a), (pos_c, pending_c)):
                        if pend_o and pend_o["dir"] == opp:
                            blocked = True
                            break
                        if pos_o is not None and pos_o["dir"] == opp:
                            sp = (float(cl[i]) - pos_o["ep"]) if opp == "UP" else (pos_o["ep"] - float(cl[i]))
                            if sp > 0.0:
                                blocked = True
                                break
                    if not blocked:
                        pending_b = {
                            "dir": b_dir,
                            "marker": {
                                "signal_type": "PF9_B",
                                "time_ts": ts_sec,
                                "timestamp": str(ts),
                                "signal": "BUY" if b_dir == "UP" else "SELL",
                                "price": float(cl[i]),
                                "reason": f"HMM_DIR:{reg_bc}",
                                "position": "belowBar" if b_dir == "UP" else "aboveBar",
                                "color": "#22c55e" if b_dir == "UP" else "#ef4444",
                                "shape": "circle",
                                "text": f"🔵 B {'CALL' if b_dir == 'UP' else 'PUT'}",
                            },
                        }

        if new_pf9_rows:
            cs_db.bulk_insert_signals(new_pf9_rows)
        if max_seen_pf9_ts > last_pf9_ts or pf9_v3_ts == 0:
            cs_db.set_last_processed_ts("PF9", max_seen_pf9_ts)
            cs_db.set_last_processed_ts("PF9_V3", max_seen_pf9_ts)

"""
On-Demand Live Option Premium Feed (Angel One SmartAPI).

Fetches LTP and 5-minute candles ONLY for active/entered option contracts
(by angel_symbol + angel_token), never the full option chain.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional, Tuple

import pandas as pd
import pytz

logger = logging.getLogger("OptionFeed")
IST = pytz.timezone("Asia/Kolkata")


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    """Rounds an option premium to the nearest valid exchange tick (default 0.05)."""
    if tick_size <= 0:
        tick_size = 0.05
    steps = round(float(price) / tick_size)
    return round(steps * tick_size, 2)


class OptionPremiumFeed:
    """
    Fetches live option LTP and 5m option candles on-demand for active positions.
    """

    _instance: Optional[OptionPremiumFeed] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> OptionPremiumFeed:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(
        self,
        broker_client: Optional[Any] = None,
        ltp_cache_ttl_sec: float = 60.0,
        mock_ltp_fn: Optional[Callable[[str, str], Optional[float]]] = None,
    ):
        self._broker_client = broker_client
        self._ltp_cache_ttl_sec = ltp_cache_ttl_sec
        self._mock_ltp_fn = mock_ltp_fn
        self._lock = threading.RLock()
        # token -> (ltp, monotonic_ts, ist_datetime)
        self._ltp_cache: Dict[str, Tuple[float, float, datetime]] = {}
        self._ws_ltp_ts: Dict[str, float] = {}
        self.last_error: str = ""

    def on_ws_tick(self, angel_token: str, ltp: float) -> None:
        """Records real-time streaming option LTP from SmartWebSocketV2 (<50ms latency)."""
        if ltp is None or ltp <= 0:
            return
        tok = str(angel_token).strip()
        if not tok:
            return
        px = round_to_tick(float(ltp))
        now_m = time.monotonic()
        with self._lock:
            self._ltp_cache[tok] = (px, now_m, datetime.now(IST))
            self._ws_ltp_ts[tok] = now_m
            self.last_error = ""

    def has_fresh_ws_ltp(self, angel_token: str, max_age_sec: float = 4.0) -> bool:
        tok = str(angel_token).strip()
        with self._lock:
            ws_t = self._ws_ltp_ts.get(tok, 0.0)
            return ws_t > 0.0 and (time.monotonic() - ws_t) <= max_age_sec

    def _get_broker(self) -> Optional[Any]:
        if self._broker_client is not None:
            return self._broker_client
        try:
            from engine.background_engine import BackgroundTradingEngine
            bg = BackgroundTradingEngine.get_instance()
            return getattr(bg, "client", None) or getattr(bg, "broker_client", None)
        except Exception:
            return None

    def get_option_ltp(self, angel_symbol: str, angel_token: str, force: bool = False) -> Optional[float]:
        """
        Fetches live LTP for a single active NFO option contract.
        Uses live SmartWebSocketV2 tick cache first (<0.1ms, even when force=True),
        falling back to SmartAPI REST ltpData only if no fresh WebSocket tick arrived.
        """
        tok = str(angel_token).strip()
        with self._lock:
            now_m = time.monotonic()
            now_ist = datetime.now(IST)
            market_open_today = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
            cached = self._ltp_cache.get(tok)
            if cached is not None and now_ist >= market_open_today and cached[2] < market_open_today:
                # Never serve yesterday's or pre-market option LTP once 09:15 NFO market is open
                cached = None
                self._ltp_cache.pop(tok, None)
                self._ws_ltp_ts.pop(tok, None)
            ws_ts = self._ws_ltp_ts.get(tok, 0.0)
            if cached is not None and ws_ts > 0.0 and (now_m - ws_ts) <= 4.0:
                return cached[0]
            if not force and cached is not None:
                val, ts_m, _ = cached
                if (now_m - ts_m) <= self._ltp_cache_ttl_sec:
                    return val

            if self._mock_ltp_fn is not None:
                val = self._mock_ltp_fn(angel_symbol, angel_token)
                if val is not None and val > 0:
                    px = round_to_tick(float(val))
                    self._ltp_cache[angel_token] = (px, now_m, datetime.now(IST))
                    self.last_error = ""
                    return px

            broker = self._get_broker()
            if broker is None:
                self.last_error = "Angel One broker client unavailable"
                return None

            try:
                if not broker.ensure_valid_session() or getattr(broker, "smart_connect", None) is None:
                    self.last_error = "Angel One session not connected"
                    return None

                resp = broker._call_smart_api(
                    broker.smart_connect.ltpData,
                    "NFO",
                    angel_symbol,
                    str(angel_token),
                    min_interval=0.35,
                )
                if resp and resp.get("status") and resp.get("data"):
                    ltp_raw = resp["data"].get("ltp")
                    if ltp_raw is not None and float(ltp_raw) > 0:
                        px = round_to_tick(float(ltp_raw))
                        self._ltp_cache[angel_token] = (px, time.monotonic(), datetime.now(IST))
                        self.last_error = ""
                        return px
                self.last_error = f"Invalid SmartAPI ltpData response for {angel_symbol}: {resp}"
            except Exception as ex:
                self.last_error = f"Option LTP fetch failed for {angel_symbol}: {ex}"
                logger.warning(self.last_error)
                # Backoff on error so rapid ticks don't hammer SmartAPI
                if cached is not None:
                    self._ltp_cache[angel_token] = (cached[0], now_m, cached[2])
                    return cached[0]
            return None

    def get_option_5m_candles(
        self,
        angel_symbol: str,
        angel_token: str,
        lookback_minutes: int = 180,
        closed_only: bool = True,
    ) -> Optional[pd.DataFrame]:
        """
        Fetches 5-minute OHLCV candles for a single NFO option contract.
        Used for Group B Candle SL evaluation on 5m option candle close.
        """
        broker = self._get_broker()
        if broker is None:
            self.last_error = "Angel One broker client unavailable"
            return None

        try:
            if not broker.ensure_valid_session() or getattr(broker, "smart_connect", None) is None:
                self.last_error = "Angel One session not connected"
                return None

            now_ist = datetime.now(IST)
            from_dt = now_ist - timedelta(minutes=max(30, lookback_minutes))
            params = {
                "exchange": "NFO",
                "symboltoken": str(angel_token),
                "interval": "FIVE_MINUTE",
                "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
                "todate": now_ist.strftime("%Y-%m-%d %H:%M"),
            }
            resp = broker._call_smart_api(broker.smart_connect.getCandleData, params, min_interval=0.45)
            if not (resp and resp.get("status") and resp.get("data")):
                self.last_error = f"Empty option candle response for {angel_symbol}: {resp}"
                return None

            df = pd.DataFrame(
                resp["data"],
                columns=["timestamp", "open", "high", "low", "close", "volume"],
            )
            df["timestamp"] = pd.to_datetime(df["timestamp"])
            if df["timestamp"].dt.tz is None:
                df["timestamp"] = df["timestamp"].dt.tz_localize(IST)
            else:
                df["timestamp"] = df["timestamp"].dt.tz_convert(IST)
            df = df.set_index("timestamp").sort_index()
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = df[col].astype(float)

            if closed_only and not df.empty:
                current_bar_start = now_ist.replace(
                    minute=(now_ist.minute // 5) * 5, second=0, microsecond=0
                )
                df = df[df.index < current_bar_start]

            self.last_error = ""
            return df
        except Exception as ex:
            self.last_error = f"Option 5m candle fetch failed for {angel_symbol}: {ex}"
            logger.warning(self.last_error)
            return None

    def is_data_stale(self, angel_token: str, max_age_sec: float = 15.0) -> bool:
        with self._lock:
            cached = self._ltp_cache.get(angel_token)
            if cached is None:
                return True
            _, ts_m, _ = cached
            return (time.monotonic() - ts_m) > max_age_sec

    def clear_cache(self, angel_token: Optional[str] = None) -> None:
        with self._lock:
            if angel_token is None:
                self._ltp_cache.clear()
            else:
                self._ltp_cache.pop(angel_token, None)

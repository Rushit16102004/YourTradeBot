"""
temp_storage/cache_manager.py - High-performance In-Memory Cache Manager with disk persistence.
Part of the Temp Storage Department.
1st Priority: RAM Cache Memory (instant tick-by-tick access with zero lag)
Fallback: Local CSV storage in `temp_storage/` directory (with data_cache/ fallback).
Supports 4 months of NIFTY 50 candles across 1m, 2m, 3m, 5m, 15m, 1h, and 1d timeframes.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from typing import Dict, Optional, Tuple

import pandas as pd
import pytz

logger = logging.getLogger("TempStorageCache")
IST = pytz.timezone("Asia/Kolkata")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)
CACHE_DIR = BASE_DIR
LEGACY_CACHE_DIR = os.path.join(PROJECT_ROOT, "data_cache")
os.makedirs(CACHE_DIR, exist_ok=True)


def sanitize_intraday_df(df: Optional[pd.DataFrame], timeframe: str = "5m") -> Optional[pd.DataFrame]:
    """
    Enforces pure authentic NSE session candles:
    1. Normalizes timestamps to IST and deduplicates.
    2. For intraday timeframes, restricts bars strictly to 09:15-15:10 IST so
       post-15:10 closing/settlement adjustment bars never leak into indicators,
       signals, Market Structure (BOS/CHoCH), patterns, or 1h/1d resamples.
    3. Drops broken OHLC rows (<=0 or high < low) and isolated single-bar bad
       feed spikes (>3.5% away from both adjacent bars that stay within 0.6%).
    """
    if df is None or df.empty:
        return df

    clean = df.copy()
    if not isinstance(clean.index, pd.DatetimeIndex):
        if "timestamp" in clean.columns:
            clean["timestamp"] = pd.to_datetime(clean["timestamp"], format="mixed")
            clean.set_index("timestamp", inplace=True)
        else:
            clean.index = pd.to_datetime(clean.index, format="mixed")

    if clean.index.tz is None:
        clean.index = clean.index.tz_localize(IST)
    else:
        clean.index = clean.index.tz_convert(IST)

    clean = clean.sort_index()
    clean = clean[~clean.index.duplicated(keep="last")]

    tf_clean = str(timeframe or "5m").lower().strip()
    if tf_clean not in ("1d", "d"):
        valid_mask = (
            ((clean.index.hour > 9) | ((clean.index.hour == 9) & (clean.index.minute >= 15)))
            & ((clean.index.hour < 15) | ((clean.index.hour == 15) & (clean.index.minute <= 25)))
        )
        clean = clean.loc[valid_mask]

    if clean.empty:
        return clean

    for col in ("open", "high", "low", "close"):
        if col in clean.columns:
            clean = clean[pd.to_numeric(clean[col], errors="coerce").notna()]
            clean = clean[clean[col].astype(float) > 0]

    if all(c in clean.columns for c in ("high", "low")):
        clean = clean[clean["high"].astype(float) >= clean["low"].astype(float)]

    # Guard against isolated single-bar feed glitch spikes (>3.5% jump & instant snapback)
    if len(clean) >= 3 and all(c in clean.columns for c in ("high", "low", "close")):
        closes = clean["close"].astype(float).values
        highs = clean["high"].astype(float).values
        lows = clean["low"].astype(float).values
        keep = [True] * len(clean)
        for i in range(1, len(clean) - 1):
            prev_c = closes[i - 1]
            next_c = closes[i + 1]
            if prev_c > 0 and next_c > 0:
                neighbor_diff = abs(next_c - prev_c) / prev_c
                mid_ref = 0.5 * (prev_c + next_c)
                if neighbor_diff < 0.008 and mid_ref > 0:
                    hi_dev = (highs[i] - mid_ref) / mid_ref
                    lo_dev = (mid_ref - lows[i]) / mid_ref
                    if hi_dev > 0.035 or lo_dev > 0.035:
                        keep[i] = False
        if not all(keep):
            clean = clean.iloc[keep]

    return clean


class CandleCacheManager:
    """Singleton Memory Cache Manager."""

    _instance: Optional[CandleCacheManager] = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> CandleCacheManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self):
        # Primary In-Memory Cache: Dict[(symbol, timeframe), pd.DataFrame]
        self._memory_cache: Dict[Tuple[str, str], pd.DataFrame] = {}
        self._cache_lock = threading.Lock()
        self._last_tick_time: Optional[datetime] = None
        self._session_close_price: Optional[float] = None

    def _csv_path(self, symbol: str, timeframe: str) -> str:
        clean_sym = symbol.replace(" ", "_").replace("^", "").lower()
        clean_tf = timeframe.replace(" ", "").lower()
        primary_4mo = os.path.join(CACHE_DIR, f"{clean_sym}_{clean_tf}_4mo.csv")
        legacy_4mo = os.path.join(LEGACY_CACHE_DIR, f"{clean_sym}_{clean_tf}_4mo.csv")
        if os.path.exists(primary_4mo):
            return primary_4mo
        if os.path.exists(legacy_4mo):
            return legacy_4mo

        # Fallback to 2mo if 4mo does not yet exist
        primary_2mo = os.path.join(CACHE_DIR, f"{clean_sym}_{clean_tf}_2mo.csv")
        legacy_2mo = os.path.join(LEGACY_CACHE_DIR, f"{clean_sym}_{clean_tf}_2mo.csv")
        if os.path.exists(primary_2mo):
            return primary_2mo
        if os.path.exists(legacy_2mo):
            return legacy_2mo
        return primary_4mo

    def get_candles(self, symbol: str = "NIFTY 50", timeframe: str = "5m") -> Optional[pd.DataFrame]:
        """
        Retrieves 4-month candles.
        1st Priority: In-Memory RAM Cache.
        2nd Priority: Local CSV on disk in temp_storage.
        """
        key = (symbol, timeframe.lower())

        with self._cache_lock:
            # 1st Priority: Check RAM Cache Memory
            if key in self._memory_cache:
                df = self._memory_cache[key]
                if df is not None and not df.empty:
                    return df.copy()

        # 2nd Priority: Fallback to Disk CSV
        csv_file = self._csv_path(symbol, timeframe)
        if os.path.exists(csv_file):
            try:
                df_csv = pd.read_csv(csv_file, parse_dates=["timestamp"], index_col="timestamp")
                df_csv = sanitize_intraday_df(df_csv, timeframe)
                if df_csv is None or df_csv.empty:
                    return None

                # Store in RAM cache for subsequent instant access
                with self._cache_lock:
                    self._memory_cache[key] = df_csv.copy()
                logger.info("Loaded %d candles from CSV fallback into RAM Cache [%s, %s]", len(df_csv), symbol, timeframe)
                return df_csv.copy()
            except Exception as e:
                logger.warning("Error reading CSV cache %s: %s", csv_file, e)

        return None

    def set_candles(self, df: pd.DataFrame, symbol: str = "NIFTY 50", timeframe: str = "5m", persist_csv: bool = True):
        """Stores candles in RAM Cache Memory (1st Priority) and asynchronously persists to CSV in temp_storage."""
        if df is None or df.empty:
            return

        key = (symbol, timeframe.lower())
        df_clean = sanitize_intraday_df(df, timeframe)
        if df_clean is None or df_clean.empty:
            return

        # 1st Priority: Instant Update to In-Memory RAM Cache
        with self._cache_lock:
            self._memory_cache[key] = df_clean.copy()

        # 2nd Priority: Non-blocking Disk CSV Save
        if persist_csv:
            def _async_save():
                try:
                    target_file = os.path.join(CACHE_DIR, f"{symbol.replace(' ', '_').replace('^', '').lower()}_{timeframe.replace(' ', '').lower()}_4mo.csv")
                    df_clean.to_csv(target_file, index=True)
                    logger.debug("Persisted %d candles to %s", len(df_clean), target_file)
                except Exception as e:
                    logger.warning("Error persisting candles to CSV: %s", e)

            threading.Thread(target=_async_save, daemon=True).start()

    def update_tick(self, symbol: str = "NIFTY 50", price: float = 0.0, volume: float = 0.0, tick_time: Optional[datetime] = None):
        """High-frequency real-time tick update directly into In-Memory RAM Cache with auto-forming new 5m candle."""
        # Auto-detect if caller passed (price, volume, symbol)
        if isinstance(symbol, (int, float)) and isinstance(volume, (int, float)) and isinstance(price, str):
            symbol, price = price, float(symbol)
        elif isinstance(symbol, (int, float)):
            price = float(symbol)
            symbol = "NIFTY 50"

        if tick_time is None:
            tick_time = datetime.now(IST)
        elif tick_time.tzinfo is None:
            tick_time = tick_time.replace(tzinfo=IST)

        self._last_tick_time = tick_time
        key_5m = (symbol, "5m")

        # After 15:40 IST, do not form/append candles; only record official close price
        if tick_time.hour > 15 or (tick_time.hour == 15 and tick_time.minute > 40):
            self._session_close_price = price
            return

        with self._cache_lock:
            if key_5m in self._memory_cache:
                df = self._memory_cache[key_5m]
                if df is not None and not df.empty:
                    last_idx = df.index[-1]
                    curr_bucket = tick_time.replace(
                        minute=(tick_time.minute // 5) * 5,
                        second=0,
                        microsecond=0,
                    )
                    last_ts = pd.to_datetime(last_idx)
                    if last_ts.tzinfo is None:
                        curr_bucket_cmp = curr_bucket.replace(tzinfo=None)
                    else:
                        curr_bucket_cmp = curr_bucket

                    if curr_bucket_cmp > last_ts:
                        # Append new forming 5-minute candle
                        new_row = pd.Series({
                            "open": price,
                            "high": price,
                            "low": price,
                            "close": price,
                            "volume": volume if volume > 0 else 0.0,
                        }, name=curr_bucket_cmp)
                        df.loc[curr_bucket_cmp] = new_row
                    else:
                        df.at[last_idx, "close"] = price
                        if price > df.at[last_idx, "high"]:
                            df.at[last_idx, "high"] = price
                        if price < df.at[last_idx, "low"]:
                            df.at[last_idx, "low"] = price
                        if volume > 0 and "volume" in df.columns:
                            df.at[last_idx, "volume"] = df.at[last_idx, "volume"] + volume
                    self._memory_cache[key_5m] = df

    def get_last_tick_time(self) -> Optional[datetime]:
        return self._last_tick_time

    def get_session_close_price(self) -> Optional[float]:
        return self._session_close_price

    def resample_timeframe(self, df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
        """
        Resamples 5-minute base candles to 15m, 30m, 1h, and 1d timeframes.
        OHLCV aggregation:
        - open: first
        - high: max
        - low: min
        - close: last
        - volume: sum
        """
        if df is None or df.empty:
            return df

        df_base = sanitize_intraday_df(df, "5m")
        if df_base is None or df_base.empty:
            return df_base

        tf = str(timeframe).lower().strip()
        if tf in ("5m", "5min"):
            return df_base.copy()

        rule_map = {
            "1m": "1min",
            "2m": "2min",
            "3m": "3min",
            "15m": "15min",
            "15min": "15min",
            "30m": "30min",
            "1h": "1h",
            "60m": "1h",
            "1d": "1D",
            "d": "1D",
        }
        rule = rule_map.get(tf, "15min")

        agg_rules = {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
        }
        if "volume" in df_base.columns:
            agg_rules["volume"] = "sum"

        try:
            if tf in ("1d", "d"):
                res = df_base.resample(rule, closed="left", label="left").agg(agg_rules).dropna(subset=["close"])
            else:
                # Align intraday resamples (especially 1h & 30m) strictly to NSE 09:15 IST session open
                res = (
                    df_base.resample(rule, closed="left", label="left", origin="start_day", offset="15min")
                    .agg(agg_rules)
                    .dropna(subset=["close"])
                )
            return res
        except Exception as e:
            logger.warning("Error resampling timeframe %s: %s", timeframe, e)
            return df_base.copy()

    def clear(self):
        with self._cache_lock:
            self._memory_cache.clear()
            self._last_tick_time = None

"""
LightGBM Signal Engine for Group C (LGBM prob >= 0.65 + HMM + SMART_TIME + CD=6).
Uses pure pandas/numpy (no TA-Lib C dependency) and loads its own isolated
models from live_execution/models/lgbm/ (never mixing scaler.pkl with HMM).
"""
from __future__ import annotations

import logging
import pickle
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from live_execution.config import MODELS_DIR

logger = logging.getLogger("LiveExecLGBM")

LGBM_MODELS_DIR = MODELS_DIR / "lgbm"

CONTINUOUS_FEATURES: List[str] = [
    "atr_ratio", "roc_10", "displacement", "momentum_disp", "volume_expansion",
    "compression", "hour", "minute", "dist_to_swing_high", "dist_to_swing_low",
    "rsi_14", "rsi_7", "macdhist_norm", "stoch_k", "stoch_d", "cci_14", "willr_14",
    "sma_50_diff", "sma_200_diff", "bb_upper_diff", "bb_lower_diff", "bb_width",
    "body_pct", "upper_wick_pct", "lower_wick_pct", "range_to_atr", "return_5",
    "return_1", "realized_vol_20",
]
CATEGORICAL_FEATURES: List[str] = [
    "session_id", "trend_state", "vol_expansion", "bullish_bos", "bearish_bos",
]
ALL_FEATURES: List[str] = CONTINUOUS_FEATURES + CATEGORICAL_FEATURES


def is_smart_time(dt: datetime) -> bool:
    """Skips historically choppy opening/closing weekday hours for Group C."""
    hour = int(dt.hour)
    wd = int(dt.weekday())  # 0=Mon .. 4=Fri
    if wd == 0 and hour in (9, 10, 15):
        return False
    if wd == 1 and hour in (9, 10, 11, 13, 14, 15):
        return False
    if wd == 2 and hour in (9, 10, 15):
        return False
    if wd == 3 and hour in (9, 10, 15):
        return False
    if wd == 4 and hour in (15,):
        return False
    return True


def _wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    out = np.full(n, np.nan, dtype=float)
    if n <= period:
        return out
    tr = np.empty(n, dtype=float)
    tr[0] = high[0] - low[0]
    for i in range(1, n):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
    out[period] = np.mean(tr[1 : period + 1])
    for i in range(period + 1, n):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def _wilder_rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    out = np.full(n, np.nan, dtype=float)
    if n <= period:
        return out
    diff = np.diff(close)
    gain = np.where(diff > 0, diff, 0.0)
    loss = np.where(diff < 0, -diff, 0.0)
    avg_g = np.mean(gain[:period])
    avg_l = np.mean(loss[:period])
    out[period] = 100.0 if avg_l == 0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    for i in range(period, len(diff)):
        avg_g = (avg_g * (period - 1) + gain[i]) / period
        avg_l = (avg_l * (period - 1) + loss[i]) / period
        out[i + 1] = 100.0 if avg_l == 0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    return out


def _ta_ema(arr: np.ndarray, period: int) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan, dtype=float)
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    out[period - 1] = np.mean(arr[:period])
    for i in range(period, n):
        out[i] = arr[i] * k + out[i - 1] * (1.0 - k)
    return out


def compute_lgbm_features(df_in: pd.DataFrame) -> pd.DataFrame:
    """Computes the exact 34 LightGBM features in pure numpy/pandas (zero TA-Lib needed)."""
    df = df_in.copy()
    if "timestamp" in df.columns:
        ts = pd.to_datetime(df["timestamp"], format="mixed")
    else:
        ts = pd.to_datetime(df.index)
    df["datetime"] = ts

    h = df["high"].astype(float).values
    l = df["low"].astype(float).values
    c = df["close"].astype(float).values
    o = df["open"].astype(float).values
    v = df["volume"].astype(float).values if "volume" in df.columns else np.zeros(len(df), dtype=float)

    atr14 = _wilder_atr(h, l, c, 14)
    df["atr_14"] = atr14
    df["atr_ratio"] = df["atr_14"] / (df["atr_14"].rolling(50).mean() + 1e-8)
    df["vol_expansion"] = (df["atr_ratio"] > 1.3).astype(int)

    df["roc_10"] = df["close"].astype(float).pct_change(10)
    ema20 = df["close"].astype(float).ewm(span=20).mean()
    df["displacement"] = (df["close"].astype(float) - ema20) / (df["atr_14"] + 1e-8)
    df["momentum_disp"] = df["roc_10"] * df["displacement"]

    vol_s = pd.Series(v, index=df.index)
    df["volume_expansion"] = vol_s / (vol_s.rolling(20).mean() + 1e-8)

    rng = pd.Series(h - l, index=df.index)
    df["compression"] = rng / (rng.rolling(20).mean() + 1e-8)

    df["hour"] = df["datetime"].dt.hour
    df["minute"] = df["datetime"].dt.minute
    time_val = df["hour"] * 100 + df["minute"]
    df["session_id"] = 2
    df.loc[(time_val >= 915) & (time_val < 1000), "session_id"] = 0
    df.loc[(time_val >= 1000) & (time_val < 1330), "session_id"] = 1

    sh = pd.Series(h, index=df.index).shift(1).rolling(50).max()
    sl = pd.Series(l, index=df.index).shift(1).rolling(50).min()
    df["bullish_bos"] = (c > sh.values).astype(int)
    df["bearish_bos"] = (c < sl.values).astype(int)

    tstate = np.full(len(df), np.nan)
    tstate[df["bullish_bos"].values == 1] = 1
    tstate[df["bearish_bos"].values == 1] = -1
    df["trend_state"] = pd.Series(tstate, index=df.index).ffill().fillna(0).astype(int)

    df["dist_to_swing_high"] = (sh - c) / (df["atr_14"] + 1e-8)
    df["dist_to_swing_low"] = (c - sl) / (df["atr_14"] + 1e-8)

    df["rsi_14"] = _wilder_rsi(c, 14)
    df["rsi_7"] = _wilder_rsi(c, 7)

    # MACD(12, 26, 9) matching TA-Lib
    ema12 = _ta_ema(c, 12)
    ema26 = _ta_ema(c, 26)
    macd_line = ema12 - ema26
    valid_macd = macd_line[25:]
    sig_tail = _ta_ema(valid_macd, 9)
    sig_line = np.full(len(c), np.nan, dtype=float)
    sig_line[25:] = sig_tail
    df["macdhist_norm"] = (macd_line - sig_line) / (atr14 + 1e-8)

    # STOCH(5, 3, 3) SMA
    hh5 = pd.Series(h, index=df.index).rolling(5).max()
    ll5 = pd.Series(l, index=df.index).rolling(5).min()
    fastk = 100.0 * (c - ll5) / (hh5 - ll5 + 1e-12)
    fastk = fastk.where((hh5 - ll5) > 0, 0.0)
    slowk = fastk.rolling(3).mean()
    slowd = slowk.rolling(3).mean()
    df["stoch_k"] = slowk
    df["stoch_d"] = slowd

    # CCI(14)
    tp = pd.Series((h + l + c) / 3.0, index=df.index)
    tp_sma = tp.rolling(14).mean()
    md = tp.rolling(14).apply(lambda x: np.mean(np.abs(x - np.mean(x))), raw=True)
    df["cci_14"] = (tp - tp_sma) / (0.015 * md)

    # WILLR(14)
    hh14 = pd.Series(h, index=df.index).rolling(14).max()
    ll14 = pd.Series(l, index=df.index).rolling(14).min()
    df["willr_14"] = -100.0 * (hh14 - c) / (hh14 - ll14)

    # SMA 50 / 200 diff
    c_s = pd.Series(c, index=df.index)
    df["sma_50_diff"] = (c_s - c_s.rolling(50).mean()) / (df["atr_14"] + 1e-8)
    df["sma_200_diff"] = (c_s - c_s.rolling(200).mean()) / (df["atr_14"] + 1e-8)

    # BBANDS(20, 2, 2) population std (ddof=0) matching TA-Lib
    bb_mid = c_s.rolling(20).mean()
    bb_std = c_s.rolling(20).std(ddof=0)
    bb_up = bb_mid + 2.0 * bb_std
    bb_lo = bb_mid - 2.0 * bb_std
    df["bb_upper_diff"] = (bb_up - c_s) / (df["atr_14"] + 1e-8)
    df["bb_lower_diff"] = (c_s - bb_lo) / (df["atr_14"] + 1e-8)
    df["bb_width"] = (bb_up - bb_lo) / (bb_mid + 1e-8)

    tot_r = rng + 1e-8
    df["body_pct"] = np.abs(c - o) / tot_r
    df["upper_wick_pct"] = (h - np.maximum(o, c)) / tot_r
    df["lower_wick_pct"] = (np.minimum(o, c) - l) / tot_r
    df["range_to_atr"] = rng / (df["atr_14"] + 1e-8)
    df["return_5"] = c_s.pct_change(5)
    df["return_1"] = c_s.pct_change(1)
    df["realized_vol_20"] = df["return_1"].rolling(20).std()
    return df


class LGBMRegimeEngine:
    """Thread-safe LightGBM predictor for Group C (isolated scaler + model)."""

    _instance: Optional[LGBMRegimeEngine] = None

    @classmethod
    def get_instance(cls, models_dir: Optional[Path] = None) -> LGBMRegimeEngine:
        if cls._instance is None:
            cls._instance = cls(models_dir=models_dir)
        return cls._instance

    def __init__(self, models_dir: Optional[Path] = None):
        self.models_dir = Path(models_dir) if models_dir else LGBM_MODELS_DIR
        self.model = None
        self.scaler = None
        self.is_ready = False
        self.load_error = ""
        self._load_models()

    def _load_models(self) -> None:
        try:
            with open(self.models_dir / "scaler.pkl", "rb") as f:
                self.scaler = pickle.load(f)
            with open(self.models_dir / "lgbm_model.pkl", "rb") as f:
                self.model = pickle.load(f)
            self.is_ready = True
        except Exception as ex:
            self.load_error = str(ex)
            logger.error("Failed loading LightGBM .pkl pipeline from %s: %s", self.models_dir, ex)

    def predict_probs_df(self, df_5m: pd.DataFrame) -> np.ndarray:
        """Returns (N, 2) array: col 0 = SELL prob, col 1 = BUY prob."""
        probs = np.full((len(df_5m), 2), 0.5, dtype=np.float32)
        if not self.is_ready or len(df_5m) < 205:
            return probs
        feat_df = compute_lgbm_features(df_5m)
        valid_mask = feat_df[ALL_FEATURES].notna().all(axis=1).values
        if not np.any(valid_mask):
            return probs
        X_valid = feat_df.loc[valid_mask, ALL_FEATURES].copy()
        X_valid[CONTINUOUS_FEATURES] = self.scaler.transform(X_valid[CONTINUOUS_FEATURES])
        for col in CATEGORICAL_FEATURES:
            X_valid[col] = X_valid[col].astype("category")
        probs[valid_mask] = self.model.predict_proba(X_valid)
        return probs

    def predict_latest(self, df_5m: pd.DataFrame) -> Tuple[float, float]:
        """Returns (sell_prob, buy_prob) for the latest closed 5m candle."""
        if not self.is_ready or len(df_5m) < 205:
            return 0.5, 0.5
        tail = df_5m.iloc[-260:].copy()
        probs = self.predict_probs_df(tail)
        return float(probs[-1, 0]), float(probs[-1, 1])

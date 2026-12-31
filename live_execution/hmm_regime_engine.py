"""
HMM 7-State Regime Engine for live_execution.
Uses the exact 15 features, 30-min resampling, StandardScaler, RandomForestClassifier,
and causal GaussianHMM Viterbi decoding (window_size=100) from hmmmodel_pklfile/HMM_model.py.
Zero future leakage; never rewrites old signals.
"""
from __future__ import annotations

import logging
import pickle
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

from live_execution.config import MODELS_DIR
from live_execution.db import LiveExecDB

logger = logging.getLogger("LiveExecHMM")
IST = pytz.timezone("Asia/Kolkata")

REGIME_NAMES: Dict[int, str] = {
    0: "Compression",
    1: "Expansion Up",
    2: "Expansion Down",
    3: "Markup",
    4: "Markdown",
    5: "Distribution Up",
    6: "Distribution Down",
}

UP_REGIMES = {"Expansion Up", "Markup", "Distribution Up"}
DOWN_REGIMES = {"Expansion Down", "Markdown", "Distribution Down"}
RESET_REGIMES = {"Compression"}


def consensus_bc_regime(reg_old: str, reg_new: str) -> str:
    """Return consensus regime when Old HMM and New Group A HMM agree on UP or DOWN direction; else ''."""
    if reg_old in UP_REGIMES and reg_new in UP_REGIMES:
        return reg_new
    if reg_old in DOWN_REGIMES and reg_new in DOWN_REGIMES:
        return reg_new
    return ""


def consensus_bc_regime_map(rm_old: Dict[Any, str], rm_new: Dict[Any, str]) -> Dict[Any, str]:
    """Build consensus regime map for Group B & C where Old and New HMM agree on direction."""
    return {
        ts: c
        for ts, r_o in rm_old.items()
        if (c := consensus_bc_regime(r_o, rm_new.get(ts, "")))
    }

FEATURE_COLS = [
    "natr_30_norm",
    "er_30",
    "momentum_30",
    "hurst",
    "bb_width_norm",
    "adx_norm",
    "structure_bias",
    "structure_slope",
    "bos_signal",
    "structure_shift",
    "vwap_dist_norm",
    "rsi_14_norm",
    "def_adx_val",
    "def_bb_diff",
    "def_vwap_diff",
]


# ---------------------------------------------------------------------
# Exact Feature Functions Matching hmmmodel_pklfile/HMM_model.py
# ---------------------------------------------------------------------
def bb_width_feature(df: pd.DataFrame, length: int = 14, mult: float = 2.2):
    close = df["close"]
    basis = close.ewm(span=length, adjust=False).mean()
    std = close.rolling(length).std()
    upper = basis + mult * std
    lower = basis - mult * std
    bb_width = (upper - lower) / basis
    bb_width_norm = bb_width / bb_width.rolling(length).mean()
    return bb_width, bb_width_norm


def market_structure_shift(df: pd.DataFrame, ema_len: int = 20, slope_window: int = 5, swing_window: int = 10, eps: float = 1e-6):
    close = df["close"]
    high = df["high"]
    low = df["low"]
    ema = close.ewm(span=ema_len, adjust=False).mean()
    structure_pos = (close - ema) / (ema + eps)
    ema_slope = ema.diff(slope_window)
    swing_high = high.rolling(swing_window).max()
    swing_low = low.rolling(swing_window).min()

    bos_up = close > swing_high.shift(1)
    bos_down = close < swing_low.shift(1)
    bos_signal = bos_up.astype(int) - bos_down.astype(int)
    shift_strength = structure_pos * ema_slope

    def zscore(x):
        return (x - x.rolling(ema_len).mean()) / (x.rolling(ema_len).std() + eps)

    return pd.DataFrame(
        {
            "structure_bias": zscore(structure_pos),
            "structure_slope": zscore(ema_slope),
            "bos_signal": bos_signal,
            "structure_shift": zscore(shift_strength),
        },
        index=df.index,
    )


def hurst_feature_opt(series: pd.Series, window: int = 100, min_lag: int = 2, max_lag: int = 20, eps: float = 1e-6):
    n_samples = len(series)
    lags = np.arange(min_lag, max_lag)
    x = np.log(lags)
    x_mean = np.mean(x)
    weights = (x - x_mean) / np.sum((x - x_mean) ** 2)

    log_tau = np.zeros((n_samples, len(lags)))
    shifted_series = series.shift(1)

    for k, lag in enumerate(lags):
        diff = shifted_series.diff(lag)
        N = window - lag
        std_ddof_1 = diff.rolling(N).std()
        std_ddof_0 = std_ddof_1 * np.sqrt((N - 1) / N)
        log_tau[:, k] = 0.5 * np.log(std_ddof_0.values + 1e-8)

    hurst_vals = np.dot(log_tau, weights)
    hurst_series = pd.Series(hurst_vals, index=series.index)
    hurst_smooth = hurst_series.rolling(10).mean()

    def zscore(x_s):
        return (x_s - x_s.rolling(window).mean()) / (x_s.rolling(window).std() + eps)

    return pd.DataFrame(
        {
            "hurst": zscore(hurst_smooth),
            "hurst_raw": hurst_smooth,
            "hurst_regime": hurst_smooth - 0.5,
        },
        index=series.index,
    )


def resample_to_30min(df: pd.DataFrame) -> pd.DataFrame:
    df_30 = pd.DataFrame()
    df_30["open"] = df["open"].resample("30min", label="right", closed="left").first()
    df_30["high"] = df["high"].resample("30min", label="right", closed="left").max()
    df_30["low"] = df["low"].resample("30min", label="right", closed="left").min()
    df_30["close"] = df["close"].resample("30min", label="right", closed="left").last()
    df_30["volume"] = df["volume"].resample("30min", label="right", closed="left").sum()
    return df_30.dropna()


def momentum_30min_feature(df: pd.DataFrame, mom_window: int = 10, smooth_window: int = 5, eps: float = 1e-6):
    df_30 = resample_to_30min(df)
    close_30 = df_30["close"]
    returns_30 = np.log(close_30 / close_30.shift(1))
    momentum_30 = returns_30.rolling(mom_window).mean()
    momentum_smooth = momentum_30.rolling(smooth_window).mean()

    def zscore(x):
        return (x - x.rolling(mom_window).mean()) / (x.rolling(mom_window).std() + eps)

    momentum_norm = zscore(momentum_smooth)
    momentum_5 = momentum_norm.reindex(df.index, method="ffill")
    return pd.DataFrame(
        {"momentum_30": momentum_5, "momentum_change_30": momentum_5.diff()},
        index=df.index,
    )


def efficiency_ratio_30min(df: pd.DataFrame, er_window: int = 14, smooth_window: int = 5, eps: float = 1e-6):
    df_30 = resample_to_30min(df)
    close_30 = df_30["close"]
    change = (close_30 - close_30.shift(er_window)).abs()
    volatility = close_30.diff().abs().rolling(er_window).sum()
    er = change / (volatility + eps)
    er_smooth = er.rolling(smooth_window).mean()

    def zscore(x):
        return (x - x.rolling(er_window).mean()) / (x.rolling(er_window).std() + eps)

    er_norm = zscore(er_smooth)
    er_5 = er_norm.reindex(df.index, method="ffill")
    return pd.DataFrame({"er_30": er_5, "er_change_30": er_5.diff()}, index=df.index)


def normalized_atr_30min_feature(df: pd.DataFrame, atr_len: int = 14, eps: float = 1e-6):
    df_30 = resample_to_30min(df)
    pc = df_30["close"].shift(1)
    tr = pd.concat(
        [
            df_30["high"] - df_30["low"],
            (df_30["high"] - pc).abs(),
            (df_30["low"] - pc).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / atr_len, min_periods=atr_len, adjust=False).mean()
    natr = atr / (df_30["close"] + eps)

    def zscore(x):
        return (x - x.rolling(atr_len).mean()) / (x.rolling(atr_len).std() + eps)

    return zscore(natr).reindex(df.index, method="ffill")


def adx_feature(df: pd.DataFrame, length: int = 14, eps: float = 1e-6):
    close = df["close"]
    high = df["high"]
    low = df["low"]

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    pc = close.shift(1)
    tr = pd.concat([high - low, (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1)

    tr_smoothed = tr.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    plus_dm_smoothed = pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    minus_dm_smoothed = pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()

    plus_di = 100.0 * plus_dm_smoothed / (tr_smoothed + eps)
    minus_di = 100.0 * minus_dm_smoothed / (tr_smoothed + eps)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di + eps)
    adx = dx.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()

    def zscore(x):
        return (x - x.rolling(length).mean()) / (x.rolling(length).std() + eps)

    return adx, zscore(adx)


def vwap_distance_feature(df: pd.DataFrame, eps: float = 1e-6):
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    tp_vol = typical_price * df["volume"]
    dates = df.index.date
    cum_tp_vol = tp_vol.groupby(dates).cumsum()
    cum_vol = df["volume"].groupby(dates).cumsum()
    vwap = cum_tp_vol / (cum_vol + eps)
    vwap_dist = (df["close"] - vwap) / (vwap + eps)

    window = 20
    return (vwap_dist - vwap_dist.rolling(window).mean()) / (vwap_dist.rolling(window).std() + eps)


def calculate_rsi_norm(df: pd.DataFrame, period: int = 14) -> pd.Series:
    delta = df["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, adjust=False).mean()
    avg_loss = loss.ewm(com=period - 1, adjust=False).mean()
    rs = avg_gain / (avg_loss + 1e-8)
    rsi = 100 - (100 / (1 + rs))
    return (rsi - rsi.rolling(200).mean()) / (rsi.rolling(200).std() + 1e-8)


def compute_hmm_features(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Computes the exact 15 scaled-ready features from closed 5m OHLCV candles."""
    df = df_5m.copy()
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    if "volume" not in df.columns:
        df["volume"] = 0.0

    out = pd.DataFrame(index=df.index)
    out["natr_30_norm"] = normalized_atr_30min_feature(df)
    er_df = efficiency_ratio_30min(df)
    out["er_30"] = er_df["er_30"]
    mom_df = momentum_30min_feature(df)
    out["momentum_30"] = mom_df["momentum_30"]
    hurst_df = hurst_feature_opt(df["close"])
    out["hurst"] = hurst_df["hurst"]
    _, out["bb_width_norm"] = bb_width_feature(df)
    adx_val, out["adx_norm"] = adx_feature(df)
    mss_df = market_structure_shift(df)
    for c in ("structure_bias", "structure_slope", "bos_signal", "structure_shift"):
        out[c] = mss_df[c]
    out["vwap_dist_norm"] = vwap_distance_feature(df)
    out["rsi_14_norm"] = calculate_rsi_norm(df)

    # Defining features matching get_heuristic_labels() + rolling(200) zscore
    close = df["close"]
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    tp_vol = typical_price * df["volume"]
    dates = df.index.date
    vwap = tp_vol.groupby(dates).cumsum() / (df["volume"].groupby(dates).cumsum() + 1e-6)
    basis = close.rolling(20).mean()
    std = close.rolling(20).std()
    bb_width = 4.0 * std / (basis + 1e-6)
    bb_width_mean = bb_width.rolling(20).mean()

    def z200(x):
        return (x - x.rolling(200).mean()) / (x.rolling(200).std() + 1e-8)

    out["def_adx_val"] = z200(adx_val)
    out["def_bb_diff"] = z200(bb_width - bb_width_mean)
    out["def_vwap_diff"] = z200(close - vwap)
    out["close"] = close.astype(float)
    return out


SR_EARLY_COLS = FEATURE_COLS + [
    "dist_pdh", "dist_pdl", "dist_pdc",
    "dist_res_s", "dist_sup_s", "dist_res_m", "dist_sup_m",
    "sr_box_width", "sr_box_pos",
    "upper_wick_atr", "lower_wick_atr", "wick_at_res", "wick_at_sup",
    "roc_1_atr", "roc_2_atr", "mom_accel",
    "ema8_dist_atr", "ema8_slope_atr", "ema20_slope3_atr",
    "vol_squeeze", "rsi_5_norm",
]


def compute_group_a_features(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Compute the 36 strictly causal features (15 F0 + 21 S&R / fast-turning) for Group A."""
    df = df_5m.copy()
    if not isinstance(df.index, pd.DatetimeIndex):
        ts_col = "timestamp" if "timestamp" in df.columns else df.columns[0]
        df.index = pd.to_datetime(df[ts_col], format="mixed")
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    out = compute_hmm_features(df)

    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    open_ = df["open"].astype(float)
    dates = df.index.date

    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr14 = tr.rolling(14).mean()
    atr5 = tr.rolling(5).mean()
    atr20 = tr.rolling(20).mean()

    daily = pd.DataFrame({"high": high, "low": low, "close": close, "date": dates}).groupby("date").agg(
        dh=("high", "max"), dl=("low", "min"), dc=("close", "last")
    )
    pdh = pd.Series(dates, index=df.index).map(daily["dh"].shift(1))
    pdl = pd.Series(dates, index=df.index).map(daily["dl"].shift(1))
    pdc = pd.Series(dates, index=df.index).map(daily["dc"].shift(1))

    out["dist_pdh"] = (pdh - close) / (atr14 + 1e-9)
    out["dist_pdl"] = (close - pdl) / (atr14 + 1e-9)
    out["dist_pdc"] = (close - pdc) / (atr14 + 1e-9)

    res_short = pd.Series(np.where(high.shift(2) == high.rolling(5).max(), high.shift(2), np.nan), index=df.index).ffill()
    sup_short = pd.Series(np.where(low.shift(2) == low.rolling(5).min(), low.shift(2), np.nan), index=df.index).ffill()
    res_med = pd.Series(np.where(high.shift(5) == high.rolling(11).max(), high.shift(5), np.nan), index=df.index).ffill()
    sup_med = pd.Series(np.where(low.shift(5) == low.rolling(11).min(), low.shift(5), np.nan), index=df.index).ffill()

    out["dist_res_s"] = (res_short - close) / (atr14 + 1e-9)
    out["dist_sup_s"] = (close - sup_short) / (atr14 + 1e-9)
    out["dist_res_m"] = (res_med - close) / (atr14 + 1e-9)
    out["dist_sup_m"] = (close - sup_med) / (atr14 + 1e-9)
    out["sr_box_width"] = (res_med - sup_med) / (atr14 + 1e-9)
    out["sr_box_pos"] = (close - sup_med) / (res_med - sup_med + 1e-9)

    upper_wick = (high - np.maximum(open_, close)) / (atr14 + 1e-9)
    lower_wick = (np.minimum(open_, close) - low) / (atr14 + 1e-9)
    out["upper_wick_atr"] = upper_wick
    out["lower_wick_atr"] = lower_wick
    out["wick_at_res"] = upper_wick * np.exp(-np.abs(out["dist_res_s"]).clip(0, 5))
    out["wick_at_sup"] = lower_wick * np.exp(-np.abs(out["dist_sup_s"]).clip(0, 5))

    ema8 = close.ewm(span=8, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    out["roc_1_atr"] = (close - close.shift(1)) / (atr14 + 1e-9)
    out["roc_2_atr"] = (close - close.shift(2)) / (atr14 + 1e-9)
    out["mom_accel"] = out["roc_2_atr"] - out["roc_2_atr"].shift(2)
    out["ema8_dist_atr"] = (close - ema8) / (atr14 + 1e-9)
    out["ema8_slope_atr"] = (ema8 - ema8.shift(3)) / (atr14 + 1e-9)
    out["ema20_slope3_atr"] = (ema20 - ema20.shift(3)) / (atr14 + 1e-9)
    out["vol_squeeze"] = atr5 / (atr20 + 1e-9)

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 5, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 5, adjust=False).mean()
    rsi5 = 100 - (100 / (1 + gain / (loss + 1e-9)))
    out["rsi_5_norm"] = (rsi5 - 50.0) / 50.0
    return out


class HMMRegimeEngine:
    """
    Singleton causal HMM Regime detector using scaler.pkl, rf_model.pkl, and hmm_model.pkl.
    Evaluates ONLY closed 5m candles with rolling window_size=100 (zero future leakage).
    """

    _instance: Optional[HMMRegimeEngine] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> HMMRegimeEngine:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, models_dir: Optional[Path] = None, db: Optional[LiveExecDB] = None):
        self.models_dir = Path(models_dir) if models_dir else MODELS_DIR
        self.db = db or LiveExecDB.get_instance()
        self._lock = threading.RLock()

        self.scaler = None
        self.rf_model = None
        self.hmm_model = None
        self.is_loaded: bool = False
        self.is_healthy: bool = False
        self.last_error: str = ""
        self.last_regime: Optional[Dict[str, Any]] = None
        self._recent_24h: Deque[Dict[str, Any]] = deque(maxlen=120)
        self._last_alert_ts: float = 0.0

        self._load_models()
        self._hydrate_24h_from_db()

    def _load_models(self) -> None:
        try:
            with open(self.models_dir / "scaler.pkl", "rb") as f:
                self.scaler = pickle.load(f)
            with open(self.models_dir / "rf_model.pkl", "rb") as f:
                self.rf_model = pickle.load(f)
            with open(self.models_dir / "hmm_model.pkl", "rb") as f:
                self.hmm_model = pickle.load(f)
            self.is_loaded = True
            self.is_healthy = True
            self.last_error = ""
            logger.info("Loaded HMM pipeline (scaler.pkl, rf_model.pkl, hmm_model.pkl) from %s", self.models_dir)
        except Exception as ex:
            self.is_loaded = False
            self.is_healthy = False
            self.last_error = f"Model load failed: {ex}"
            logger.error("Failed loading HMM .pkl pipeline: %s", ex)

    def _hydrate_24h_from_db(self) -> None:
        try:
            rows = self.db.get_hmm_regimes_24h()
            self._recent_24h.clear()
            for r in rows:
                self._recent_24h.append(r)
            if rows:
                self.last_regime = rows[0]
        except Exception as ex:
            logger.debug("Hydrate 24h HMM regimes note: %s", ex)

    def _notify_failure(self, msg: str) -> None:
        now_m = time.monotonic()
        if (now_m - self._last_alert_ts) < 300.0:
            return
        self._last_alert_ts = now_m
        try:
            from config import TelegramConfig
            from engine.telegram_notifier import TelegramNotifier

            tg = TelegramConfig()
            if tg.enabled and tg.bot_token and tg.chat_id:
                TelegramNotifier(tg.bot_token, tg.chat_id, True).send_message(
                    f"⚠️ *HMM Regime Engine Alert*\n{msg}\nNew Group A entries are blocked until resolved."
                )
        except Exception:
            pass

    @staticmethod
    def regime_direction(label: str) -> str:
        if label in UP_REGIMES:
            return "UP"
        if label in DOWN_REGIMES:
            return "DOWN"
        return "SIDEWAYS"

    def can_enter_group_a(self) -> Tuple[bool, str]:
        with self._lock:
            if not self.is_loaded:
                return False, f"HMM model not loaded: {self.last_error}"
            if not self.is_healthy:
                return False, f"HMM unhealthy: {self.last_error}"
            if self.last_regime is None:
                return False, "HMM not warmed up yet (no closed regime signal)"
            return True, ""

    @staticmethod
    def _filter_strictly_closed_bars(df: pd.DataFrame, now_ist: Optional[datetime] = None) -> pd.DataFrame:
        """Drops any currently forming 5m candle (>= current open 5m bucket in IST)."""
        if df is None or df.empty:
            return df
        ref_now = now_ist or datetime.now(IST)
        if ref_now.tzinfo is None:
            ref_now = IST.localize(ref_now)
        else:
            ref_now = ref_now.astimezone(IST)
        curr_open_bucket = ref_now.replace(minute=(ref_now.minute // 5) * 5, second=0, microsecond=0)
        idx = pd.to_datetime(df.index)
        if idx.tz is None:
            cmp_bucket = curr_open_bucket.replace(tzinfo=None)
        else:
            cmp_bucket = curr_open_bucket
        return df.loc[idx < cmp_bucket]

    def warmup(
        self,
        df_5m_closed: pd.DataFrame,
        max_backfill_bars: int = 75,
        now_ist: Optional[datetime] = None,
    ) -> int:
        """
        Warms up on historical closed 5m candles (needs >= 360 bars for 200-bar zscore + 100 Viterbi window).
        Causally decodes up to last `max_backfill_bars` without overwriting existing DB records.
        """
        with self._lock:
            if not self.is_loaded:
                self._load_models()
                if not self.is_loaded:
                    self._notify_failure(self.last_error)
                    return 0

            df_5m_closed = self._filter_strictly_closed_bars(df_5m_closed, now_ist=now_ist)
            if df_5m_closed is None or len(df_5m_closed) < 340:
                self.is_healthy = False
                self.last_error = f"Insufficient warm-up candles ({0 if df_5m_closed is None else len(df_5m_closed)} < 340)"
                self._notify_failure(self.last_error)
                return 0

            try:
                # Use last ~550 bars for accurate 30m & 200-bar rolling warmup
                df_slice = df_5m_closed.iloc[-min(len(df_5m_closed), 650):].copy()
                feat_df = compute_hmm_features(df_slice)
                clean = feat_df.dropna(subset=FEATURE_COLS).copy()
                if len(clean) < 100:
                    self.is_healthy = False
                    self.last_error = f"Insufficient NaN-free HMM rows ({len(clean)} < 100)"
                    self._notify_failure(self.last_error)
                    return 0

                X_scaled = self.scaler.transform(clean[FEATURE_COLS].values)
                P = self.rf_model.predict_proba(X_scaled)

                start_i = max(99, len(P) - max_backfill_bars)
                added = 0
                for idx_pos in range(start_i, len(P)):
                    ts_val = clean.index[idx_pos]
                    ts_str = pd.to_datetime(ts_val).strftime("%Y-%m-%d %H:%M:%S")
                    P_win = P[idx_pos - 99 : idx_pos + 1]
                    state_id = int(self.hmm_model.predict(P_win)[-1])
                    label = REGIME_NAMES.get(state_id, f"State_{state_id}")
                    conf = round(float(np.max(P[idx_pos])) * 100.0, 2)
                    c_close = round(float(clean["close"].iloc[idx_pos]), 2)

                    if self.db.save_hmm_regime(ts_str, c_close, state_id, label, conf):
                        added += 1
                    self.last_regime = {
                        "timestamp": ts_str,
                        "candle_close": c_close,
                        "regime_id": state_id,
                        "regime_label": label,
                        "direction": self.regime_direction(label),
                        "confidence": conf,
                    }

                self._hydrate_24h_from_db()
                self.is_healthy = True
                self.last_error = ""
                return added
            except Exception as ex:
                self.is_healthy = False
                self.last_error = f"HMM warmup error: {ex}"
                logger.error("HMM warmup error: %s", ex, exc_info=True)
                self._notify_failure(self.last_error)
                return 0

    def evaluate_closed_candle(
        self,
        df_5m_up_to_closed: pd.DataFrame,
        switch_status: str = "OFF",
        now_ist: Optional[datetime] = None,
        log_signal: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Causally predicts the regime for ONLY the last closed candle in `df_5m_up_to_closed`.
        Strictly excludes any unclosed forming candle (>= current 5m bucket).
        Stores in hmm_regimes (INSERT OR IGNORE) and logs to signals_log if new.
        """
        with self._lock:
            if not self.is_loaded:
                self._load_models()
                if not self.is_loaded:
                    self._notify_failure(self.last_error)
                    return None

            df_5m_up_to_closed = self._filter_strictly_closed_bars(df_5m_up_to_closed, now_ist=now_ist)
            if df_5m_up_to_closed is None or len(df_5m_up_to_closed) < 340:
                self.is_healthy = False
                self.last_error = f"Insufficient closed candles for HMM ({0 if df_5m_up_to_closed is None else len(df_5m_up_to_closed)} < 340)"
                self._notify_failure(self.last_error)
                return None

            try:
                df_slice = df_5m_up_to_closed.iloc[-min(len(df_5m_up_to_closed), 550):].copy()
                feat_df = compute_hmm_features(df_slice)
                clean = feat_df.dropna(subset=FEATURE_COLS).copy()
                if len(clean) < 100:
                    self.is_healthy = False
                    self.last_error = f"Insufficient valid feature rows ({len(clean)} < 100)"
                    self._notify_failure(self.last_error)
                    return None

                # Ensure the very last candle itself didn't fail feature calculation
                if clean.index[-1] != df_slice.index[-1]:
                    self.is_healthy = False
                    self.last_error = "Latest closed candle produced NaN HMM features"
                    self._notify_failure(self.last_error)
                    return None

                X_scaled = self.scaler.transform(clean[FEATURE_COLS].iloc[-100:].values)
                P_win = self.rf_model.predict_proba(X_scaled)
                state_id = int(self.hmm_model.predict(P_win)[-1])
                label = REGIME_NAMES.get(state_id, f"State_{state_id}")
                conf = round(float(np.max(P_win[-1])) * 100.0, 2)

                ts_dt = pd.to_datetime(clean.index[-1])
                ts_str = ts_dt.strftime("%Y-%m-%d %H:%M:%S")
                c_close = round(float(clean["close"].iloc[-1]), 2)

                is_new = self.db.save_hmm_regime(ts_str, c_close, state_id, label, conf)
                rec = {
                    "timestamp": ts_str,
                    "candle_close": c_close,
                    "regime_id": state_id,
                    "regime_label": label,
                    "direction": self.regime_direction(label),
                    "confidence": conf,
                }
                self.last_regime = rec
                if is_new:
                    self._hydrate_24h_from_db()
                    if log_signal:
                        self.db.log_signal(
                            {
                                "date": ts_dt.strftime("%Y-%m-%d"),
                                "time": ts_dt.strftime("%H:%M:%S"),
                                "source": "HMM",
                                "direction_or_regime": label,
                                "nifty_price": c_close,
                                "switch_status": switch_status,
                                "action": "recorded",
                                "reason": f"7-state HMM regime (id={state_id}, conf={conf:.1f}%)",
                                "linked_trade_id": "",
                            }
                        )

                self.is_healthy = True
                self.last_error = ""
                return rec
            except Exception as ex:
                self.is_healthy = False
                self.last_error = f"HMM prediction failed: {ex}"
                logger.error("HMM closed candle error: %s", ex, exc_info=True)
                self._notify_failure(self.last_error)
                return None

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            can_enter, block_reason = self.can_enter_group_a()
            cur = dict(self.last_regime) if self.last_regime else None
            if cur and "direction" not in cur:
                cur["direction"] = self.regime_direction(cur.get("regime_label", ""))
            hist = []
            for r in list(self._recent_24h)[:40]:
                item = dict(r)
                item["direction"] = self.regime_direction(item.get("regime_label", ""))
                hist.append(item)
            return {
                "is_loaded": self.is_loaded,
                "is_healthy": self.is_healthy,
                "last_error": self.last_error,
                "group_a_allowed": can_enter,
                "group_a_block_reason": block_reason,
                "current_regime": cur,
                "recent_24h": hist,
            }


class GroupAHMMRegimeEngine:
    """
    Singleton causal Group A Regime detector: L_lead5_c25 | RF [EMA 0.50].
    Uses 36 causal S&R + fast-turning features and EMA(0.50) over 7 RF probabilities.
    Zero future leakage; shares predict_series_map() with backtests for 100% parity.
    """

    _instance: Optional[GroupAHMMRegimeEngine] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> GroupAHMMRegimeEngine:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, models_dir: Optional[Path] = None, db: Optional[LiveExecDB] = None, ema_alpha: float = 0.50):
        self.models_dir = Path(models_dir) if models_dir else (MODELS_DIR / "group_a")
        self.db = db or LiveExecDB.get_instance()
        self.ema_alpha = float(ema_alpha)
        self._lock = threading.RLock()

        self.scaler = None
        self.rf_model = None
        self.is_loaded: bool = False
        self.is_healthy: bool = False
        self.last_error: str = ""
        self.last_regime: Optional[Dict[str, Any]] = None
        self._ema_probs: Optional[np.ndarray] = None
        self._last_eval_ts: Optional[pd.Timestamp] = None
        self._recent_map: Dict[str, str] = {}
        self._recent_conf_map: Dict[str, float] = {}
        self._load_models()

    def _load_models(self) -> None:
        try:
            with open(self.models_dir / "scaler_a.pkl", "rb") as f:
                self.scaler = pickle.load(f)
            with open(self.models_dir / "rf_model_a.pkl", "rb") as f:
                self.rf_model = pickle.load(f)
            self.is_loaded = True
            self.is_healthy = True
            self.last_error = ""
            logger.info("Loaded Group A HMM pipeline (scaler_a.pkl, rf_model_a.pkl) from %s", self.models_dir)
        except Exception as ex:
            self.is_loaded = False
            self.is_healthy = False
            self.last_error = f"Group A model load failed: {ex}"
            logger.error("Failed loading Group A .pkl pipeline: %s", ex)

    def can_enter_group_a(self) -> Tuple[bool, str]:
        with self._lock:
            if not self.is_loaded:
                return False, f"Group A model not loaded ({self.last_error})"
            if not self.is_healthy:
                return False, f"Group A model unhealthy ({self.last_error})"
            if self.last_regime is None:
                return False, "Group A model warming up (no closed candle evaluated yet)"
            return True, ""

    def predict_series_map(self, df_5m: pd.DataFrame) -> Dict[pd.Timestamp, str]:
        """Vectorized strictly causal EMA(0.50) predictions for backtests and chart sync."""
        if not self.is_loaded or df_5m is None or df_5m.empty:
            return {}
        feat = compute_group_a_features(df_5m)
        clean = feat.dropna(subset=SR_EARLY_COLS)
        if clean.empty:
            return {}
        probs = self.rf_model.predict_proba(self.scaler.transform(clean[SR_EARLY_COLS].values))
        a = self.ema_alpha
        ema_p = probs[0].copy()
        reg_map: Dict[pd.Timestamp, str] = {}
        for i, ts_val in enumerate(clean.index):
            if i > 0:
                ema_p = a * probs[i] + (1.0 - a) * ema_p
            st_id = int(np.argmax(ema_p))
            reg_map[ts_val] = REGIME_NAMES.get(st_id, f"State_{st_id}")
        return reg_map

    def warmup(self, df_5m_closed: pd.DataFrame, now_ist: Optional[datetime] = None) -> int:
        """Warm up EMA(0.50) state over >=340 closed 5m bars (up to 650 bars)."""
        with self._lock:
            if not self.is_loaded:
                self._load_models()
                if not self.is_loaded:
                    return 0
            df_c = HMMRegimeEngine._filter_strictly_closed_bars(df_5m_closed, now_ist=now_ist)
            if df_c is None or len(df_c) < 340:
                self.is_healthy = False
                self.last_error = f"Insufficient Group A warm-up candles ({0 if df_c is None else len(df_c)} < 340)"
                return 0
            try:
                df_slice = df_c.iloc[-min(len(df_c), 650):].copy()
                clean = compute_group_a_features(df_slice).dropna(subset=SR_EARLY_COLS)
                if clean.empty:
                    self.is_healthy = False
                    self.last_error = "Group A warmup produced no NaN-free rows"
                    return 0
                probs = self.rf_model.predict_proba(self.scaler.transform(clean[SR_EARLY_COLS].values))
                a = self.ema_alpha
                ema_p = probs[0].copy()
                ts0 = pd.to_datetime(clean.index[0]).strftime("%Y-%m-%d %H:%M:%S")
                st0 = int(np.argmax(ema_p))
                self._recent_map[ts0] = REGIME_NAMES.get(st0, "")
                self._recent_conf_map[ts0] = round(float(ema_p[st0]) * 100.0, 2)
                for i in range(1, len(probs)):
                    ema_p = a * probs[i] + (1.0 - a) * ema_p
                    ts_k = pd.to_datetime(clean.index[i]).strftime("%Y-%m-%d %H:%M:%S")
                    st_k = int(np.argmax(ema_p))
                    self._recent_map[ts_k] = REGIME_NAMES.get(st_k, "")
                    self._recent_conf_map[ts_k] = round(float(ema_p[st_k]) * 100.0, 2)
                if len(self._recent_map) > 300:
                    for k_old in list(self._recent_map.keys())[:-300]:
                        self._recent_map.pop(k_old, None)
                        self._recent_conf_map.pop(k_old, None)
                self._ema_probs = ema_p
                self._last_eval_ts = pd.to_datetime(clean.index[-1])
                st_id = int(np.argmax(ema_p))
                label = REGIME_NAMES.get(st_id, f"State_{st_id}")
                conf = round(float(ema_p[st_id]) * 100.0, 2)
                self.last_regime = {
                    "timestamp": self._last_eval_ts.strftime("%Y-%m-%d %H:%M:%S"),
                    "candle_close": round(float(clean["close"].iloc[-1]), 2),
                    "regime_id": st_id,
                    "regime_label": label,
                    "direction": HMMRegimeEngine.regime_direction(label),
                    "confidence": conf,
                }
                self.is_healthy = True
                self.last_error = ""
                return len(clean)
            except Exception as ex:
                self.is_healthy = False
                self.last_error = f"Group A warmup error: {ex}"
                logger.error("Group A warmup error: %s", ex, exc_info=True)
                return 0

    def evaluate_closed_candle(
        self,
        df_5m_up_to_closed: pd.DataFrame,
        switch_status: str = "OFF",
        now_ist: Optional[datetime] = None,
        log_signal: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Causally evaluate the latest closed 5m candle for Group A."""
        with self._lock:
            if not self.is_loaded:
                self._load_models()
                if not self.is_loaded:
                    return None
            df_c = HMMRegimeEngine._filter_strictly_closed_bars(df_5m_up_to_closed, now_ist=now_ist)
            if df_c is None or len(df_c) < 340:
                self.is_healthy = False
                self.last_error = f"Insufficient Group A candles ({0 if df_c is None else len(df_c)} < 340)"
                return None
            if self._ema_probs is None or self._last_eval_ts is None:
                self.warmup(df_c, now_ist=now_ist)
                return self.last_regime
            try:
                df_slice = df_c.iloc[-min(len(df_c), 450):].copy()
                clean = compute_group_a_features(df_slice).dropna(subset=SR_EARLY_COLS)
                if clean.empty or clean.index[-1] != df_slice.index[-1]:
                    self.is_healthy = False
                    self.last_error = "Latest closed candle produced NaN Group A features"
                    return None
                ts_dt = pd.to_datetime(clean.index[-1])
                if self._last_eval_ts is not None and ts_dt <= self._last_eval_ts:
                    self.is_healthy = True
                    return self.last_regime
                p_raw = self.rf_model.predict_proba(self.scaler.transform(clean[SR_EARLY_COLS].iloc[-1:].values))[0]
                a = self.ema_alpha
                self._ema_probs = a * p_raw + (1.0 - a) * self._ema_probs
                self._last_eval_ts = ts_dt
                st_id = int(np.argmax(self._ema_probs))
                label = REGIME_NAMES.get(st_id, f"State_{st_id}")
                ts_key = ts_dt.strftime("%Y-%m-%d %H:%M:%S")
                conf = round(float(self._ema_probs[st_id]) * 100.0, 2)
                self._recent_map[ts_key] = label
                self._recent_conf_map[ts_key] = conf
                if len(self._recent_map) > 300:
                    for k_old in list(self._recent_map.keys())[:-300]:
                        self._recent_map.pop(k_old, None)
                        self._recent_conf_map.pop(k_old, None)
                c_close = round(float(clean["close"].iloc[-1]), 2)
                rec = {
                    "timestamp": ts_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "candle_close": c_close,
                    "regime_id": st_id,
                    "regime_label": label,
                    "direction": HMMRegimeEngine.regime_direction(label),
                    "confidence": conf,
                }
                self.last_regime = rec
                if log_signal:
                    self.db.log_signal(
                        {
                            "date": ts_dt.strftime("%Y-%m-%d"),
                            "time": ts_dt.strftime("%H:%M:%S"),
                            "source": "HMM_A",
                            "direction_or_regime": label,
                            "nifty_price": c_close,
                            "switch_status": switch_status,
                            "action": "recorded",
                            "reason": f"Group A Lead5_c25 RF EMA0.50 (id={st_id}, conf={conf:.1f}%)",
                            "linked_trade_id": "",
                        }
                    )
                self.is_healthy = True
                self.last_error = ""
                return rec
            except Exception as ex:
                self.is_healthy = False
                self.last_error = f"Group A prediction failed: {ex}"
                logger.error("Group A closed candle error: %s", ex, exc_info=True)
                return None

    def get_recent_regime_map(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._recent_map)

    def get_recent_conf_map(self) -> Dict[str, float]:
        with self._lock:
            return dict(self._recent_conf_map)

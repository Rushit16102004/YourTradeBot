"""Group A Regime Model Trainer: L_lead5_c25 | RF [EMA 0.50]

Strictly causal 36 features (15 base F0 + 21 S&R / fast-turning features),
trained on 2020-01-01 .. 2024-09-20, zero lookahead.
Saves scaler_a.pkl, rf_model_a.pkl, meta_a.json.
"""
from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score
from sklearn.preprocessing import StandardScaler

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import HMM_model as base_hmm  # noqa: E402

REGIME_NAMES = {
    0: "Compression",
    1: "Expansion Up",
    2: "Expansion Down",
    3: "Markup",
    4: "Markdown",
    5: "Distribution Up",
    6: "Distribution Down",
}

F0_COLS = [
    "natr_30_norm", "er_30", "momentum_30", "hurst",
    "bb_width_norm", "adx_norm", "structure_bias",
    "structure_slope", "bos_signal", "structure_shift",
    "vwap_dist_norm", "rsi_14_norm",
    "def_adx_val", "def_bb_diff", "def_vwap_diff",
]

SR_EARLY_COLS = F0_COLS + [
    "dist_pdh", "dist_pdl", "dist_pdc",
    "dist_res_s", "dist_sup_s", "dist_res_m", "dist_sup_m",
    "sr_box_width", "sr_box_pos",
    "upper_wick_atr", "lower_wick_atr", "wick_at_res", "wick_at_sup",
    "roc_1_atr", "roc_2_atr", "mom_accel",
    "ema8_dist_atr", "ema8_slope_atr", "ema20_slope3_atr",
    "vol_squeeze", "rsi_5_norm",
]

EMA_ALPHA = 0.50
TRAIN_START = "2020-01-01"
TRAIN_END = "2024-09-20"


def compute_group_a_features(df_raw: pd.DataFrame) -> pd.DataFrame:
    """Compute the 36 strictly causal features (F0 + S&R + fast-turning) on closed 5m bars."""
    df = df_raw.copy()
    ts_col = "timestamp" if "timestamp" in df.columns else df.columns[0]
    df["timestamp"] = pd.to_datetime(df[ts_col], format="mixed")
    if df["timestamp"].dt.tz is not None:
        df["timestamp"] = df["timestamp"].dt.tz_localize(None)
    df = df.sort_values("timestamp").drop_duplicates("timestamp")
    df = df.set_index("timestamp", drop=False)
    df["date"] = df["timestamp"].dt.date

    df["natr_30_norm"] = base_hmm.normalized_atr_30min_feature(df)
    df = df.join(base_hmm.efficiency_ratio_30min(df))
    df = df.join(base_hmm.momentum_30min_feature(df))
    hurst_df = base_hmm.hurst_feature_opt(df["close"])
    df = df.join(hurst_df["hurst"])
    _, df["bb_width_norm"] = base_hmm.bb_width_feature(df)
    _, df["adx_norm"] = base_hmm.adx_feature(df)
    df = df.join(base_hmm.market_structure_shift(df))
    df["vwap_dist_norm"] = base_hmm.vwap_distance_feature(df)

    _, bb_width, bb_width_mean, adx_val, vwap = base_hmm.get_heuristic_labels(df)

    def zscore(x: pd.Series) -> pd.Series:
        return (x - x.rolling(200).mean()) / (x.rolling(200).std() + 1e-8)

    df["def_adx_val"] = zscore(adx_val)
    df["def_bb_diff"] = zscore(bb_width - bb_width_mean)
    df["def_vwap_diff"] = zscore(df["close"] - vwap)
    df["rsi_14_norm"] = base_hmm.calculate_rsi(df)

    high, low, close, open_ = df["high"], df["low"], df["close"], df["open"]
    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr14 = tr.rolling(14).mean()
    atr5 = tr.rolling(5).mean()
    atr20 = tr.rolling(20).mean()

    daily = df.groupby("date").agg(dh=("high", "max"), dl=("low", "min"), dc=("close", "last"))
    df["pdh"] = df["date"].map(daily["dh"].shift(1))
    df["pdl"] = df["date"].map(daily["dl"].shift(1))
    df["pdc"] = df["date"].map(daily["dc"].shift(1))

    df["dist_pdh"] = (df["pdh"] - close) / (atr14 + 1e-9)
    df["dist_pdl"] = (close - df["pdl"]) / (atr14 + 1e-9)
    df["dist_pdc"] = (close - df["pdc"]) / (atr14 + 1e-9)

    res_short = pd.Series(np.where(high.shift(2) == high.rolling(5).max(), high.shift(2), np.nan), index=df.index).ffill()
    sup_short = pd.Series(np.where(low.shift(2) == low.rolling(5).min(), low.shift(2), np.nan), index=df.index).ffill()
    res_med = pd.Series(np.where(high.shift(5) == high.rolling(11).max(), high.shift(5), np.nan), index=df.index).ffill()
    sup_med = pd.Series(np.where(low.shift(5) == low.rolling(11).min(), low.shift(5), np.nan), index=df.index).ffill()

    df["dist_res_s"] = (res_short - close) / (atr14 + 1e-9)
    df["dist_sup_s"] = (close - sup_short) / (atr14 + 1e-9)
    df["dist_res_m"] = (res_med - close) / (atr14 + 1e-9)
    df["dist_sup_m"] = (close - sup_med) / (atr14 + 1e-9)
    df["sr_box_width"] = (res_med - sup_med) / (atr14 + 1e-9)
    df["sr_box_pos"] = (close - sup_med) / (res_med - sup_med + 1e-9)

    upper_wick = (high - np.maximum(open_, close)) / (atr14 + 1e-9)
    lower_wick = (np.minimum(open_, close) - low) / (atr14 + 1e-9)
    df["upper_wick_atr"] = upper_wick
    df["lower_wick_atr"] = lower_wick
    df["wick_at_res"] = upper_wick * np.exp(-np.abs(df["dist_res_s"]).clip(0, 5))
    df["wick_at_sup"] = lower_wick * np.exp(-np.abs(df["dist_sup_s"]).clip(0, 5))

    ema8 = close.ewm(span=8, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    df["roc_1_atr"] = (close - close.shift(1)) / (atr14 + 1e-9)
    df["roc_2_atr"] = (close - close.shift(2)) / (atr14 + 1e-9)
    df["mom_accel"] = df["roc_2_atr"] - df["roc_2_atr"].shift(2)
    df["ema8_dist_atr"] = (close - ema8) / (atr14 + 1e-9)
    df["ema8_slope_atr"] = (ema8 - ema8.shift(3)) / (atr14 + 1e-9)
    df["ema20_slope3_atr"] = (ema20 - ema20.shift(3)) / (atr14 + 1e-9)
    df["vol_squeeze"] = atr5 / (atr20 + 1e-9)

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 5, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 5, adjust=False).mean()
    rsi5 = 100 - (100 / (1 + gain / (loss + 1e-9)))
    df["rsi_5_norm"] = (rsi5 - 50.0) / 50.0
    return df


def make_lead5_c25_label(df: pd.DataFrame, comp_thr: float = 0.25) -> pd.Series:
    """Future 3-9 bar direction/strength label (training only, never used at inference)."""
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr14 = tr.rolling(14).mean()
    fut_mid = (close.shift(-3) + close.shift(-4) + close.shift(-5)) / 3.0
    fut_far = (close.shift(-7) + close.shift(-8) + close.shift(-9)) / 3.0
    kick = (fut_mid - close) / (atr14 + 1e-9)
    cont = (fut_far - close) / (atr14 + 1e-9)

    lbl = np.zeros(len(df), dtype=float)
    lbl[(cont >= comp_thr) & (cont < 0.85)] = 5
    lbl[(cont >= 0.85) & (kick < 0.55)] = 3
    lbl[(cont >= 0.85) & (kick >= 0.55)] = 1
    lbl[(cont <= -comp_thr) & (cont > -0.85)] = 6
    lbl[(cont <= -0.85) & (kick > -0.55)] = 4
    lbl[(cont <= -0.85) & (kick <= -0.55)] = 2
    lbl[cont.isna() | kick.isna()] = np.nan
    return pd.Series(lbl, index=df.index)


def main() -> None:
    data_csv = Path(r"C:\Users\ASUS\OneDrive\Desktop\hmm_model\data\nifty_5_min.csv")
    print(f"Loading training data from {data_csv}...")
    df_raw = pd.read_csv(data_csv)
    df_feat = compute_group_a_features(df_raw)
    df_feat["target"] = make_lead5_c25_label(df_feat, comp_thr=0.25)

    valid = df_feat[SR_EARLY_COLS + ["target"]].notna().all(axis=1)
    ts = df_feat["timestamp"]
    df_train = df_feat[valid & (ts >= TRAIN_START) & (ts < TRAIN_END)]
    df_oos = df_feat[valid & (ts >= TRAIN_END)]

    scaler = StandardScaler()
    X_tr = scaler.fit_transform(df_train[SR_EARLY_COLS].values)
    y_tr = df_train["target"].astype(int).values

    rf = RandomForestClassifier(
        n_estimators=250,
        max_depth=10,
        min_samples_leaf=50,
        class_weight="balanced",
        random_state=42,
        n_jobs=-1,
    )
    print(f"Training RF on {len(df_train)} rows ({TRAIN_START} .. {TRAIN_END})...")
    rf.fit(X_tr, y_tr)

    tr_acc = accuracy_score(y_tr, rf.predict(X_tr)) * 100.0
    oos_acc = accuracy_score(
        df_oos["target"].astype(int).values,
        rf.predict(scaler.transform(df_oos[SR_EARLY_COLS].values)),
    ) * 100.0
    print(f"Train 7-cls Acc: {tr_acc:.2f}% | OOS ({TRAIN_END}+) 7-cls Acc: {oos_acc:.2f}%")

    meta = {
        "model_name": "L_lead5_c25_RF_EMA050",
        "ema_alpha": EMA_ALPHA,
        "feature_cols": SR_EARLY_COLS,
        "regime_names": REGIME_NAMES,
        "train_start": TRAIN_START,
        "train_end": TRAIN_END,
        "train_rows": int(len(df_train)),
        "train_acc": round(tr_acc, 2),
        "oos_acc": round(oos_acc, 2),
    }

    out_dirs = [
        Path(r"C:\Users\ASUS\OneDrive\Desktop\hmm_model\models\HMM_group_a"),
        Path(r"c:\Users\ASUS\OneDrive\Desktop\VWAP_final\hmmmodel_pklfile\HMM_pkl_file\group_a"),
        Path(r"c:\Users\ASUS\OneDrive\Desktop\VWAP_final\live_execution\models\group_a"),
    ]
    for d in out_dirs:
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "scaler_a.pkl", "wb") as f:
            pickle.dump(scaler, f)
        with open(d / "rf_model_a.pkl", "wb") as f:
            pickle.dump(rf, f)
        with open(d / "meta_a.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        print(f"Saved Group A artifacts -> {d}")


if __name__ == "__main__":
    main()

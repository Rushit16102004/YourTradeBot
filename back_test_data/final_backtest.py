"""
Final Rupee-Based Backtest for Group A & Group B (100 NIFTY pts = ₹2,650 => ₹26.50/pt)
Runs on 2020_2025.csv and UNSEEN 12_25_to_7_26.csv:
1. With Daily P&L Limits (+₹6,000 profit / -₹3,500 loss)
2. Without Daily P&L Limits

Saves: back_test_data/final_backtest_trades.csv
"""
from __future__ import annotations

import json
import sys
import time
from datetime import time as dtime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import StrategyConfig
from indicators.indicators import compute_all_indicators
from indicators.sr_breakout_engine import evaluate_sr_breakout, evaluate_sr_reversal
from live_execution.hmm_regime_engine import (
    DOWN_REGIMES,
    FEATURE_COLS,
    HMMRegimeEngine,
    REGIME_NAMES,
    UP_REGIMES,
    compute_hmm_features,
)
from support_resistance import calculate_sr_periods

RS_PER_PT = 26.5  # 100 NIFTY pts = ₹2,650


def load_data(csv_path: Path, strat_cfg: StrategyConfig, hmm_eng: HMMRegimeEngine):
    df = pd.read_csv(csv_path)
    df["timestamp"] = pd.to_datetime(df["timestamp"], format="mixed")
    df = df.set_index("timestamp").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)

    df_ind = compute_all_indicators(df, strat_cfg)
    feat_df = compute_hmm_features(df)
    clean_feat = feat_df.dropna(subset=FEATURE_COLS)
    X_scaled = hmm_eng.scaler.transform(clean_feat[FEATURE_COLS].values)
    P_all = hmm_eng.rf_model.predict_proba(X_scaled)
    regime_map: Dict[pd.Timestamp, str] = {}
    clean_idx = clean_feat.index
    for i in range(99, len(P_all)):
        st_id = int(hmm_eng.hmm_model.predict(P_all[i - 99 : i + 1])[-1])
        regime_map[clean_idx[i]] = REGIME_NAMES.get(st_id, "")

    closes = df_ind["close"].values
    idx_list = df_ind.index
    sr_signals: Dict[int, Tuple[str, str]] = {}
    last_sr_week = None
    active_sr: List[Dict[str, Any]] = []
    for i in range(340, len(df_ind) - 1):
        ts = idx_list[i]
        d_only = ts.date()
        yr_wk = (d_only.isocalendar()[0], d_only.isocalendar()[1])
        if yr_wk != last_sr_week:
            last_sr_week = yr_wk
            try:
                sr_res = calculate_sr_periods(df_ind.iloc[max(0, i - 1728) : i], current_price=float(closes[i - 1]))
                active_sr = sr_res.get("combined", [])
            except Exception:
                active_sr = []
        if ts.time() < dtime(14, 30) and active_sr:
            sub_win = df_ind.iloc[max(0, i - 10) : i + 1]
            brk = evaluate_sr_breakout(sub_win, active_sr, min_runway_points=50.0)
            if brk:
                sr_signals[i] = ("SR_BREAKOUT", "UP" if brk.get("action") == "BUY" else "DOWN")
            else:
                rev = evaluate_sr_reversal(sub_win, active_sr, min_runway_points=50.0)
                if rev:
                    sr_signals[i] = ("SR_REVERSAL", "UP" if rev.get("action") == "BUY" else "DOWN")

    return df_ind, regime_map, sr_signals


def simulate(
    df_ind,
    regime_map,
    sr_signals,
    strat_cfg,
    dataset_name: str,
    use_daily_limits: bool,
    b_tsl_act: float = 0.0,
    b_tsl_trl: float = 0.0,
) -> List[Dict[str, Any]]:
    opens = df_ind["open"].values
    highs = df_ind["high"].values
    lows = df_ind["low"].values
    closes = df_ind["close"].values
    zs = df_ind["z"].values
    slopes = df_ind["slope"].values
    stds = df_ind["std"].values
    vwaps = df_ind["vwap"].values
    vwap_stds = np.maximum(df_ind["vwap_std"].values, 1.0)
    idx_list = df_ind.index

    # Causal Supertrend(ATR=14, mult=2.5) for Group B (PF9_4)
    n_bars = len(df_ind)
    tr_s = np.maximum(highs - lows, np.maximum(np.abs(highs - np.roll(closes, 1)), np.abs(lows - np.roll(closes, 1))))
    atr14 = pd.Series(tr_s).ewm(alpha=1.0 / 14.0, adjust=False).mean().values
    hl2 = 0.5 * (highs + lows)
    ub = hl2 + 2.5 * atr14
    lb = hl2 - 2.5 * atr14
    st_dir = np.ones(n_bars, dtype=np.int8)
    fub, flb = ub.copy(), lb.copy()
    for _k in range(1, n_bars):
        fub[_k] = ub[_k] if (ub[_k] < fub[_k - 1] or closes[_k - 1] > fub[_k - 1]) else fub[_k - 1]
        flb[_k] = lb[_k] if (lb[_k] > flb[_k - 1] or closes[_k - 1] < flb[_k - 1]) else flb[_k - 1]
        if st_dir[_k - 1] == 1:
            st_dir[_k] = -1 if closes[_k] < flb[_k] else 1
        else:
            st_dir[_k] = 1 if closes[_k] > fub[_k] else -1
    st_flip = np.where((st_dir == 1) & (np.roll(st_dir, 1) == -1), 1, np.where((st_dir == -1) & (np.roll(st_dir, 1) == 1), -1, 0)).astype(np.int8)
    st_flip[0] = 0
    STRONG_UP = {"Expansion Up", "Markup"}
    STRONG_DN = {"Expansion Down", "Markdown"}

    trades: List[Dict[str, Any]] = []
    pos_a: Optional[Dict[str, Any]] = None
    pos_b: Optional[Dict[str, Any]] = None
    last_dir: Optional[str] = None
    pending_a: Optional[Tuple[str, bool]] = None
    pending_b: Optional[Tuple[str, str]] = None
    wait_3rd_b: Optional[Tuple[str, str, float]] = None

    cur_date = None
    day_pnl = 0.0
    day_blocked = False

    for i in range(340, len(df_ind) - 1):
        ts = idx_list[i]
        t_only = ts.time()
        d_only = ts.date()
        if d_only != cur_date:
            cur_date = d_only
            day_pnl = 0.0
            day_blocked = False

        def record_close(p: Dict[str, Any], exit_px: float, reason: str) -> None:
            nonlocal day_pnl, day_blocked
            pts = (exit_px - p["ep"]) if p["dir"] == "UP" else (p["ep"] - exit_px)
            rs = round(pts * RS_PER_PT, 2)
            day_pnl += rs
            if use_daily_limits and (day_pnl > 6000.0 or day_pnl < -3500.0):
                day_blocked = True
            trades.append({
                "dataset": dataset_name,
                "daily_limits": "WITH_LIMITS" if use_daily_limits else "NO_LIMITS",
                "group": p["group"],
                "strategy": p["strategy"],
                "direction": p["dir"],
                "entry_time": str(p["entry_time"]),
                "exit_time": str(ts),
                "entry_price": round(p["ep"], 2),
                "exit_price": round(exit_px, 2),
                "points_pnl": round(pts, 2),
                "rupees_pnl": rs,
                "exit_reason": reason,
            })

        # 1. Execute pending entries at bar open (if < 14:30 and not daily-blocked)
        if pending_a is not None and pos_a is None and t_only < dtime(14, 30) and not day_blocked:
            d_dir, is_e = pending_a
            ep = float(opens[i])
            pos_a = {"group": "GROUP_A", "strategy": "ZFTF", "dir": d_dir, "entry_time": ts, "ep": ep, "is_e": is_e, "max_pts": 0.0}
        pending_a = None

        if pending_b is not None and pos_b is None and t_only < dtime(14, 30) and not day_blocked:
            strat, d_dir = pending_b
            ep = float(opens[i])
            pos_b = {"group": "GROUP_B", "strategy": strat, "dir": d_dir, "entry_time": ts, "ep": ep, "max_pts": 0.0}
        pending_b = None

        # 2. Force exit at 15:20
        if t_only >= dtime(15, 20):
            if pos_a is not None:
                record_close(pos_a, float(closes[i]), "TIME_EXIT_15_20")
                pos_a = None
            if pos_b is not None:
                record_close(pos_b, float(closes[i]), "TIME_EXIT_15_20")
                pos_b = None
            wait_3rd_b = None
            continue

        # 3. Group A (PF9_4: SL=65, TP=230, TSL act=150 trail=60; gap-open exits at opens[i])
        if pos_a is not None:
            ep, d_dir = pos_a["ep"], pos_a["dir"]
            tp_pts = 230.0
            sl_pts = 65.0
            gap_fav = (opens[i] - ep) if d_dir == "UP" else (ep - opens[i])
            gap_adv = (ep - opens[i]) if d_dir == "UP" else (opens[i] - ep)
            fav = (highs[i] - ep) if d_dir == "UP" else (ep - lows[i])
            adv = (ep - lows[i]) if d_dir == "UP" else (highs[i] - ep)
            if fav > pos_a["max_pts"]:
                pos_a["max_pts"] = fav
            if adv >= sl_pts:
                ex_px = float(opens[i]) if gap_adv >= sl_pts else ((ep - sl_pts) if d_dir == "UP" else (ep + sl_pts))
                record_close(pos_a, ex_px, "HARD_SL_65")
                pos_a = None
            elif fav >= tp_pts:
                ex_px = float(opens[i]) if gap_fav >= tp_pts else ((ep + tp_pts) if d_dir == "UP" else (ep - tp_pts))
                record_close(pos_a, ex_px, "TP_HIT_230")
                pos_a = None
            elif pos_a["max_pts"] >= 150.0:
                close_pts = (closes[i] - ep) if d_dir == "UP" else (ep - closes[i])
                if (pos_a["max_pts"] - gap_fav) >= 60.0:
                    record_close(pos_a, float(opens[i]), "TSL_HIT")
                    pos_a = None
                elif (pos_a["max_pts"] - close_pts) >= 60.0:
                    trail_pts = pos_a["max_pts"] - 60.0
                    ex_px = (ep + trail_pts) if d_dir == "UP" else (ep - trail_pts)
                    record_close(pos_a, ex_px, "TSL_HIT")
                    pos_a = None

        # 4. Group B (PF9_4: SL=140, CSL=91, TP=340, TSL=Off by default if 0; gap-open exits at opens[i])
        if pos_b is not None:
            ep, d_dir = pos_b["ep"], pos_b["dir"]
            tp_pts = 340.0
            hsl_pts = 140.0
            csl_pts = 91.0
            gap_fav = (opens[i] - ep) if d_dir == "UP" else (ep - opens[i])
            gap_adv = (ep - opens[i]) if d_dir == "UP" else (opens[i] - ep)
            fav = (highs[i] - ep) if d_dir == "UP" else (ep - lows[i])
            adv = (ep - lows[i]) if d_dir == "UP" else (highs[i] - ep)
            if fav > pos_b["max_pts"]:
                pos_b["max_pts"] = fav
            close_pts = (closes[i] - ep) if d_dir == "UP" else (ep - closes[i])
            if adv >= hsl_pts:
                ex_px = float(opens[i]) if gap_adv >= hsl_pts else ((ep - hsl_pts) if d_dir == "UP" else (ep + hsl_pts))
                record_close(pos_b, ex_px, "HARD_SL_140")
                pos_b = None
            elif fav >= tp_pts:
                ex_px = float(opens[i]) if gap_fav >= tp_pts else ((ep + tp_pts) if d_dir == "UP" else (ep - tp_pts))
                record_close(pos_b, ex_px, "TP_HIT_340")
                pos_b = None
            elif b_tsl_act > 0 and b_tsl_trl > 0 and pos_b["max_pts"] >= b_tsl_act and (pos_b["max_pts"] - gap_fav) >= b_tsl_trl:
                record_close(pos_b, float(opens[i]), "TSL_HIT")
                pos_b = None
            elif b_tsl_act > 0 and b_tsl_trl > 0 and pos_b["max_pts"] >= b_tsl_act and (pos_b["max_pts"] - close_pts) >= b_tsl_trl:
                trail_pts = pos_b["max_pts"] - b_tsl_trl
                ex_px = (ep + trail_pts) if d_dir == "UP" else (ep - trail_pts)
                record_close(pos_b, ex_px, "TSL_HIT")
                pos_b = None
            elif close_pts <= -csl_pts:
                record_close(pos_b, float(closes[i]), "CANDLE_SL_91")
                pos_b = None

        if t_only >= dtime(14, 25) or day_blocked:
            wait_3rd_b = None
            continue

        # 5. Closed-bar Signals (PF9_4: 09:20-14:25)
        reg = regime_map.get(ts)
        if t_only >= dtime(9, 20):
            z_v, slp_v, std_v = zs[i], slopes[i], stds[i]
            vw_z = (closes[i] - vwaps[i]) / vwap_stds[i]
            z_up = (std_v > 0 and z_v > 2.0 and slp_v > 0.15 and closes[i] > vwaps[i] and vw_z <= 2.4 and reg in STRONG_UP)
            z_dn = (std_v > 0 and z_v < -2.0 and slp_v < -0.15 and closes[i] < vwaps[i] and vw_z >= -2.4 and reg in STRONG_DN)
            z_dir = "UP" if z_up else ("DOWN" if z_dn else None)
            z_chg = z_dir is not None and z_dir != last_dir
            last_dir = z_dir

            if z_chg and z_dir is not None and pos_a is None:
                pending_a = (z_dir, False)

            if pos_b is None and st_flip[i] != 0:
                b_dir = "UP" if st_flip[i] == 1 else "DOWN"
                hmm_ok_b = (reg in UP_REGIMES) if b_dir == "UP" else (reg in DOWN_REGIMES)
                if hmm_ok_b:
                    pending_b = ("SUPERTREND_14_25", b_dir)

    return trades


def summarize_rs(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not trades:
        return {"trades": 0, "wr": 0.0, "net_rs": 0.0, "pf": 0.0, "max_dd_rs": 0.0}
    rs = np.array([t["rupees_pnl"] for t in trades], dtype=float)
    w = rs[rs > 0]
    l = rs[rs <= 0]
    pf = round(float(w.sum()) / float(abs(l.sum())), 2) if len(l) and l.sum() != 0 else 99.0
    cum = np.cumsum(rs)
    dd = round(float((np.maximum.accumulate(cum) - cum).max()), 2)
    return {
        "trades": int(len(rs)),
        "wins": int(len(w)),
        "losses": int(len(l)),
        "wr": round((len(w) / len(rs)) * 100.0, 2),
        "net_rs": round(float(rs.sum()), 2),
        "avg_rs": round(float(rs.mean()), 2),
        "pf": pf,
        "max_dd_rs": dd,
    }


def main() -> None:
    out_dir = Path(__file__).resolve().parent
    cfg = StrategyConfig()
    hmm = HMMRegimeEngine(models_dir=ROOT / "live_execution" / "models")

    all_trades: List[Dict[str, Any]] = []
    report: Dict[str, Any] = {}
    for dname, fname in [("2020_2025", "2020_2025.csv"), ("angel_last_3m_5m", "angel_last_3m_5m.csv")]:
        df_ind, reg_map, sr_sig = load_data(out_dir / fname, cfg, hmm)
        report[dname] = {}
        for use_lim in (True,):
            tag = "with_daily_limits"
            tr = simulate(df_ind, reg_map, sr_sig, cfg, dname, use_lim)
            all_trades.extend(tr)
            report[dname][tag] = {
                "group_a": summarize_rs([t for t in tr if t["group"] == "GROUP_A"]),
                "group_b": summarize_rs([t for t in tr if t["group"] == "GROUP_B"]),
                "combined": summarize_rs(tr),
            }

    pd.DataFrame(all_trades).to_csv(out_dir / "final_backtest_trades.csv", index=False)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

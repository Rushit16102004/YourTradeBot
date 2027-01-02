"""
indicators/pattern_detector.py - High-Precision Multi-Timeframe Chart Pattern Detection Engine.
Part of the Indicators Department for NIFTY 50 Pro Terminal.

Accurately detects classical geometric & reversal/continuation chart formations across 5m, 15m, 1h, 1d
using ATR-normalized slopes, strictly alternating ZigZag pivots, prior trend/flagpole verification,
candle-containment validation (no piercing), and recency checks:

1. Channels: Bullish Channel, Bearish Channel
2. Flags & Pennants: Bull Flag, Bear Flag, Bullish Pennant, Bearish Pennant
3. Triangles: Ascending Triangle, Descending Triangle, Symmetrical Triangle (Bullish/Bearish),
              Expanding / Broadening Triangle (Bullish/Bearish)
4. Wedges: Falling Wedge (Bullish), Rising Wedge (Bearish)
5. Rectangles: Bullish Rectangle, Bearish Rectangle
6. Tops & Bottoms: Double Top (M), Double Bottom (W), Triple Top, Triple Bottom
7. Head & Shoulders: Head & Shoulders, Inverse Head & Shoulders (with Slanted Neckline)
8. Rounded & Bilateral Formations: Cup and Handle, Inverted Cup and Handle,
                                   Diamond Top (Bearish), Diamond Bottom (Bullish)
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

LOCKED_PATTERNS_FILE = Path(__file__).resolve().parent.parent / "temp_storage" / "locked_patterns.json"

logger = logging.getLogger("PatternDetector")
IST = pytz.timezone("Asia/Kolkata")


def _to_unix_sec(ts: Any) -> int:
    """Safely converts pandas Timestamp or datetime string to Unix seconds."""
    if ts is None:
        return int(time.time())
    if isinstance(ts, (int, float)):
        return int(ts)
    if hasattr(ts, "timestamp"):
        try:
            return int(ts.timestamp())
        except Exception:
            pass
    try:
        return int(pd.to_datetime(ts).timestamp())
    except Exception:
        return int(time.time())


def _compute_atr(df: pd.DataFrame, period: int = 14) -> np.ndarray:
    """Computes rolling ATR array aligned with df rows."""
    highs = df["high"].values.astype(float)
    lows = df["low"].values.astype(float)
    closes = df["close"].values.astype(float)
    prev_c = np.roll(closes, 1)
    prev_c[0] = closes[0]
    tr = np.maximum(
        highs - lows,
        np.maximum(np.abs(highs - prev_c), np.abs(lows - prev_c)),
    )
    atr_s = pd.Series(tr).rolling(period, min_periods=1).mean()
    return np.maximum(atr_s.values, 1.0)


def find_swings(
    df: pd.DataFrame,
    window: int = 5,
    min_pct: float = 0.0015,
    atr_arr: Optional[np.ndarray] = None,
    atr_mult: float = 1.4,
) -> List[Dict[str, Any]]:
    """
    Identifies strictly alternating swing peaks (Highs 'H') and troughs (Lows 'L')
    using a local extremum window + ATR/percentage amplitude filter.
    Guarantees strict H -> L -> H -> L alternation with zero consecutive duplicate types.
    """
    if df is None or df.empty or len(df) < window * 2 + 1:
        return []

    highs = df["high"].values.astype(float)
    lows = df["low"].values.astype(float)
    opens = df["open"].values.astype(float)
    closes = df["close"].values.astype(float)
    times = df.index
    n = len(df)
    if atr_arr is None:
        atr_arr = _compute_atr(df, 14)

    candidates: List[Dict[str, Any]] = []
    for i in range(window, n - window):
        win_h = np.max(highs[i - window : i + window + 1])
        win_l = np.min(lows[i - window : i + window + 1])
        is_high = highs[i] >= win_h
        is_low = lows[i] <= win_l

        if is_high and not is_low:
            candidates.append({
                "type": "H", "bar_idx": i,
                "time": _to_unix_sec(times[i]), "time_raw": times[i],
                "price": float(highs[i]),
            })
        elif is_low and not is_high:
            candidates.append({
                "type": "L", "bar_idx": i,
                "time": _to_unix_sec(times[i]), "time_raw": times[i],
                "price": float(lows[i]),
            })
        elif is_high and is_low:
            is_bull = closes[i] >= opens[i]
            candidates.append({
                "type": "H" if is_bull else "L", "bar_idx": i,
                "time": _to_unix_sec(times[i]), "time_raw": times[i],
                "price": float(highs[i] if is_bull else lows[i]),
            })

    if not candidates:
        return []

    filtered: List[Dict[str, Any]] = []
    for c in candidates:
        if not filtered:
            filtered.append(c)
            continue
        last = filtered[-1]
        if c["type"] == last["type"]:
            if (c["type"] == "H" and c["price"] > last["price"]) or (
                c["type"] == "L" and c["price"] < last["price"]
            ):
                filtered[-1] = c
        else:
            move = abs(c["price"] - last["price"])
            min_move = max(min_pct * last["price"], atr_mult * float(atr_arr[c["bar_idx"]]))
            if move >= min_move:
                filtered.append(c)

    return filtered


class PatternDetector:
    """
    Autonomous multi-timeframe geometric pattern recognition engine.
    Implements strict geometry, ATR-scaled slopes, candle-containment validation,
    prior trend/flagpole confirmation, and recency constraints.
    """

    def __init__(self):
        pass

    @classmethod
    def analyze_patterns(cls, df: pd.DataFrame, latest_price: float, timeframe: str = "5m") -> Dict[str, Any]:
        """Classmethod entry point used by server.py and RAG integration."""
        detector = get_pattern_detector()
        detected = detector.detect_all_patterns(df, timeframe=timeframe, cur_price=latest_price)
        primary = detected[0] if detected else None
        summary_lines = []
        if primary:
            summary_lines.append(f"• Active Structure: **{primary['name']}** ({primary['direction']})")
            summary_lines.append(f"  - Status: {primary.get('status', 'ACTIVE')} | Timeframe: {primary.get('timeframe', timeframe).upper()}")
            summary_lines.append(f"  - Entry / Trigger: ₹{primary.get('entry_price', 0):,.1f} | Target: ₹{primary.get('target_price', 0):,.1f} | SL: ₹{primary.get('stop_loss', 0):,.1f}")
            summary_lines.append(f"  - Structure Span: {primary.get('span_str', 'Multi-Day')}")
            summary_lines.append(f"  - Risk:Reward: {primary.get('risk_reward', '1 : 2.5')}")
        else:
            summary_lines.append("• Active Structure: No clean geometric pattern currently active (Rangebound / Transitional).")

        return {
            "spot_price": latest_price,
            "timeframe": timeframe,
            "active_patterns_count": len(detected),
            "detected_patterns": detected,
            "primary_pattern": primary,
            "summary": "\n".join(summary_lines),
        }

    # -------------------------------------------------------------------------
    # GEOMETRIC VALIDATION HELPERS
    # -------------------------------------------------------------------------
    def _tf_params(self, timeframe: str) -> Dict[str, Any]:
        tf = timeframe.lower()
        if "1d" in tf:
            return {"window": 3, "min_pct": 0.0040, "atr_mult": 1.15, "max_age": 12, "lookback": 120}
        if "1h" in tf or "60m" in tf:
            return {"window": 4, "min_pct": 0.0022, "atr_mult": 1.30, "max_age": 18, "lookback": 160}
        if "15m" in tf:
            return {"window": 4, "min_pct": 0.0016, "atr_mult": 1.40, "max_age": 22, "lookback": 220}
        return {"window": 5, "min_pct": 0.0012, "atr_mult": 1.45, "max_age": 26, "lookback": 260}

    def _containment_ok(
        self,
        closes: np.ndarray,
        start_bar: int,
        end_bar: int,
        upper_fn,
        lower_fn,
        atr: float,
        max_outside_ratio: float = 0.08,
        highs: Optional[np.ndarray] = None,
        lows: Optional[np.ndarray] = None,
    ) -> bool:
        """
        Verifies candles inside [start_bar .. end_bar] stay contained between upper and lower boundaries
        (checking both closes and wicks when provided) and upper stays strictly above lower.
        """
        if end_bar <= start_bar + 4:
            return False
        close_tol = max(4.0, 0.30 * atr)
        hard_close_tol = max(9.0, 0.65 * atr)
        wick_tol = max(7.0, 0.50 * atr)
        hard_wick_tol = max(14.0, 0.95 * atr)
        outside = 0
        total = end_bar - start_bar + 1
        for b in range(start_bar, end_bar + 1):
            u = upper_fn(b)
            l = lower_fn(b)
            if u <= l + max(4.0, 0.25 * atr):
                return False
            c = float(closes[b])
            if c > u + hard_close_tol or c < l - hard_close_tol:
                return False
            excursion = (c > u + close_tol or c < l - close_tol)
            if highs is not None and lows is not None:
                h = float(highs[b])
                lo = float(lows[b])
                if h > u + hard_wick_tol or lo < l - hard_wick_tol:
                    return False
                if h > u + wick_tol or lo < l - wick_tol:
                    excursion = True
            if excursion:
                outside += 1
        return (outside / total) <= max_outside_ratio

    def _line_fit(self, pts: List[Dict[str, Any]], is_upper: Optional[bool] = None) -> Tuple[float, float, float]:
        """
        Fits y = slope * bar_idx + intercept.
        When is_upper is True/False, anchors an outer-envelope tangent line to actual swing highs/lows
        so trendlines rest cleanly on candle extremes instead of cutting through bodies.
        Returns (slope, intercept, max_abs_residual).
        """
        xs = np.array([p["bar_idx"] for p in pts], dtype=float)
        ys = np.array([p["price"] for p in pts], dtype=float)
        if len(xs) == 2:
            dx = max(1.0, xs[1] - xs[0])
            slope = (ys[1] - ys[0]) / dx
            intercept = ys[0] - slope * xs[0]
            return float(slope), float(intercept), 0.0
        slope, intercept = np.polyfit(xs, ys, 1)
        if is_upper is True:
            diffs = ys - (slope * xs + intercept)
            intercept += float(np.max(diffs))
        elif is_upper is False:
            diffs = (slope * xs + intercept) - ys
            intercept -= float(np.max(diffs))
        residuals = np.abs(ys - (slope * xs + intercept))
        return float(slope), float(intercept), float(np.max(residuals))

    def _prior_move(self, closes: np.ndarray, highs: np.ndarray, lows: np.ndarray, start_bar: int, lookback: int = 20) -> float:
        """
        Measures net directional trend leading into pattern start_bar robustly:
        uses early-window median baseline vs pattern-entry price so single-bar noise doesn't flip trend sign.
        """
        s0 = max(0, start_bar - lookback)
        if start_bar - s0 < 4:
            return 0.0
        seg = closes[s0 : start_bar + 1]
        early_n = max(2, len(seg) // 3)
        early_med = float(np.median(seg[:early_n]))
        late_med = float(np.median(seg[-early_n:]))
        net_close = float(closes[start_bar] - early_med)
        if net_close >= 0 and late_med < early_med:
            return min(net_close, late_med - early_med)
        if net_close <= 0 and late_med > early_med:
            return max(net_close, late_med - early_med)
        return net_close

    def _scan_breakout_bar(
        self,
        closes: np.ndarray,
        start_scan: int,
        n_bars: int,
        upper_fn,
        lower_fn,
        allow_up: bool,
        allow_down: bool,
        min_margin: float = 0.0,
        opens: Optional[np.ndarray] = None,
        highs: Optional[np.ndarray] = None,
        lows: Optional[np.ndarray] = None,
        volumes: Optional[np.ndarray] = None,
        htf_trend: str = "NEUTRAL",
    ) -> Tuple[Optional[int], Optional[str]]:
        """
        4-Point Breakout Confirmation:
        1. Candle b closes outside upper/lower boundary with small directional wick (<= 35% of range).
        2. Candle b+1 confirms by holding outside the broken boundary.
        3. Volume surge on candle b (>= 1.25x 15-bar avg when volume > 0).
        4. Higher timeframe alignment (does not fight opposite strong HTF trend).
        """
        end_scan = n_bars - 1 if (opens is not None and highs is not None and lows is not None) else n_bars
        for b in range(start_scan, end_scan):
            c = float(closes[b])
            rng = float(highs[b] - lows[b]) if (highs is not None and lows is not None) else 0.0
            vol_ok = True
            if volumes is not None and b >= 5:
                v_win = volumes[max(0, b - 15) : b]
                v_avg = float(np.mean(v_win)) if len(v_win) > 0 else 0.0
                if v_avg > 0:
                    vol_ok = float(volumes[b]) >= 1.25 * v_avg

            if allow_up and c > upper_fn(b) + min_margin and htf_trend != "BEARISH" and vol_ok:
                if opens is not None and highs is not None and lows is not None:
                    u_wick = float(highs[b] - max(opens[b], closes[b]))
                    if rng > 0 and (u_wick / rng) > 0.35:
                        continue
                    if float(closes[b + 1]) <= upper_fn(b):
                        continue
                    return b + 1, "BUY (CALL)"
                return b, "BUY (CALL)"

            if allow_down and c < lower_fn(b) - min_margin and htf_trend != "BULLISH" and vol_ok:
                if opens is not None and highs is not None and lows is not None:
                    l_wick = float(min(opens[b], closes[b]) - lows[b])
                    if rng > 0 and (l_wick / rng) > 0.35:
                        continue
                    if float(closes[b + 1]) >= lower_fn(b):
                        continue
                    return b + 1, "SELL (PUT)"
                return b, "SELL (PUT)"
        return None, None

    def _has_opposite_break(
        self,
        closes: np.ndarray,
        start_scan: int,
        n_bars: int,
        is_buy: bool,
        upper_fn,
        lower_fn,
        tol: float,
    ) -> bool:
        """Returns True if price closed decisively past the invalidation boundary before/without expected breakout."""
        for b in range(start_scan, n_bars):
            c = float(closes[b])
            if is_buy and c < lower_fn(b) - tol:
                return True
            if (not is_buy) and c > upper_fn(b) + tol:
                return True
        return False

    def _trigger_status(
        self,
        bo_bar: Optional[int],
        cur_price: float,
        entry_price: float,
        height: float,
        atr: float,
        near_label: str = "TESTING_TRIGGER",
    ) -> str:
        """Only marks TESTING_* when price is actually near the trigger/neckline; otherwise FORMING."""
        if bo_bar is not None:
            return "CONFIRMED_BREAKOUT"
        prox = max(1.0 * atr, min(2.0 * atr, 0.38 * height))
        if abs(cur_price - entry_price) <= prox:
            return near_label
        return "FORMING"

    def _build_trade_levels(
        self,
        is_buy: bool,
        entry: float,
        height: float,
        atr: float,
        opp_boundary: float,
        target_mult: float = 0.90,
        max_sl_mult: float = 0.42,
    ) -> Tuple[float, float, float]:
        """Computes clean, realistic Entry, Target, Stop-Loss, and R:R ratio."""
        t_dist = max(2.2 * atr, height * target_mult)
        raw_sl_dist = abs(entry - opp_boundary) + 0.25 * atr
        sl_dist = max(1.0 * atr, min(raw_sl_dist, max(1.5 * atr, height * max_sl_mult)))
        if is_buy:
            target = round(entry + t_dist, 1)
            stop = round(entry - sl_dist, 1)
        else:
            target = round(entry - t_dist, 1)
            stop = round(entry + sl_dist, 1)
        rr = round(t_dist / max(1.0, sl_dist), 1)
        return target, stop, rr

    # -------------------------------------------------------------------------
    # MAIN DETECTION PIPELINE
    # -------------------------------------------------------------------------
    def detect_all_patterns(
        self,
        df: pd.DataFrame,
        timeframe: str = "5m",
        cur_price: Optional[float] = None,
        htf_trend: str = "NEUTRAL",
    ) -> List[Dict[str, Any]]:
        """Detects all active classical chart patterns from the user's 4 reference sets."""
        if df is not None and not df.empty:
            try:
                from temp_storage.cache_manager import sanitize_intraday_df
                df = sanitize_intraday_df(df, timeframe)
            except Exception:
                pass
        if df is None or df.empty or len(df) < 30:
            return []

        cfg = self._tf_params(timeframe)
        if len(df) > cfg["lookback"]:
            df = df.iloc[-cfg["lookback"] :].copy()

        if cur_price is None or cur_price <= 0:
            cur_price = float(df["close"].iloc[-1])

        atr_arr = _compute_atr(df, 14)
        cur_atr = float(np.median(atr_arr[-min(30, len(atr_arr)) :]))
        swings = find_swings(
            df,
            window=cfg["window"],
            min_pct=cfg["min_pct"],
            atr_arr=atr_arr,
            atr_mult=cfg["atr_mult"],
        )
        if len(swings) < 4:
            swings = find_swings(
                df,
                window=max(3, cfg["window"] - 1),
                min_pct=cfg["min_pct"] * 0.75,
                atr_arr=atr_arr,
                atr_mult=cfg["atr_mult"] * 0.8,
            )

        if len(swings) < 3:
            return []

        self._current_htf_trend = htf_trend
        patterns: List[Dict[str, Any]] = []
        patterns.extend(self._detect_flags_and_pennants(swings, df, cur_price, cur_atr, timeframe, cfg))
        patterns.extend(self._detect_head_and_shoulders(swings, df, cur_price, cur_atr, timeframe, cfg))
        patterns.extend(self._detect_triple_tops_bottoms(swings, df, cur_price, cur_atr, timeframe, cfg))
        patterns.extend(self._detect_double_tops_bottoms(swings, df, cur_price, cur_atr, timeframe, cfg))
        patterns.extend(self._detect_triangles_wedges_channels_rects(swings, df, cur_price, cur_atr, timeframe, cfg))
        patterns.extend(self._detect_diamond_patterns(swings, df, cur_price, cur_atr, timeframe, cfg))
        patterns.extend(self._detect_cup_and_handle(df, cur_price, cur_atr, timeframe, cfg))

        # Retire completed (Target / SL hit), invalidated, or stale patterns
        active_patterns: List[Dict[str, Any]] = []
        n_bars = len(df)
        cur_bar = n_bars - 1
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)

        # Sort raw candidates so higher-specificity / higher-confidence / newer patterns win dedup
        specificity_rank = {
            "diamond": 0,
            "head_and_shoulders": 1,
            "triple_top_bottom": 2,
            "cup_and_handle": 3,
            "flag": 4,
            "pennant": 4,
            "wedge": 5,
            "triangle": 5,
            "channel": 6,
            "rectangle": 6,
            "double_top_bottom": 7,
        }
        status_priority = {
            "CONFIRMED_BREAKOUT": 0,
            "TESTING_TRIGGER": 1,
            "TESTING_NECKLINE": 1,
            "FORMING": 3,
        }
        patterns.sort(
            key=lambda p: (
                status_priority.get(p.get("status", "FORMING"), 4),
                -p.get("confidence", 50.0),
                specificity_rank.get(p.get("type", ""), 9),
                -p.get("end_bar_idx", 0),
            )
        )

        seen_keys = set()
        seen_end_dir = []
        for p in patterns:
            end_bar = p.get("end_bar_idx", 0)
            bo_bar = p.get("breakout_bar_idx")
            ref_bar = bo_bar if bo_bar is not None else end_bar
            if (cur_bar - ref_bar) > cfg["max_age"]:
                continue

            is_buy = "BUY" in p["direction"]
            target = p["target_price"]
            stop = p["stop_loss"]
            entry_p = p.get("entry_price", cur_price)

            # Only retire Target/SL hit trades AFTER breakout entry has actually triggered (bo_bar is not None)
            if bo_bar is not None:
                target_hit = (cur_price >= target) if is_buy else (cur_price <= target)
                sl_hit = (cur_price <= stop) if is_buy else (cur_price >= stop)

                check_from = max(0, bo_bar + 1)
                if not target_hit and not sl_hit and check_from < n_bars:
                    sub_hi = float(np.max(highs[check_from:]))
                    sub_lo = float(np.min(lows[check_from:]))
                    if is_buy:
                        if sub_hi >= target:
                            target_hit = True
                        elif sub_lo <= stop:
                            sl_hit = True
                    else:
                        if sub_lo <= target:
                            target_hit = True
                        elif sub_hi >= stop:
                            sl_hit = True

                if target_hit or sl_hit:
                    continue

            # Neutralize unconfirmed FORMING patterns (no premature direction or RR box)
            if p.get("status") != "CONFIRMED_BREAKOUT":
                p["direction"] = "NEUTRAL (50/50)"
                p["entry_price"] = None
                p["target_price"] = None
                p["stop_loss"] = None
                p["risk_reward"] = None
                p["name"] = (
                    p["name"]
                    .replace("Bullish Symmetrical Triangle", "Symmetrical Triangle")
                    .replace("Bearish Symmetrical Triangle", "Symmetrical Triangle")
                    .replace("Bullish Expanding Triangle", "Expanding Triangle")
                    .replace("Bearish Expanding Triangle", "Expanding Triangle")
                    .replace("Bullish Rectangle", "Horizontal Range")
                    .replace("Bearish Rectangle", "Horizontal Range")
                    .replace("Bullish Channel", "Price Channel")
                    .replace("Bearish Channel", "Price Channel")
                )
                clean_shapes = []
                for s in p.get("drawing_shapes", []):
                    if s.get("type") == "target_sl":
                        continue
                    sc = dict(s)
                    if sc.get("type") == "trendline":
                        sc["color"] = "#38bdf8"
                    clean_shapes.append(sc)
                p["drawing_shapes"] = clean_shapes

            dedup_key = (p["name"], p["direction"], round(p["entry_price"] or 0.0, 0))
            if dedup_key in seen_keys:
                continue
            # Suppress redundant same-direction sub-patterns ending within 3 bars (e.g. Double Top inside Triple Top)
            if any(d == p["direction"] and abs(eb - end_bar) <= 3 and t != p["type"] for (d, eb, t) in seen_end_dir):
                continue

            seen_keys.add(dedup_key)
            seen_end_dir.append((p["direction"], end_bar, p["type"]))

            p["is_completed"] = False
            active_patterns.append(p)

        active_patterns.sort(
            key=lambda p: (
                status_priority.get(p.get("status", "FORMING"), 4),
                -p.get("confidence", 50.0),
                -p.get("end_bar_idx", 0),
            )
        )
        return active_patterns

    # -------------------------------------------------------------------------
    # 1. BULL / BEAR FLAGS & BULLISH / BEARISH PENNANTS
    # -------------------------------------------------------------------------
    def _detect_flags_and_pennants(
        self,
        swings: List[Dict[str, Any]],
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        n_bars = len(df)
        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        best_pat = None
        best_score = -1e9

        # Scan most recent consolidation windows ending within max_age
        for cons_end in range(n_bars - 1, max(24, n_bars - cfg["max_age"]) - 1, -1):
            for cons_len in (10, 14, 18, 22):
                cons_start = cons_end - cons_len
                if cons_start < 12:
                    continue

                # Search flagpole ending cleanly at cons_start (4 to 18 bars) with directional efficiency
                best_bull_pole = None
                best_bear_pole = None
                for pole_len in range(4, 19):
                    pole_start = cons_start - pole_len
                    if pole_start < 0:
                        break
                    pole_lo = float(np.min(lows[pole_start : cons_start + 1]))
                    pole_hi = float(np.max(highs[pole_start : cons_start + 1]))
                    pole_span = max(1.0, pole_hi - pole_lo)
                    gain = float(highs[cons_start] - pole_lo)
                    drop = float(pole_hi - lows[cons_start])
                    net_c = float(closes[cons_start] - closes[pole_start])

                    if (
                        gain >= 3.2 * atr
                        and net_c >= 0.50 * gain
                        and float(np.argmin(lows[pole_start : cons_start + 1])) <= pole_len * 0.40
                        and float(np.argmax(highs[pole_start : cons_start + 1])) >= pole_len * 0.70
                    ):
                        if best_bull_pole is None or gain > best_bull_pole[1]:
                            best_bull_pole = (pole_start, gain, pole_lo, float(highs[cons_start]))

                    if (
                        drop >= 3.2 * atr
                        and (-net_c) >= 0.50 * drop
                        and float(np.argmax(highs[pole_start : cons_start + 1])) <= pole_len * 0.40
                        and float(np.argmin(lows[pole_start : cons_start + 1])) >= pole_len * 0.70
                    ):
                        if best_bear_pole is None or drop > best_bear_pole[1]:
                            best_bear_pole = (pole_start, drop, pole_hi, float(lows[cons_start]))

                if not best_bull_pole and not best_bear_pole:
                    continue

                seg_h = highs[cons_start : cons_end + 1]
                seg_l = lows[cons_start : cons_end + 1]
                cons_hi = float(np.max(seg_h))
                cons_lo = float(np.min(seg_l))
                cons_range = cons_hi - cons_lo
                if cons_range < 1.2 * atr:
                    continue

                # Require genuine back-and-forth consolidation (>= 3 directional reversals inside flag/pennant)
                seg_c = closes[cons_start : cons_end + 1]
                reversals = 0
                cur_dir = 0
                anchor_c = float(seg_c[0])
                step_thr = max(0.35 * atr, 0.22 * cons_range)
                for val_c in seg_c[1:]:
                    val_c = float(val_c)
                    if cur_dir >= 0 and (anchor_c - val_c) >= step_thr:
                        reversals += 1
                        cur_dir = -1
                        anchor_c = val_c
                    elif cur_dir <= 0 and (val_c - anchor_c) >= step_thr:
                        reversals += 1
                        cur_dir = 1
                        anchor_c = val_c
                    elif (cur_dir == 1 and val_c > anchor_c) or (cur_dir == -1 and val_c < anchor_c):
                        anchor_c = val_c
                if reversals < 3:
                    continue

                # Fit upper/lower envelope through local extremes in left/right halves
                mid = (cons_len + 1) // 2
                x1_h = cons_start + int(np.argmax(seg_h[:mid]))
                x2_h = cons_start + mid + int(np.argmax(seg_h[mid:]))
                x1_l = cons_start + int(np.argmin(seg_l[:mid]))
                x2_l = cons_start + mid + int(np.argmin(seg_l[mid:]))
                if x2_h - x1_h < 3 or x2_l - x1_l < 3:
                    continue

                sh = (highs[x2_h] - highs[x1_h]) / (x2_h - x1_h)
                ih = highs[x1_h] - sh * x1_h
                sl = (lows[x2_l] - lows[x1_l]) / (x2_l - x1_l)
                il = lows[x1_l] - sl * x1_l

                upper_fn = lambda b, _s=sh, _i=ih: _s * b + _i
                lower_fn = lambda b, _s=sl, _i=il: _s * b + _i
                if not self._containment_ok(
                    closes, cons_start, cons_end, upper_fn, lower_fn, atr,
                    max_outside_ratio=0.08, highs=highs, lows=lows
                ):
                    continue

                drift_h = sh * cons_len
                drift_l = sl * cons_len
                w_start = upper_fn(cons_start) - lower_fn(cons_start)
                w_end = upper_fn(cons_end) - lower_fn(cons_end)
                if w_start <= 0 or w_end <= 0:
                    continue

                is_parallel = abs(drift_h - drift_l) <= max(0.35 * atr, 0.30 * cons_range)
                is_converging = (drift_h < -0.35 * atr and drift_l > 0.35 * atr and w_end <= 0.68 * w_start)

                if best_bull_pole:
                    p_start, pole_gain, pole_lo, pole_hi = best_bull_pole
                    retrace = (pole_hi - cons_lo) / max(1.0, pole_gain)
                    if cons_range <= 0.48 * pole_gain and retrace <= 0.45:
                        pat_name = None
                        pat_type = None
                        if is_parallel and drift_h <= 0.12 * atr and drift_l <= 0.12 * atr and drift_h >= -0.9 * cons_range:
                            pat_name, pat_type = "Bull Flag", "flag"
                        elif is_converging:
                            pat_name, pat_type = "Bullish Pennant", "pennant"

                        if pat_name:
                            bo_bar, _ = self._scan_breakout_bar(
                                closes, cons_end + 1, n_bars, upper_fn, lower_fn, True, False, min_margin=bo_margin
                            )
                            check_until = bo_bar if bo_bar is not None else n_bars
                            if self._has_opposite_break(closes, cons_end + 1, check_until, True, upper_fn, lower_fn, 0.40 * atr):
                                pat_name = None
                            elif bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                                pat_name = None

                        if pat_name:
                            ref_b = bo_bar if bo_bar is not None else cur_bar
                            entry = round(upper_fn(ref_b), 1)
                            status = self._trigger_status(bo_bar, cur_price, entry, cons_range, atr, "TESTING_TRIGGER")
                            target, stop, rr = self._build_trade_levels(True, entry, pole_gain * 0.75, atr, lower_fn(cons_end), target_mult=0.9, max_sl_mult=0.45)
                            box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else cons_end])
                            ext_b = min(n_bars - 1, cons_end + 6)
                            score = (100.0 if bo_bar is not None else 60.0) + reversals * 2.0 - (cur_bar - cons_end) * 0.5
                            if score > best_score:
                                best_score = score
                                best_pat = {
                                    "id": f"pat_{pat_type}_bull_{cons_start}_{cons_end}",
                                    "name": pat_name,
                                    "type": pat_type,
                                    "direction": "BUY (CALL)",
                                    "timeframe": timeframe,
                                    "status": status,
                                    "entry_price": entry,
                                    "target_price": target,
                                    "stop_loss": stop,
                                    "risk_reward": f"1 : {rr}",
                                    "span_str": self._format_span(df.index[p_start], df.index[cons_end]),
                                    "end_bar_idx": cons_end,
                                    "breakout_bar_idx": bo_bar,
                                    "confidence": 88.0 if bo_bar is not None else 78.0,
                                    "points": [
                                        {"label": "Pole Base", "time": _to_unix_sec(df.index[p_start]), "price": round(pole_lo, 2)},
                                        {"label": "Pole Top", "time": _to_unix_sec(df.index[cons_start]), "price": round(pole_hi, 2)},
                                        {"label": "Flag End", "time": _to_unix_sec(df.index[cons_end]), "price": round(upper_fn(cons_end), 2)},
                                    ],
                                    "drawing_shapes": [
                                        {"id": f"{pat_type}_{cons_start}_pole", "type": "line", "time1": _to_unix_sec(df.index[p_start]), "price1": round(pole_lo, 2), "time2": _to_unix_sec(df.index[cons_start]), "price2": round(pole_hi, 2), "color": "#22c55e", "width": "3", "remark": f"{pat_name} Pole (+{pole_gain:.0f} pts)"},
                                        {"id": f"{pat_type}_{cons_start}_up", "type": "line", "time1": _to_unix_sec(df.index[cons_start]), "price1": round(upper_fn(cons_start), 2), "time2": _to_unix_sec(df.index[ext_b]), "price2": round(upper_fn(ext_b), 2), "color": "#4ade80", "width": "2", "remark": f"{pat_name} Resistance"},
                                        {"id": f"{pat_type}_{cons_start}_lo", "type": "line", "time1": _to_unix_sec(df.index[cons_start]), "price1": round(lower_fn(cons_start), 2), "time2": _to_unix_sec(df.index[ext_b]), "price2": round(lower_fn(ext_b), 2), "color": "#4ade80", "width": "2", "remark": f"{pat_name} Support"},
                                        {"id": f"{pat_type}_{cons_start}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#22c55e", "direction": "BUY (CALL)", "remark": f"AI {pat_name}"},
                                    ],
                                }

                if best_bear_pole:
                    p_start, pole_drop, pole_hi, pole_lo = best_bear_pole
                    retrace = (cons_hi - pole_lo) / max(1.0, pole_drop)
                    if cons_range <= 0.48 * pole_drop and retrace <= 0.45:
                        pat_name = None
                        pat_type = None
                        if is_parallel and drift_h >= -0.12 * atr and drift_l >= -0.12 * atr and drift_l <= 0.9 * cons_range:
                            pat_name, pat_type = "Bear Flag", "flag"
                        elif is_converging:
                            pat_name, pat_type = "Bearish Pennant", "pennant"

                        if pat_name:
                            bo_bar, _ = self._scan_breakout_bar(
                                closes, cons_end + 1, n_bars, upper_fn, lower_fn, False, True, min_margin=bo_margin
                            )
                            check_until = bo_bar if bo_bar is not None else n_bars
                            if self._has_opposite_break(closes, cons_end + 1, check_until, False, upper_fn, lower_fn, 0.40 * atr):
                                pat_name = None
                            elif bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                                pat_name = None

                        if pat_name:
                            ref_b = bo_bar if bo_bar is not None else cur_bar
                            entry = round(lower_fn(ref_b), 1)
                            status = self._trigger_status(bo_bar, cur_price, entry, cons_range, atr, "TESTING_TRIGGER")
                            target, stop, rr = self._build_trade_levels(False, entry, pole_drop * 0.75, atr, upper_fn(cons_end), target_mult=0.9, max_sl_mult=0.45)
                            box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else cons_end])
                            ext_b = min(n_bars - 1, cons_end + 6)
                            score = (100.0 if bo_bar is not None else 60.0) + reversals * 2.0 - (cur_bar - cons_end) * 0.5
                            if score > best_score:
                                best_score = score
                                best_pat = {
                                    "id": f"pat_{pat_type}_bear_{cons_start}_{cons_end}",
                                    "name": pat_name,
                                    "type": pat_type,
                                    "direction": "SELL (PUT)",
                                    "timeframe": timeframe,
                                    "status": status,
                                    "entry_price": entry,
                                    "target_price": target,
                                    "stop_loss": stop,
                                    "risk_reward": f"1 : {rr}",
                                    "span_str": self._format_span(df.index[p_start], df.index[cons_end]),
                                    "end_bar_idx": cons_end,
                                    "breakout_bar_idx": bo_bar,
                                    "confidence": 88.0 if bo_bar is not None else 78.0,
                                    "points": [
                                        {"label": "Pole Top", "time": _to_unix_sec(df.index[p_start]), "price": round(pole_hi, 2)},
                                        {"label": "Pole Base", "time": _to_unix_sec(df.index[cons_start]), "price": round(pole_lo, 2)},
                                        {"label": "Flag End", "time": _to_unix_sec(df.index[cons_end]), "price": round(lower_fn(cons_end), 2)},
                                    ],
                                    "drawing_shapes": [
                                        {"id": f"{pat_type}_{cons_start}_pole", "type": "line", "time1": _to_unix_sec(df.index[p_start]), "price1": round(pole_hi, 2), "time2": _to_unix_sec(df.index[cons_start]), "price2": round(pole_lo, 2), "color": "#ef4444", "width": "3", "remark": f"{pat_name} Pole (-{pole_drop:.0f} pts)"},
                                        {"id": f"{pat_type}_{cons_start}_up", "type": "line", "time1": _to_unix_sec(df.index[cons_start]), "price1": round(upper_fn(cons_start), 2), "time2": _to_unix_sec(df.index[ext_b]), "price2": round(upper_fn(ext_b), 2), "color": "#f87171", "width": "2", "remark": f"{pat_name} Resistance"},
                                        {"id": f"{pat_type}_{cons_start}_lo", "type": "line", "time1": _to_unix_sec(df.index[cons_start]), "price1": round(lower_fn(cons_start), 2), "time2": _to_unix_sec(df.index[ext_b]), "price2": round(lower_fn(ext_b), 2), "color": "#f87171", "width": "2", "remark": f"{pat_name} Support"},
                                        {"id": f"{pat_type}_{cons_start}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#ef4444", "direction": "SELL (PUT)", "remark": f"AI {pat_name}"},
                                    ],
                                }

        return [best_pat] if best_pat else []

    # -------------------------------------------------------------------------
    # 2. HEAD & SHOULDERS / INVERSE HEAD & SHOULDERS
    # -------------------------------------------------------------------------
    def _detect_head_and_shoulders(
        self,
        swings: List[Dict[str, Any]],
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        self._current_htf_trend = htf_trend
        patterns: List[Dict[str, Any]] = []
        n_swings = len(swings)
        if n_swings < 5:
            return patterns

        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        n_bars = len(df)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        for start in range(max(0, n_swings - 18), n_swings - 4):
            s1, s2, s3, s4, s5 = swings[start : start + 5]
            if (cur_bar - s5["bar_idx"]) > cfg["max_age"] + 10:
                continue

            # Standard Head & Shoulders (Bearish Top Reversal)
            if s1["type"] == "H" and s2["type"] == "L" and s3["type"] == "H" and s4["type"] == "L" and s5["type"] == "H":
                ls, t1, head, t2, rs = s1, s2, s3, s4, s5
                head_height = head["price"] - max(t1["price"], t2["price"])
                if head_height < 2.2 * atr:
                    continue
                if (head["price"] - max(ls["price"], rs["price"])) < max(0.85 * atr, 0.22 * head_height):
                    continue
                if abs(ls["price"] - rs["price"]) / head_height > 0.35:
                    continue
                if abs(t1["price"] - t2["price"]) / head_height > 0.42:
                    continue
                w_left = max(1, head["bar_idx"] - ls["bar_idx"])
                w_right = max(1, rs["bar_idx"] - head["bar_idx"])
                if max(w_left, w_right) / min(w_left, w_right) > 2.6:
                    continue
                # Must be a TOP reversal after a genuine uptrend into the formation
                if self._prior_move(closes, highs, lows, ls["bar_idx"], 20) < 1.5 * atr:
                    continue

                slope = (t2["price"] - t1["price"]) / max(1, t2["bar_idx"] - t1["bar_idx"])
                if abs(slope * (t2["bar_idx"] - t1["bar_idx"])) > 0.45 * head_height:
                    continue

                neck_fn = lambda b, _t2=t2, _s=slope: _t2["price"] + _s * (b - _t2["bar_idx"])
                if any(closes[b] < neck_fn(b) - 0.45 * atr for b in range(t1["bar_idx"], rs["bar_idx"] + 1)):
                    continue
                # No candle inside formation or after head exceeds Head
                if any(highs[b] > head["price"] + 0.25 * atr for b in range(ls["bar_idx"], n_bars) if b != head["bar_idx"]):
                    continue

                bo_bar, _ = self._scan_breakout_bar(
                    closes, rs["bar_idx"] + 1, n_bars, lambda b: 1e9, neck_fn, False, True, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue
                # Invalidation: if before breakout price rallies decisively above Right Shoulder, pattern fails
                check_end = bo_bar if bo_bar is not None else n_bars
                if any(closes[b] > rs["price"] + 0.45 * atr for b in range(rs["bar_idx"] + 1, check_end)):
                    continue

                ref_b = bo_bar if bo_bar is not None else cur_bar
                entry = round(neck_fn(ref_b), 1)
                if bo_bar is None and abs(cur_price - entry) > 1.45 * head_height:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, head_height, atr, "TESTING_NECKLINE")
                target, stop, rr = self._build_trade_levels(False, entry, head_height, atr, rs["price"], target_mult=0.90, max_sl_mult=0.40)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else rs["bar_idx"]])
                ext_b = min(n_bars - 1, max(rs["bar_idx"] + 12, bo_bar + 4 if bo_bar is not None else rs["bar_idx"] + 12))

                patterns.append({
                    "id": f"pat_hns_{rs['bar_idx']}",
                    "name": "Head & Shoulders",
                    "type": "head_and_shoulders",
                    "direction": "SELL (PUT)",
                    "timeframe": timeframe,
                    "status": status,
                    "entry_price": entry,
                    "target_price": target,
                    "stop_loss": stop,
                    "risk_reward": f"1 : {rr}",
                    "span_str": self._format_span(ls["time_raw"], rs["time_raw"]),
                    "end_bar_idx": rs["bar_idx"],
                    "breakout_bar_idx": bo_bar,
                    "confidence": 90.0 if bo_bar is not None else 77.0,
                    "points": [
                        {"label": "Left Shoulder", "time": ls["time"], "price": ls["price"]},
                        {"label": "Head", "time": head["time"], "price": head["price"]},
                        {"label": "Right Shoulder", "time": rs["time"], "price": rs["price"]},
                    ],
                    "drawing_shapes": [
                        {"id": f"hns_{ls['bar_idx']}_1", "type": "line", "time1": ls["time"], "price1": ls["price"], "time2": t1["time"], "price2": t1["price"], "color": "#f87171", "width": "2", "remark": "H&S Left Shoulder"},
                        {"id": f"hns_{ls['bar_idx']}_2", "type": "line", "time1": t1["time"], "price1": t1["price"], "time2": head["time"], "price2": head["price"], "color": "#f87171", "width": "2", "remark": "H&S Head Rise"},
                        {"id": f"hns_{ls['bar_idx']}_3", "type": "line", "time1": head["time"], "price1": head["price"], "time2": t2["time"], "price2": t2["price"], "color": "#f87171", "width": "2", "remark": "H&S Head Drop"},
                        {"id": f"hns_{ls['bar_idx']}_4", "type": "line", "time1": t2["time"], "price1": t2["price"], "time2": rs["time"], "price2": rs["price"], "color": "#f87171", "width": "2", "remark": "H&S Right Shoulder"},
                        {"id": f"hns_{ls['bar_idx']}_neck", "type": "line", "time1": t1["time"], "price1": t1["price"], "time2": _to_unix_sec(df.index[ext_b]), "price2": round(neck_fn(ext_b), 2), "color": "#ef4444", "width": "3", "remark": "H&S Neckline"},
                        {"id": f"hns_{ls['bar_idx']}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#ef4444", "direction": "SELL (PUT)", "remark": "AI Head & Shoulders"},
                    ],
                })

            # Inverse Head & Shoulders (Bullish Bottom Reversal)
            elif s1["type"] == "L" and s2["type"] == "H" and s3["type"] == "L" and s4["type"] == "H" and s5["type"] == "L":
                ls, p1, head, p2, rs = s1, s2, s3, s4, s5
                head_depth = min(p1["price"], p2["price"]) - head["price"]
                if head_depth < 2.2 * atr:
                    continue
                if (min(ls["price"], rs["price"]) - head["price"]) < max(0.85 * atr, 0.22 * head_depth):
                    continue
                if abs(ls["price"] - rs["price"]) / head_depth > 0.35:
                    continue
                if abs(p1["price"] - p2["price"]) / head_depth > 0.42:
                    continue
                w_left = max(1, head["bar_idx"] - ls["bar_idx"])
                w_right = max(1, rs["bar_idx"] - head["bar_idx"])
                if max(w_left, w_right) / min(w_left, w_right) > 2.6:
                    continue
                if self._prior_move(closes, highs, lows, ls["bar_idx"], 20) > -1.5 * atr:
                    continue

                slope = (p2["price"] - p1["price"]) / max(1, p2["bar_idx"] - p1["bar_idx"])
                if abs(slope * (p2["bar_idx"] - p1["bar_idx"])) > 0.45 * head_depth:
                    continue

                neck_fn = lambda b, _p2=p2, _s=slope: _p2["price"] + _s * (b - _p2["bar_idx"])
                if any(closes[b] > neck_fn(b) + 0.45 * atr for b in range(p1["bar_idx"], rs["bar_idx"] + 1)):
                    continue
                if any(lows[b] < head["price"] - 0.25 * atr for b in range(ls["bar_idx"], n_bars) if b != head["bar_idx"]):
                    continue

                bo_bar, _ = self._scan_breakout_bar(
                    closes, rs["bar_idx"] + 1, n_bars, neck_fn, lambda b: -1e9, True, False, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue
                check_end = bo_bar if bo_bar is not None else n_bars
                if any(closes[b] < rs["price"] - 0.45 * atr for b in range(rs["bar_idx"] + 1, check_end)):
                    continue

                ref_b = bo_bar if bo_bar is not None else cur_bar
                entry = round(neck_fn(ref_b), 1)
                if bo_bar is None and abs(cur_price - entry) > 1.45 * head_depth:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, head_depth, atr, "TESTING_NECKLINE")
                target, stop, rr = self._build_trade_levels(True, entry, head_depth, atr, rs["price"], target_mult=0.90, max_sl_mult=0.40)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else rs["bar_idx"]])
                ext_b = min(n_bars - 1, max(rs["bar_idx"] + 12, bo_bar + 4 if bo_bar is not None else rs["bar_idx"] + 12))

                patterns.append({
                    "id": f"pat_inv_hns_{rs['bar_idx']}",
                    "name": "Inverted Head & Shoulders",
                    "type": "head_and_shoulders",
                    "direction": "BUY (CALL)",
                    "timeframe": timeframe,
                    "status": status,
                    "entry_price": entry,
                    "target_price": target,
                    "stop_loss": stop,
                    "risk_reward": f"1 : {rr}",
                    "span_str": self._format_span(ls["time_raw"], rs["time_raw"]),
                    "end_bar_idx": rs["bar_idx"],
                    "breakout_bar_idx": bo_bar,
                    "confidence": 90.0 if bo_bar is not None else 77.0,
                    "points": [
                        {"label": "Left Shoulder", "time": ls["time"], "price": ls["price"]},
                        {"label": "Head", "time": head["time"], "price": head["price"]},
                        {"label": "Right Shoulder", "time": rs["time"], "price": rs["price"]},
                    ],
                    "drawing_shapes": [
                        {"id": f"ihns_{ls['bar_idx']}_1", "type": "line", "time1": ls["time"], "price1": ls["price"], "time2": p1["time"], "price2": p1["price"], "color": "#4ade80", "width": "2", "remark": "Inv H&S Left Shoulder"},
                        {"id": f"ihns_{ls['bar_idx']}_2", "type": "line", "time1": p1["time"], "price1": p1["price"], "time2": head["time"], "price2": head["price"], "color": "#4ade80", "width": "2", "remark": "Inv H&S Head"},
                        {"id": f"ihns_{ls['bar_idx']}_3", "type": "line", "time1": head["time"], "price1": head["price"], "time2": p2["time"], "price2": p2["price"], "color": "#4ade80", "width": "2", "remark": "Inv H&S Head Recovery"},
                        {"id": f"ihns_{ls['bar_idx']}_4", "type": "line", "time1": p2["time"], "price1": p2["price"], "time2": rs["time"], "price2": rs["price"], "color": "#4ade80", "width": "2", "remark": "Inv H&S Right Shoulder"},
                        {"id": f"ihns_{ls['bar_idx']}_neck", "type": "line", "time1": p1["time"], "price1": p1["price"], "time2": _to_unix_sec(df.index[ext_b]), "price2": round(neck_fn(ext_b), 2), "color": "#22c55e", "width": "3", "remark": "Inv H&S Neckline"},
                        {"id": f"ihns_{ls['bar_idx']}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#22c55e", "direction": "BUY (CALL)", "remark": "AI Inverted H&S"},
                    ],
                })
        return patterns

    # -------------------------------------------------------------------------
    # 3. TRIPLE TOP & TRIPLE BOTTOM
    # -------------------------------------------------------------------------
    def _detect_triple_tops_bottoms(
        self,
        swings: List[Dict[str, Any]],
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        self._current_htf_trend = htf_trend
        patterns: List[Dict[str, Any]] = []
        n_swings = len(swings)
        if n_swings < 5:
            return patterns

        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        n_bars = len(df)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        for start in range(max(0, n_swings - 18), n_swings - 4):
            s1, s2, s3, s4, s5 = swings[start : start + 5]
            if (cur_bar - s5["bar_idx"]) > cfg["max_age"] + 8:
                continue

            # Bearish Triple Top: H -> L -> H -> L -> H
            if s1["type"] == "H" and s2["type"] == "L" and s3["type"] == "H" and s4["type"] == "L" and s5["type"] == "H":
                p1, v1, p2, v2, p3 = s1, s2, s3, s4, s5
                top_max = max(p1["price"], p2["price"], p3["price"])
                top_min = min(p1["price"], p2["price"], p3["price"])
                bot_min = min(v1["price"], v2["price"])
                height = top_min - bot_min
                if height < 2.2 * atr:
                    continue
                if (top_max - top_min) > min(1.3 * atr, 0.18 * height):
                    continue
                if abs(v1["price"] - v2["price"]) > min(1.3 * atr, 0.25 * height):
                    continue
                if (p3["bar_idx"] - p1["bar_idx"]) < 14:
                    continue
                gap1 = max(1, p2["bar_idx"] - p1["bar_idx"])
                gap2 = max(1, p3["bar_idx"] - p2["bar_idx"])
                if max(gap1, gap2) / min(gap1, gap2) > 2.8:
                    continue
                pre_s0 = max(0, p1["bar_idx"] - 24)
                if self._prior_move(closes, highs, lows, p1["bar_idx"], 24) < 1.6 * atr:
                    continue
                if p1["bar_idx"] > pre_s0 and float(np.max(highs[pre_s0 : p1["bar_idx"]])) > top_max + 0.45 * atr:
                    continue
                if any(closes[b] > top_max + 0.35 * atr or highs[b] > top_max + 0.80 * atr for b in range(p1["bar_idx"], n_bars)):
                    continue

                neckline = bot_min
                bo_bar, _ = self._scan_breakout_bar(
                    closes, p3["bar_idx"] + 1, n_bars, lambda b: 1e9, lambda b: neckline, False, True, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue

                entry = round(neckline, 1)
                if bo_bar is None and abs(cur_price - entry) > 1.45 * height:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, height, atr, "TESTING_NECKLINE")
                target, stop, rr = self._build_trade_levels(False, entry, height, atr, top_max, target_mult=0.90, max_sl_mult=0.38)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else p3["bar_idx"]])
                ext_t = _to_unix_sec(df.index[min(n_bars - 1, max(p3["bar_idx"] + 12, bo_bar + 4 if bo_bar is not None else p3["bar_idx"] + 12))])
                top_avg = round((p1["price"] + p2["price"] + p3["price"]) / 3.0, 2)

                patterns.append({
                    "id": f"pat_ttop_{p3['bar_idx']}",
                    "name": "Bearish Triple Top",
                    "type": "triple_top_bottom",
                    "direction": "SELL (PUT)",
                    "timeframe": timeframe,
                    "status": status,
                    "entry_price": entry,
                    "target_price": target,
                    "stop_loss": stop,
                    "risk_reward": f"1 : {rr}",
                    "span_str": self._format_span(p1["time_raw"], p3["time_raw"]),
                    "end_bar_idx": p3["bar_idx"],
                    "breakout_bar_idx": bo_bar,
                    "confidence": 89.0 if bo_bar is not None else 77.0,
                    "points": [
                        {"label": "Top 1", "time": p1["time"], "price": p1["price"]},
                        {"label": "Top 2", "time": p2["time"], "price": p2["price"]},
                        {"label": "Top 3", "time": p3["time"], "price": p3["price"]},
                    ],
                    "drawing_shapes": [
                        {"id": f"tt_{p1['bar_idx']}_res", "type": "line", "time1": p1["time"], "price1": top_avg, "time2": ext_t, "price2": top_avg, "color": "#ef4444", "width": "2", "remark": "Triple Top Resistance"},
                        {"id": f"tt_{p1['bar_idx']}_neck", "type": "line", "time1": v1["time"], "price1": round(neckline, 2), "time2": ext_t, "price2": round(neckline, 2), "color": "#f87171", "width": "3", "remark": f"Triple Top Support (₹{entry})"},
                        {"id": f"tt_{p1['bar_idx']}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#ef4444", "direction": "SELL (PUT)", "remark": "AI Bearish Triple Top"},
                    ],
                })

            # Bullish Triple Bottom: L -> H -> L -> H -> L
            elif s1["type"] == "L" and s2["type"] == "H" and s3["type"] == "L" and s4["type"] == "H" and s5["type"] == "L":
                t1, p1, t2, p2, t3 = s1, s2, s3, s4, s5
                bot_min = min(t1["price"], t2["price"], t3["price"])
                bot_max = max(t1["price"], t2["price"], t3["price"])
                top_max = max(p1["price"], p2["price"])
                height = top_max - bot_max
                if height < 2.2 * atr:
                    continue
                if (bot_max - bot_min) > min(1.3 * atr, 0.18 * height):
                    continue
                if abs(p1["price"] - p2["price"]) > min(1.3 * atr, 0.25 * height):
                    continue
                if (t3["bar_idx"] - t1["bar_idx"]) < 14:
                    continue
                gap1 = max(1, t2["bar_idx"] - t1["bar_idx"])
                gap2 = max(1, t3["bar_idx"] - t2["bar_idx"])
                if max(gap1, gap2) / min(gap1, gap2) > 2.8:
                    continue
                pre_s0 = max(0, t1["bar_idx"] - 24)
                if self._prior_move(closes, highs, lows, t1["bar_idx"], 24) > -1.6 * atr:
                    continue
                if t1["bar_idx"] > pre_s0 and float(np.min(lows[pre_s0 : t1["bar_idx"]])) < bot_min - 0.45 * atr:
                    continue
                if any(closes[b] < bot_min - 0.35 * atr or lows[b] < bot_min - 0.80 * atr for b in range(t1["bar_idx"], n_bars)):
                    continue

                neckline = top_max
                bo_bar, _ = self._scan_breakout_bar(
                    closes, t3["bar_idx"] + 1, n_bars, lambda b: neckline, lambda b: -1e9, True, False, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue

                entry = round(neckline, 1)
                if bo_bar is None and abs(cur_price - entry) > 1.45 * height:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, height, atr, "TESTING_NECKLINE")
                target, stop, rr = self._build_trade_levels(True, entry, height, atr, bot_min, target_mult=0.90, max_sl_mult=0.38)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else t3["bar_idx"]])
                ext_t = _to_unix_sec(df.index[min(n_bars - 1, max(t3["bar_idx"] + 12, bo_bar + 4 if bo_bar is not None else t3["bar_idx"] + 12))])
                bot_avg = round((t1["price"] + t2["price"] + t3["price"]) / 3.0, 2)

                patterns.append({
                    "id": f"pat_tbot_{t3['bar_idx']}",
                    "name": "Bullish Triple Bottom",
                    "type": "triple_top_bottom",
                    "direction": "BUY (CALL)",
                    "timeframe": timeframe,
                    "status": status,
                    "entry_price": entry,
                    "target_price": target,
                    "stop_loss": stop,
                    "risk_reward": f"1 : {rr}",
                    "span_str": self._format_span(t1["time_raw"], t3["time_raw"]),
                    "end_bar_idx": t3["bar_idx"],
                    "breakout_bar_idx": bo_bar,
                    "confidence": 89.0 if bo_bar is not None else 77.0,
                    "points": [
                        {"label": "Bottom 1", "time": t1["time"], "price": t1["price"]},
                        {"label": "Bottom 2", "time": t2["time"], "price": t2["price"]},
                        {"label": "Bottom 3", "time": t3["time"], "price": t3["price"]},
                    ],
                    "drawing_shapes": [
                        {"id": f"tb_{t1['bar_idx']}_sup", "type": "line", "time1": t1["time"], "price1": bot_avg, "time2": ext_t, "price2": bot_avg, "color": "#22c55e", "width": "2", "remark": "Triple Bottom Support"},
                        {"id": f"tb_{t1['bar_idx']}_neck", "type": "line", "time1": p1["time"], "price1": round(neckline, 2), "time2": ext_t, "price2": round(neckline, 2), "color": "#4ade80", "width": "3", "remark": f"Triple Bottom Neckline (₹{entry})"},
                        {"id": f"tb_{t1['bar_idx']}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#22c55e", "direction": "BUY (CALL)", "remark": "AI Bullish Triple Bottom"},
                    ],
                })
        return patterns

    # -------------------------------------------------------------------------
    # 4. DOUBLE TOP (M) & DOUBLE BOTTOM (W)
    # -------------------------------------------------------------------------
    def _detect_double_tops_bottoms(
        self,
        swings: List[Dict[str, Any]],
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        self._current_htf_trend = htf_trend
        patterns: List[Dict[str, Any]] = []
        n_swings = len(swings)
        if n_swings < 3:
            return patterns

        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        n_bars = len(df)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        for i in range(max(0, n_swings - 12), n_swings - 2):
            s1, s2, s3 = swings[i : i + 3]
            if (cur_bar - s3["bar_idx"]) > cfg["max_age"] + 6:
                continue
            if (s3["bar_idx"] - s1["bar_idx"]) < 10:
                continue

            # Double Top (M): H -> L -> H
            if s1["type"] == "H" and s2["type"] == "L" and s3["type"] == "H":
                valley_depth = min(s1["price"], s3["price"]) - s2["price"]
                top_diff = abs(s1["price"] - s3["price"])
                if valley_depth < 2.2 * atr:
                    continue
                if top_diff > min(1.0 * atr, 0.18 * valley_depth):
                    continue
                pre_s0 = max(0, s1["bar_idx"] - 22)
                if self._prior_move(closes, highs, lows, s1["bar_idx"], 22) < 1.5 * atr:
                    continue
                top_max = max(s1["price"], s3["price"])
                if s1["bar_idx"] > pre_s0 and float(np.max(highs[pre_s0 : s1["bar_idx"]])) > top_max + 0.45 * atr:
                    continue
                if any(closes[b] > top_max + 0.35 * atr or highs[b] > top_max + 0.75 * atr for b in range(s1["bar_idx"], n_bars)):
                    continue

                neckline = s2["price"]
                bo_bar, _ = self._scan_breakout_bar(
                    closes, s3["bar_idx"] + 1, n_bars, lambda b: 1e9, lambda b: neckline, False, True, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue

                entry = round(neckline, 1)
                if bo_bar is None and abs(cur_price - entry) > 1.45 * valley_depth:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, valley_depth, atr, "TESTING_NECKLINE")
                target, stop, rr = self._build_trade_levels(False, entry, valley_depth, atr, top_max, target_mult=0.88, max_sl_mult=0.38)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else s3["bar_idx"]])
                ext_t = _to_unix_sec(df.index[min(n_bars - 1, max(s3["bar_idx"] + 12, bo_bar + 4 if bo_bar is not None else s3["bar_idx"] + 12))])

                patterns.append({
                    "id": f"pat_dt_{s1['bar_idx']}_{s3['bar_idx']}",
                    "name": "Double Top (M)",
                    "type": "double_top_bottom",
                    "direction": "SELL (PUT)",
                    "timeframe": timeframe,
                    "status": status,
                    "entry_price": entry,
                    "target_price": target,
                    "stop_loss": stop,
                    "risk_reward": f"1 : {rr}",
                    "span_str": self._format_span(s1["time_raw"], s3["time_raw"]),
                    "end_bar_idx": s3["bar_idx"],
                    "breakout_bar_idx": bo_bar,
                    "confidence": 85.0 if bo_bar is not None else 73.0,
                    "points": [
                        {"label": "Peak 1", "time": s1["time"], "price": s1["price"]},
                        {"label": "Neckline", "time": s2["time"], "price": s2["price"]},
                        {"label": "Peak 2", "time": s3["time"], "price": s3["price"]},
                    ],
                    "drawing_shapes": [
                        {"id": f"dt_{s1['bar_idx']}_res", "type": "line", "time1": s1["time"], "price1": s1["price"], "time2": s3["time"], "price2": s3["price"], "color": "#ef4444", "width": "2", "remark": "Double Top Resistance"},
                        {"id": f"dt_{s1['bar_idx']}_neck", "type": "line", "time1": s2["time"], "price1": round(neckline, 2), "time2": ext_t, "price2": round(neckline, 2), "color": "#f87171", "width": "2", "remark": f"Neckline (₹{entry})"},
                        {"id": f"dt_{s1['bar_idx']}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#ef4444", "direction": "SELL (PUT)", "remark": "AI Double Top"},
                    ],
                })

            # Double Bottom (W): L -> H -> L
            elif s1["type"] == "L" and s2["type"] == "H" and s3["type"] == "L":
                peak_height = s2["price"] - max(s1["price"], s3["price"])
                bot_diff = abs(s1["price"] - s3["price"])
                if peak_height < 2.2 * atr:
                    continue
                if bot_diff > min(1.0 * atr, 0.18 * peak_height):
                    continue
                pre_s0 = max(0, s1["bar_idx"] - 22)
                if self._prior_move(closes, highs, lows, s1["bar_idx"], 22) > -1.5 * atr:
                    continue
                bot_min = min(s1["price"], s3["price"])
                if s1["bar_idx"] > pre_s0 and float(np.min(lows[pre_s0 : s1["bar_idx"]])) < bot_min - 0.45 * atr:
                    continue
                if any(closes[b] < bot_min - 0.35 * atr or lows[b] < bot_min - 0.75 * atr for b in range(s1["bar_idx"], n_bars)):
                    continue

                neckline = s2["price"]
                bo_bar, _ = self._scan_breakout_bar(
                    closes, s3["bar_idx"] + 1, n_bars, lambda b: neckline, lambda b: -1e9, True, False, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue

                entry = round(neckline, 1)
                if bo_bar is None and abs(cur_price - entry) > 1.45 * peak_height:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, peak_height, atr, "TESTING_NECKLINE")
                target, stop, rr = self._build_trade_levels(True, entry, peak_height, atr, bot_min, target_mult=0.88, max_sl_mult=0.38)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else s3["bar_idx"]])
                ext_t = _to_unix_sec(df.index[min(n_bars - 1, max(s3["bar_idx"] + 12, bo_bar + 4 if bo_bar is not None else s3["bar_idx"] + 12))])

                patterns.append({
                    "id": f"pat_db_{s1['bar_idx']}_{s3['bar_idx']}",
                    "name": "Double Bottom (W)",
                    "type": "double_top_bottom",
                    "direction": "BUY (CALL)",
                    "timeframe": timeframe,
                    "status": status,
                    "entry_price": entry,
                    "target_price": target,
                    "stop_loss": stop,
                    "risk_reward": f"1 : {rr}",
                    "span_str": self._format_span(s1["time_raw"], s3["time_raw"]),
                    "end_bar_idx": s3["bar_idx"],
                    "breakout_bar_idx": bo_bar,
                    "confidence": 85.0 if bo_bar is not None else 73.0,
                    "points": [
                        {"label": "Bottom 1", "time": s1["time"], "price": s1["price"]},
                        {"label": "Neckline", "time": s2["time"], "price": s2["price"]},
                        {"label": "Bottom 2", "time": s3["time"], "price": s3["price"]},
                    ],
                    "drawing_shapes": [
                        {"id": f"db_{s1['bar_idx']}_sup", "type": "line", "time1": s1["time"], "price1": s1["price"], "time2": s3["time"], "price2": s3["price"], "color": "#22c55e", "width": "2", "remark": "Double Bottom Support"},
                        {"id": f"db_{s1['bar_idx']}_neck", "type": "line", "time1": s2["time"], "price1": round(neckline, 2), "time2": ext_t, "price2": round(neckline, 2), "color": "#4ade80", "width": "2", "remark": f"Neckline (₹{entry})"},
                        {"id": f"db_{s1['bar_idx']}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#22c55e", "direction": "BUY (CALL)", "remark": "AI Double Bottom"},
                    ],
                })
        return patterns

    # -------------------------------------------------------------------------
    # 5. TRIANGLES, WEDGES, CHANNELS, EXPANDING TRIANGLES & RECTANGLES
    # -------------------------------------------------------------------------
    def _detect_triangles_wedges_channels_rects(
        self,
        swings: List[Dict[str, Any]],
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        n_bars = len(df)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        if len(swings) < 5:
            return []

        best_pat = None
        best_score = -1e9

        for end_idx in range(len(swings) - 1, 3, -1):
            for count in (6, 5):
                start_idx = end_idx - count + 1
                if start_idx < 0:
                    continue
                sub = swings[start_idx : end_idx + 1]
                pat_start = sub[0]["bar_idx"]
                pat_end = sub[-1]["bar_idx"]
                span = pat_end - pat_start
                if span < 14 or (cur_bar - pat_end) > cfg["max_age"] + 6:
                    continue

                hi_pts = [s for s in sub if s["type"] == "H"]
                lo_pts = [s for s in sub if s["type"] == "L"]
                if len(hi_pts) < 2 or len(lo_pts) < 2 or len(hi_pts) + len(lo_pts) < 5:
                    continue

                sh, ih, res_h = self._line_fit(hi_pts, is_upper=True)
                sl, il, res_l = self._line_fit(lo_pts, is_upper=False)

                upper_fn = lambda b, _s=sh, _i=ih: _s * b + _i
                lower_fn = lambda b, _s=sl, _i=il: _s * b + _i

                w_start = upper_fn(pat_start) - lower_fn(pat_start)
                w_end = upper_fn(pat_end) - lower_fn(pat_end)
                avg_height = 0.5 * (w_start + w_end)
                if avg_height < 2.2 * atr or w_start <= 0 or w_end <= 0:
                    continue

                # Line fit strictness vs both ATR and pattern height
                max_res = min(0.45 * atr, 0.14 * avg_height)
                if res_h > max_res or res_l > max_res:
                    continue

                if not self._containment_ok(
                    closes, pat_start, pat_end, upper_fn, lower_fn, atr,
                    max_outside_ratio=0.07, highs=highs, lows=lows
                ):
                    continue

                drift_h = sh * span
                drift_l = sl * span
                flat_thresh = max(0.45 * atr, 0.12 * avg_height)
                slope_thresh = max(0.65 * atr, 0.18 * avg_height)
                prior = self._prior_move(closes, highs, lows, pat_start, 20)

                h_flat = abs(drift_h) <= flat_thresh
                l_flat = abs(drift_l) <= flat_thresh
                h_up = drift_h > slope_thresh
                h_down = drift_h < -slope_thresh
                l_up = drift_l > slope_thresh
                l_down = drift_l < -slope_thresh
                converging = (w_end <= 0.74 * w_start) and (sh < sl)
                diverging = (w_end >= 1.35 * w_start) and (sh > sl)
                parallel = (not converging) and (not diverging) and abs(drift_h - drift_l) <= min(0.55 * atr, 0.22 * avg_height)

                # For converging shapes, verify projected apex sits cleanly ahead of pat_end
                if converging:
                    apex_bar = (il - ih) / (sh - sl)
                    if apex_bar <= pat_end or (apex_bar - pat_end) > 2.8 * span:
                        continue

                pat_name = None
                pat_type = None
                direction = None

                opens_arr = df["open"].values.astype(float)
                vols_arr = df["volume"].values.astype(float) if "volume" in df.columns else None
                htf_tr = getattr(self, "_current_htf_trend", "NEUTRAL")
                if h_flat and l_flat and parallel:
                    bo_bar_any, bo_dir = self._scan_breakout_bar(
                        closes, pat_end + 1, n_bars, upper_fn, lower_fn, True, True, min_margin=bo_margin,
                        opens=opens_arr, highs=highs, lows=lows, volumes=vols_arr, htf_trend=htf_tr,
                    )
                    if bo_dir == "BUY (CALL)" or (bo_dir is None and prior >= 0):
                        pat_name, pat_type, direction = "Bullish Rectangle", "rectangle", "BUY (CALL)"
                    else:
                        pat_name, pat_type, direction = "Bearish Rectangle", "rectangle", "SELL (PUT)"
                elif h_flat and l_up and converging:
                    pat_name, pat_type, direction = "Ascending Triangle", "triangle", "BUY (CALL)"
                elif l_flat and h_down and converging:
                    pat_name, pat_type, direction = "Descending Triangle", "triangle", "SELL (PUT)"
                elif h_down and l_up and converging:
                    bo_bar_any, bo_dir = self._scan_breakout_bar(
                        closes, pat_end + 1, n_bars, upper_fn, lower_fn, True, True, min_margin=bo_margin,
                        opens=opens_arr, highs=highs, lows=lows, volumes=vols_arr, htf_trend=htf_tr,
                    )
                    direction = bo_dir if bo_dir else ("BUY (CALL)" if prior >= 0 else "SELL (PUT)")
                    pat_name = "Bullish Symmetrical Triangle" if "BUY" in direction else "Bearish Symmetrical Triangle"
                    pat_type = "triangle"
                elif h_down and drift_l <= -0.45 * slope_thresh and converging and (drift_h < drift_l):
                    pat_name, pat_type, direction = "Bullish Falling Wedge", "wedge", "BUY (CALL)"
                elif l_up and drift_h >= 0.45 * slope_thresh and converging and (drift_l > drift_h):
                    pat_name, pat_type, direction = "Bearish Rising Wedge", "wedge", "SELL (PUT)"
                elif h_up and l_down and diverging:
                    if hi_pts[-1]["price"] < hi_pts[0]["price"] + 0.6 * atr or lo_pts[-1]["price"] > lo_pts[0]["price"] - 0.6 * atr:
                        continue
                    bo_bar_any, bo_dir = self._scan_breakout_bar(
                        closes, pat_end + 1, n_bars, upper_fn, lower_fn, True, True, min_margin=bo_margin,
                        opens=opens_arr, highs=highs, lows=lows, volumes=vols_arr, htf_trend=htf_tr,
                    )
                    direction = bo_dir if bo_dir else ("SELL (PUT)" if prior >= 0 else "BUY (CALL)")
                    pat_name = "Bullish Expanding Triangle" if "BUY" in direction else "Bearish Expanding Triangle"
                    pat_type = "triangle"
                elif parallel and ((h_up and l_up) or (h_down and l_down)):
                    bo_bar_any, bo_dir = self._scan_breakout_bar(
                        closes, pat_end + 1, n_bars, upper_fn, lower_fn, True, True, min_margin=bo_margin,
                        opens=opens_arr, highs=highs, lows=lows, volumes=vols_arr, htf_trend=htf_tr,
                    )
                    if bo_dir:
                        direction = bo_dir
                    else:
                        direction = "BUY (CALL)" if h_down else "SELL (PUT)"
                    pat_name = "Bullish Channel" if "BUY" in direction else "Bearish Channel"
                    pat_type = "channel"
                else:
                    continue

                is_buy = ("BUY" in direction)
                bo_bar, _ = self._scan_breakout_bar(
                    closes, pat_end + 1, n_bars, upper_fn, lower_fn, is_buy, not is_buy, min_margin=bo_margin,
                    opens=opens_arr, highs=highs, lows=lows, volumes=vols_arr, htf_trend=htf_tr,
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue

                ref_b = bo_bar if bo_bar is not None else cur_bar
                entry = round(upper_fn(ref_b) if is_buy else lower_fn(ref_b), 1)
                if bo_bar is None and abs(cur_price - entry) > 1.35 * max(w_start, avg_height):
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, avg_height, atr, "TESTING_TRIGGER")
                opp = lower_fn(pat_end) if is_buy else upper_fn(pat_end)
                target, stop, rr = self._build_trade_levels(is_buy, entry, max(w_start, avg_height), atr, opp, target_mult=0.85, max_sl_mult=0.40)

                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else pat_end])
                ext_b = min(n_bars - 1, max(pat_end + 10, bo_bar + 4 if bo_bar is not None else pat_end + 10))
                # Do not extend converging triangle boundaries past apex cross
                if converging and upper_fn(ext_b) <= lower_fn(ext_b):
                    ext_b = max(pat_end, int(apex_bar) - 1)
                    ext_b = min(n_bars - 1, max(pat_end, ext_b))
                ext_t = _to_unix_sec(df.index[ext_b])
                t_start = _to_unix_sec(df.index[pat_start])
                line_col = "#22c55e" if is_buy else "#ef4444"

                fit_quality = 1.0 - (res_h + res_l) / max(1.0, avg_height)
                score = (100.0 if bo_bar is not None else 55.0) + count * 4.0 + fit_quality * 15.0 - (cur_bar - pat_end) * 0.4
                if score > best_score:
                    best_score = score
                    best_pat = {
                        "id": f"pat_{pat_type}_{pat_start}_{pat_end}",
                        "name": pat_name,
                        "type": pat_type,
                        "direction": direction,
                        "timeframe": timeframe,
                        "status": status,
                        "entry_price": entry,
                        "target_price": target,
                        "stop_loss": stop,
                        "risk_reward": f"1 : {rr}",
                        "span_str": self._format_span(df.index[pat_start], df.index[pat_end]),
                        "end_bar_idx": pat_end,
                        "breakout_bar_idx": bo_bar,
                        "confidence": 87.0 if bo_bar is not None else 76.0,
                        "points": [{"label": f"Pivot {k+1}", "time": s["time"], "price": s["price"]} for k, s in enumerate(sub)],
                        "drawing_shapes": [
                            {"id": f"{pat_type}_{pat_start}_up", "type": "line", "time1": t_start, "price1": round(upper_fn(pat_start), 2), "time2": ext_t, "price2": round(upper_fn(ext_b), 2), "color": "#f59e0b" if is_buy else line_col, "width": "2", "remark": f"{pat_name} Upper"},
                            {"id": f"{pat_type}_{pat_start}_lo", "type": "line", "time1": t_start, "price1": round(lower_fn(pat_start), 2), "time2": ext_t, "price2": round(lower_fn(ext_b), 2), "color": line_col if is_buy else "#38bdf8", "width": "2", "remark": f"{pat_name} Lower"},
                            {"id": f"{pat_type}_{pat_start}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": line_col, "direction": direction, "remark": f"AI {pat_name}"},
                        ],
                    }

        return [best_pat] if best_pat else []

    # -------------------------------------------------------------------------
    # 6. DIAMOND TOP (BEARISH) & DIAMOND BOTTOM (BULLISH)
    # -------------------------------------------------------------------------
    def _detect_diamond_patterns(
        self,
        swings: List[Dict[str, Any]],
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        n_bars = len(df)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        # Use finer internal swings so genuine 7-9 wave broadening+narrowing diamonds are captured cleanly
        atr_arr = _compute_atr(df, 14)
        dia_swings = find_swings(
            df,
            window=max(3, cfg["window"] - 1),
            min_pct=cfg["min_pct"] * 0.72,
            atr_arr=atr_arr,
            atr_mult=max(0.95, cfg["atr_mult"] * 0.72),
        )
        if len(dia_swings) < 7:
            dia_swings = swings
        if len(dia_swings) < 7:
            return []

        best_pat = None
        best_score = -1e9

        for start in range(max(0, len(dia_swings) - 16), len(dia_swings) - 6):
            for count in (9, 8, 7):
                if start + count > len(dia_swings):
                    continue
                sub = dia_swings[start : start + count]
                pat_start, pat_end = sub[0]["bar_idx"], sub[-1]["bar_idx"]
                span = pat_end - pat_start
                if span < 24 or (cur_bar - pat_end) > cfg["max_age"] + 6:
                    continue

                hi_pts = [s for s in sub if s["type"] == "H"]
                lo_pts = [s for s in sub if s["type"] == "L"]
                if len(hi_pts) < 3 or len(lo_pts) < 3:
                    continue

                # Highest high & lowest low MUST be strictly interior and centrally aligned
                ih = int(np.argmax([p["price"] for p in hi_pts]))
                il = int(np.argmin([p["price"] for p in lo_pts]))
                if ih == 0 or ih == len(hi_pts) - 1 or il == 0 or il == len(lo_pts) - 1:
                    continue

                h_max = hi_pts[ih]
                l_min = lo_pts[il]
                mid_height = h_max["price"] - l_min["price"]
                if mid_height < 3.2 * atr:
                    continue

                rel_h = (h_max["bar_idx"] - pat_start) / span
                rel_l = (l_min["bar_idx"] - pat_start) / span
                if not (0.26 <= rel_h <= 0.74 and 0.26 <= rel_l <= 0.74):
                    continue
                if abs(h_max["bar_idx"] - l_min["bar_idx"]) > 0.28 * span:
                    continue

                # Require genuine prior directional trend (>= 2.0 * ATR) before Diamond reversal
                prior = self._prior_move(closes, highs, lows, pat_start, 22)
                if abs(prior) < 2.0 * atr:
                    continue

                # Fit 4 boundary edges: Top-Left, Top-Right, Bot-Left, Bot-Right
                left_hi = hi_pts[: ih + 1]
                right_hi = hi_pts[ih:]
                left_lo = lo_pts[: il + 1]
                right_lo = lo_pts[il:]

                sh_l, ih_l, res_hl = self._line_fit(left_hi)
                sh_r, ih_r, res_hr = self._line_fit(right_hi)
                sl_l, il_l, res_ll = self._line_fit(left_lo)
                sl_r, il_r, res_lr = self._line_fit(right_lo)

                max_res = min(0.75 * atr, 0.14 * mid_height)
                if max(res_hl, res_hr, res_ll, res_lr) > max_res:
                    continue

                ul_fn = lambda b, _s=sh_l, _i=ih_l: _s * b + _i
                ur_fn = lambda b, _s=sh_r, _i=ih_r: _s * b + _i
                ll_fn = lambda b, _s=sl_l, _i=il_l: _s * b + _i
                lr_fn = lambda b, _s=sl_r, _i=il_r: _s * b + _i

                # Enforce genuine broadening left slopes & narrowing right slopes
                left_h_len = max(1, h_max["bar_idx"] - pat_start)
                left_l_len = max(1, l_min["bar_idx"] - pat_start)
                right_h_len = max(1, pat_end - h_max["bar_idx"])
                right_l_len = max(1, pat_end - l_min["bar_idx"])
                min_expand = max(0.75 * atr, 0.18 * mid_height)

                if sh_l * left_h_len < min_expand or (-sl_l) * left_l_len < min_expand:
                    continue
                if (-sh_r) * right_h_len < min_expand or sl_r * right_l_len < min_expand:
                    continue

                w_left = ul_fn(pat_start) - ll_fn(pat_start)
                w_right = ur_fn(pat_end) - lr_fn(pat_end)
                if w_left <= max(4.0, 0.25 * atr) or w_right <= max(4.0, 0.25 * atr):
                    continue
                if w_left > 0.65 * mid_height or w_right > 0.65 * mid_height:
                    continue

                # Piecewise containment over ENTIRE diamond polygon [pat_start .. pat_end]
                upper_dia = lambda b, _hm=h_max["bar_idx"], _ul=ul_fn, _ur=ur_fn: _ul(b) if b <= _hm else _ur(b)
                lower_dia = lambda b, _lm=l_min["bar_idx"], _ll=ll_fn, _lr=lr_fn: _ll(b) if b <= _lm else _lr(b)
                if not self._containment_ok(
                    closes, pat_start, pat_end, upper_dia, lower_dia, atr,
                    max_outside_ratio=0.06, highs=highs, lows=lows
                ):
                    continue

                is_top = prior > 0
                is_buy = not is_top
                direction = "SELL (PUT)" if is_top else "BUY (CALL)"
                pat_name = "Bearish Diamond Top" if is_top else "Bullish Diamond Bottom"

                # Clamp breakout trigger at the right apex so converging lines never invert past crossing
                denom_r = sl_r - sh_r
                apex_b = (ih_r - il_r) / denom_r if denom_r > 1e-6 else pat_end + 12.0
                if apex_b <= pat_end:
                    continue
                apex_p = float(ur_fn(apex_b))
                ur_trig = lambda b, _fn=ur_fn, _ab=apex_b, _ap=apex_p: _fn(b) if b <= _ab else _ap
                lr_trig = lambda b, _fn=lr_fn, _ab=apex_b, _ap=apex_p: _fn(b) if b <= _ab else _ap

                bo_bar, _ = self._scan_breakout_bar(
                    closes, pat_end + 1, n_bars, ur_trig, lr_trig, is_buy, is_top, min_margin=bo_margin
                )
                if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                    continue
                check_until = bo_bar if bo_bar is not None else n_bars
                if self._has_opposite_break(closes, pat_end + 1, check_until, is_buy, ur_trig, lr_trig, 0.35 * atr):
                    continue

                ref_b = bo_bar if bo_bar is not None else cur_bar
                raw_entry = lr_trig(ref_b) if is_top else ur_trig(ref_b)
                entry = round(max(l_min["price"], min(h_max["price"], raw_entry)), 1)
                if bo_bar is None and abs(cur_price - entry) > 1.25 * mid_height:
                    continue
                status = self._trigger_status(bo_bar, cur_price, entry, mid_height, atr, "TESTING_TRIGGER")
                opp = h_max["price"] if is_top else l_min["price"]
                target, stop, rr = self._build_trade_levels(is_buy, entry, mid_height, atr, opp, target_mult=0.80, max_sl_mult=0.40)
                box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else pat_end])
                col = "#ef4444" if is_top else "#22c55e"

                # Connected 4-edge diamond polygon vertices hugging candles cleanly
                t_left = _to_unix_sec(df.index[pat_start])
                t_right = _to_unix_sec(df.index[pat_end])
                p_ul = round(float(ul_fn(pat_start)), 2)
                p_ll = round(float(ll_fn(pat_start)), 2)
                p_ur = round(float(ur_fn(pat_end)), 2)
                p_lr = round(float(lr_fn(pat_end)), 2)

                sym_score = 1.0 - abs(rel_h - rel_l) - max(w_left, w_right) / max(1.0, mid_height) * 0.5
                score = (100.0 if bo_bar is not None else 60.0) + count * 3.0 + sym_score * 15.0 - (cur_bar - pat_end) * 0.3
                if score > best_score:
                    best_score = score
                    best_pat = {
                        "id": f"pat_diamond_{pat_start}_{pat_end}",
                        "name": pat_name,
                        "type": "diamond",
                        "direction": direction,
                        "timeframe": timeframe,
                        "status": status,
                        "entry_price": entry,
                        "target_price": target,
                        "stop_loss": stop,
                        "risk_reward": f"1 : {rr}",
                        "span_str": self._format_span(df.index[pat_start], df.index[pat_end]),
                        "end_bar_idx": pat_end,
                        "breakout_bar_idx": bo_bar,
                        "confidence": 87.0 if bo_bar is not None else 76.0,
                        "points": [{"label": f"D{k+1}", "time": s["time"], "price": s["price"]} for k, s in enumerate(sub)],
                        "drawing_shapes": [
                            {"id": f"dia_{pat_start}_1", "type": "line", "time1": t_left, "price1": p_ul, "time2": h_max["time"], "price2": h_max["price"], "color": col, "width": "2", "remark": f"{pat_name} Top-Left"},
                            {"id": f"dia_{pat_start}_2", "type": "line", "time1": h_max["time"], "price1": h_max["price"], "time2": t_right, "price2": p_ur, "color": col, "width": "2", "remark": f"{pat_name} Top-Right"},
                            {"id": f"dia_{pat_start}_3", "type": "line", "time1": t_left, "price1": p_ll, "time2": l_min["time"], "price2": l_min["price"], "color": col, "width": "2", "remark": f"{pat_name} Bot-Left"},
                            {"id": f"dia_{pat_start}_4", "type": "line", "time1": l_min["time"], "price1": l_min["price"], "time2": t_right, "price2": p_lr, "color": col, "width": "2", "remark": f"{pat_name} Bot-Right"},
                            {"id": f"dia_{pat_start}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": col, "direction": direction, "remark": f"AI {pat_name}"},
                        ],
                    }

        return [best_pat] if best_pat else []

    # -------------------------------------------------------------------------
    # 7. CUP & HANDLE / INVERTED CUP & HANDLE
    # -------------------------------------------------------------------------
    def _detect_cup_and_handle(
        self,
        df: pd.DataFrame,
        cur_price: float,
        atr: float,
        timeframe: str,
        cfg: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        n_bars = len(df)
        if n_bars < 38:
            return []

        closes = df["close"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        cur_bar = n_bars - 1
        bo_margin = max(2.0, 0.12 * atr)

        # Precompute genuine local 3-bar peaks and troughs for valid cup rims
        is_local_peak = [
            highs[i] >= float(np.max(highs[max(0, i - 3) : min(n_bars, i + 4)]))
            for i in range(n_bars)
        ]
        is_local_trough = [
            lows[i] <= float(np.min(lows[max(0, i - 3) : min(n_bars, i + 4)]))
            for i in range(n_bars)
        ]

        best_pat = None
        best_score = -1e9

        for handle_end in range(n_bars - 1, max(32, n_bars - cfg["max_age"]) - 1, -1):
            for handle_len in range(5, 14):
                r_rim_idx = handle_end - handle_len
                if r_rim_idx < 24:
                    continue

                # --- BULLISH CUP & HANDLE ---
                if is_local_peak[r_rim_idx]:
                    r_rim = float(highs[r_rim_idx])
                    for cup_len in range(18, min(52, r_rim_idx - 2)):
                        l_rim_idx = r_rim_idx - cup_len
                        if not is_local_peak[l_rim_idx]:
                            continue
                        if self._prior_move(closes, highs, lows, l_rim_idx, 18) < 1.2 * atr:
                            continue

                        l_rim = float(highs[l_rim_idx])
                        cup_lows = lows[l_rim_idx + 2 : r_rim_idx - 1]
                        cup_closes = closes[l_rim_idx + 1 : r_rim_idx]
                        if len(cup_lows) < 12:
                            continue
                        cup_bot = float(np.min(cup_lows))
                        rim_min = min(l_rim, r_rim)
                        rim_max = max(l_rim, r_rim)
                        depth = rim_min - cup_bot

                        if depth < 3.0 * atr or abs(l_rim - r_rim) > min(1.2 * atr, 0.20 * depth):
                            continue
                        if float(np.max(closes[l_rim_idx + 1 : r_rim_idx])) > rim_max + 0.30 * atr:
                            continue

                        third = max(3, len(cup_closes) // 3)
                        mid_avg = float(np.mean(cup_closes[third : len(cup_closes) - third]))
                        bowl_frac = float(np.mean((cup_closes - cup_bot) <= 0.35 * depth))
                        bot_rel = (int(np.argmin(cup_lows)) + 2) / cup_len
                        if not (0.28 <= bot_rel <= 0.72) or (mid_avg - cup_bot) > 0.32 * depth or bowl_frac < 0.45:
                            continue

                        handle_lo = float(np.min(lows[r_rim_idx : handle_end + 1]))
                        handle_hi = float(np.max(highs[r_rim_idx + 1 : handle_end + 1]))
                        if not (handle_lo >= rim_min - 0.42 * depth and handle_hi <= rim_max + 0.30 * atr and (rim_min - handle_lo) >= 0.7 * atr):
                            continue

                        bo_bar, _ = self._scan_breakout_bar(
                            closes, handle_end + 1, n_bars, lambda b, r=rim_max: r, lambda b: -1e9, True, False, min_margin=bo_margin
                        )
                        if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                            continue
                        check_until = bo_bar if bo_bar is not None else n_bars
                        if any(closes[b] < handle_lo - 0.40 * atr for b in range(handle_end + 1, check_until)):
                            continue

                        entry = round(rim_max, 1)
                        if bo_bar is None and abs(cur_price - entry) > 1.2 * depth:
                            continue
                        status = self._trigger_status(bo_bar, cur_price, entry, depth, atr, "TESTING_TRIGGER")
                        target, stop, rr = self._build_trade_levels(True, entry, depth, atr, handle_lo, target_mult=0.88, max_sl_mult=0.45)
                        box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else handle_end])
                        bot_idx = l_rim_idx + 2 + int(np.argmin(cup_lows))
                        mid_l_idx = l_rim_idx + 1 + int(np.argmin(lows[l_rim_idx + 1 : max(l_rim_idx + 2, (l_rim_idx + bot_idx) // 2 + 1)]))
                        mid_r_idx = ((bot_idx + r_rim_idx) // 2) + int(np.argmin(lows[(bot_idx + r_rim_idx) // 2 : max((bot_idx + r_rim_idx) // 2 + 1, r_rim_idx)]))

                        score = (100.0 if bo_bar is not None else 60.0) + bowl_frac * 20.0 - (cur_bar - handle_end) * 0.4
                        if score > best_score:
                            best_score = score
                            best_pat = {
                                "id": f"pat_cup_{l_rim_idx}_{handle_end}",
                                "name": "Cup and Handle",
                                "type": "cup_and_handle",
                                "direction": "BUY (CALL)",
                                "timeframe": timeframe,
                                "status": status,
                                "entry_price": entry,
                                "target_price": target,
                                "stop_loss": stop,
                                "risk_reward": f"1 : {rr}",
                                "span_str": self._format_span(df.index[l_rim_idx], df.index[handle_end]),
                                "end_bar_idx": handle_end,
                                "breakout_bar_idx": bo_bar,
                                "confidence": 87.0 if bo_bar is not None else 76.0,
                                "points": [
                                    {"label": "Left Rim", "time": _to_unix_sec(df.index[l_rim_idx]), "price": l_rim},
                                    {"label": "Cup Bottom", "time": _to_unix_sec(df.index[bot_idx]), "price": cup_bot},
                                    {"label": "Right Rim", "time": _to_unix_sec(df.index[r_rim_idx]), "price": r_rim},
                                ],
                                "drawing_shapes": [
                                    {"id": f"cup_{l_rim_idx}_rim", "type": "line", "time1": _to_unix_sec(df.index[l_rim_idx]), "price1": round(rim_max, 2), "time2": _to_unix_sec(df.index[handle_end]), "price2": round(rim_max, 2), "color": "#4ade80", "width": "2", "remark": "Cup & Handle Rim Breakout"},
                                    {"id": f"cup_{l_rim_idx}_u1", "type": "line", "time1": _to_unix_sec(df.index[l_rim_idx]), "price1": round(l_rim, 2), "time2": _to_unix_sec(df.index[mid_l_idx]), "price2": round(float(lows[mid_l_idx]), 2), "color": "#22c55e", "width": "2", "remark": "Cup Left Curve"},
                                    {"id": f"cup_{l_rim_idx}_u2", "type": "line", "time1": _to_unix_sec(df.index[mid_l_idx]), "price1": round(float(lows[mid_l_idx]), 2), "time2": _to_unix_sec(df.index[bot_idx]), "price2": round(cup_bot, 2), "color": "#22c55e", "width": "2", "remark": "Cup Base"},
                                    {"id": f"cup_{l_rim_idx}_u3", "type": "line", "time1": _to_unix_sec(df.index[bot_idx]), "price1": round(cup_bot, 2), "time2": _to_unix_sec(df.index[mid_r_idx]), "price2": round(float(lows[mid_r_idx]), 2), "color": "#22c55e", "width": "2", "remark": "Cup Recovery"},
                                    {"id": f"cup_{l_rim_idx}_u4", "type": "line", "time1": _to_unix_sec(df.index[mid_r_idx]), "price1": round(float(lows[mid_r_idx]), 2), "time2": _to_unix_sec(df.index[r_rim_idx]), "price2": round(r_rim, 2), "color": "#22c55e", "width": "2", "remark": "Cup Right Rim"},
                                    {"id": f"cup_{l_rim_idx}_hdl", "type": "line", "time1": _to_unix_sec(df.index[r_rim_idx]), "price1": round(r_rim, 2), "time2": _to_unix_sec(df.index[handle_end]), "price2": round(handle_lo, 2), "color": "#38bdf8", "width": "2", "remark": "Handle Pullback"},
                                    {"id": f"cup_{l_rim_idx}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#22c55e", "direction": "BUY (CALL)", "remark": "AI Cup and Handle"},
                                ],
                            }

                # --- BEARISH INVERTED CUP & HANDLE ---
                if is_local_trough[r_rim_idx]:
                    r_bot = float(lows[r_rim_idx])
                    for cup_len in range(18, min(52, r_rim_idx - 2)):
                        l_rim_idx = r_rim_idx - cup_len
                        if not is_local_trough[l_rim_idx]:
                            continue
                        if self._prior_move(closes, highs, lows, l_rim_idx, 18) > -1.2 * atr:
                            continue

                        l_bot = float(lows[l_rim_idx])
                        cup_highs = highs[l_rim_idx + 2 : r_rim_idx - 1]
                        cup_closes = closes[l_rim_idx + 1 : r_rim_idx]
                        if len(cup_highs) < 12:
                            continue
                        cup_top = float(np.max(cup_highs))
                        floor_max = max(l_bot, r_bot)
                        floor_min = min(l_bot, r_bot)
                        dome_h = cup_top - floor_max

                        if dome_h < 3.0 * atr or abs(l_bot - r_bot) > min(1.2 * atr, 0.20 * dome_h):
                            continue
                        if float(np.min(closes[l_rim_idx + 1 : r_rim_idx])) < floor_min - 0.30 * atr:
                            continue

                        third = max(3, len(cup_closes) // 3)
                        mid_avg = float(np.mean(cup_closes[third : len(cup_closes) - third]))
                        dome_frac = float(np.mean((cup_top - cup_closes) <= 0.35 * dome_h))
                        top_rel = (int(np.argmax(cup_highs)) + 2) / cup_len
                        if not (0.28 <= top_rel <= 0.72) or (cup_top - mid_avg) > 0.32 * dome_h or dome_frac < 0.45:
                            continue

                        handle_hi = float(np.max(highs[r_rim_idx : handle_end + 1]))
                        handle_lo = float(np.min(lows[r_rim_idx + 1 : handle_end + 1]))
                        if not (handle_hi <= floor_max + 0.42 * dome_h and handle_lo >= floor_min - 0.30 * atr and (handle_hi - floor_max) >= 0.7 * atr):
                            continue

                        bo_bar, _ = self._scan_breakout_bar(
                            closes, handle_end + 1, n_bars, lambda b: 1e9, lambda b, f=floor_min: f, False, True, min_margin=bo_margin
                        )
                        if bo_bar is not None and (cur_bar - bo_bar) > cfg["max_age"]:
                            continue
                        check_until = bo_bar if bo_bar is not None else n_bars
                        if any(closes[b] > handle_hi + 0.40 * atr for b in range(handle_end + 1, check_until)):
                            continue

                        entry = round(floor_min, 1)
                        if bo_bar is None and abs(cur_price - entry) > 1.2 * dome_h:
                            continue
                        status = self._trigger_status(bo_bar, cur_price, entry, dome_h, atr, "TESTING_TRIGGER")
                        target, stop, rr = self._build_trade_levels(False, entry, dome_h, atr, handle_hi, target_mult=0.88, max_sl_mult=0.45)
                        box_t = _to_unix_sec(df.index[bo_bar if bo_bar is not None else handle_end])
                        top_idx = l_rim_idx + 2 + int(np.argmax(cup_highs))
                        mid_l_idx = l_rim_idx + 1 + int(np.argmax(highs[l_rim_idx + 1 : max(l_rim_idx + 2, (l_rim_idx + top_idx) // 2 + 1)]))
                        mid_r_idx = ((top_idx + r_rim_idx) // 2) + int(np.argmax(highs[(top_idx + r_rim_idx) // 2 : max((top_idx + r_rim_idx) // 2 + 1, r_rim_idx)]))

                        score = (100.0 if bo_bar is not None else 60.0) + dome_frac * 20.0 - (cur_bar - handle_end) * 0.4
                        if score > best_score:
                            best_score = score
                            best_pat = {
                                "id": f"pat_icup_{l_rim_idx}_{handle_end}",
                                "name": "Inverted Cup and Handle",
                                "type": "cup_and_handle",
                                "direction": "SELL (PUT)",
                                "timeframe": timeframe,
                                "status": status,
                                "entry_price": entry,
                                "target_price": target,
                                "stop_loss": stop,
                                "risk_reward": f"1 : {rr}",
                                "span_str": self._format_span(df.index[l_rim_idx], df.index[handle_end]),
                                "end_bar_idx": handle_end,
                                "breakout_bar_idx": bo_bar,
                                "confidence": 87.0 if bo_bar is not None else 76.0,
                                "points": [
                                    {"label": "Left Floor", "time": _to_unix_sec(df.index[l_rim_idx]), "price": l_bot},
                                    {"label": "Dome Top", "time": _to_unix_sec(df.index[top_idx]), "price": cup_top},
                                    {"label": "Right Floor", "time": _to_unix_sec(df.index[r_rim_idx]), "price": r_bot},
                                ],
                                "drawing_shapes": [
                                    {"id": f"icup_{l_rim_idx}_rim", "type": "line", "time1": _to_unix_sec(df.index[l_rim_idx]), "price1": round(floor_min, 2), "time2": _to_unix_sec(df.index[handle_end]), "price2": round(floor_min, 2), "color": "#f87171", "width": "2", "remark": "Inv Cup Neckline"},
                                    {"id": f"icup_{l_rim_idx}_u1", "type": "line", "time1": _to_unix_sec(df.index[l_rim_idx]), "price1": round(l_bot, 2), "time2": _to_unix_sec(df.index[mid_l_idx]), "price2": round(float(highs[mid_l_idx]), 2), "color": "#ef4444", "width": "2", "remark": "Dome Left"},
                                    {"id": f"icup_{l_rim_idx}_u2", "type": "line", "time1": _to_unix_sec(df.index[mid_l_idx]), "price1": round(float(highs[mid_l_idx]), 2), "time2": _to_unix_sec(df.index[top_idx]), "price2": round(cup_top, 2), "color": "#ef4444", "width": "2", "remark": "Dome Peak"},
                                    {"id": f"icup_{l_rim_idx}_u3", "type": "line", "time1": _to_unix_sec(df.index[top_idx]), "price1": round(cup_top, 2), "time2": _to_unix_sec(df.index[mid_r_idx]), "price2": round(float(highs[mid_r_idx]), 2), "color": "#ef4444", "width": "2", "remark": "Dome Right"},
                                    {"id": f"icup_{l_rim_idx}_u4", "type": "line", "time1": _to_unix_sec(df.index[mid_r_idx]), "price1": round(float(highs[mid_r_idx]), 2), "time2": _to_unix_sec(df.index[r_rim_idx]), "price2": round(r_bot, 2), "color": "#ef4444", "width": "2", "remark": "Dome Floor"},
                                    {"id": f"icup_{l_rim_idx}_hdl", "type": "line", "time1": _to_unix_sec(df.index[r_rim_idx]), "price1": round(r_bot, 2), "time2": _to_unix_sec(df.index[handle_end]), "price2": round(handle_hi, 2), "color": "#f59e0b", "width": "2", "remark": "Handle Bounce"},
                                    {"id": f"icup_{l_rim_idx}_box", "type": "target_sl", "entry": entry, "target": target, "stop": stop, "timeStart": box_t, "timeEnd": box_t + self._get_future_time_span(timeframe, 20), "color": "#ef4444", "direction": "SELL (PUT)", "remark": "AI Inverted Cup & Handle"},
                                ],
                            }

        return [best_pat] if best_pat else []

    # -------------------------------------------------------------------------
    # HELPER FORMATTING & MULTI-TIMEFRAME SCANNER
    # -------------------------------------------------------------------------
    def _format_span(self, start_t: Any, end_t: Any) -> str:
        try:
            d1 = pd.to_datetime(start_t)
            d2 = pd.to_datetime(end_t)
            days = abs((d2.date() - d1.date()).days)
            if days <= 0:
                return f"Intraday ({d1.strftime('%d-%b')})"
            return f"{days + 1} trading days ({d1.strftime('%d-%b')} to {d2.strftime('%d-%b')})"
        except Exception:
            return "Multi-Day Span"

    def _get_future_time_span(self, timeframe: str, num_bars: int = 20) -> int:
        tf = timeframe.lower()
        if "1d" in tf:
            return 86400 * num_bars
        if "1h" in tf or "60m" in tf:
            return 3600 * num_bars
        if "15m" in tf:
            return 900 * num_bars
        return 300 * num_bars

    @staticmethod
    def _load_locked_patterns() -> Dict[str, Any]:
        try:
            if LOCKED_PATTERNS_FILE.exists():
                return json.loads(LOCKED_PATTERNS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    @staticmethod
    def _save_locked_patterns(data: Dict[str, Any]) -> None:
        try:
            LOCKED_PATTERNS_FILE.parent.mkdir(parents=True, exist_ok=True)
            LOCKED_PATTERNS_FILE.write_text(json.dumps(data, default=str), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _compute_df_trend(df_tf: pd.DataFrame) -> str:
        if df_tf is None or df_tf.empty or len(df_tf) < 50:
            return "NEUTRAL"
        cl = df_tf["close"].astype(float)
        ema20 = float(cl.ewm(span=20, adjust=False).mean().iloc[-1])
        ema50 = float(cl.ewm(span=50, adjust=False).mean().iloc[-1])
        cur = float(cl.iloc[-1])
        if cur > ema20 and ema20 > ema50:
            return "BULLISH"
        if cur < ema20 and ema20 < ema50:
            return "BEARISH"
        return "NEUTRAL"

    def scan_all_timeframes(
        self,
        engine_obj: Any,
        cur_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Scans 5m, 15m, 1h, and 1d, enforces HTF alignment, and locks CONFIRMED_BREAKOUT patterns until Target/SL hit."""
        cur_p = float(cur_price or getattr(engine_obj, "latest_price", 22750.0) or 22750.0)
        timeframes = ["5m", "15m", "1h", "1d"]
        tf_dfs: Dict[str, pd.DataFrame] = {}
        for tf in timeframes:
            try:
                snap = engine_obj.get_snapshot(timeframe=tf)
                df_tf = snap.get("df", pd.DataFrame()) if isinstance(snap, dict) else pd.DataFrame()
                if df_tf.empty and tf == "5m":
                    df_tf = getattr(engine_obj, "latest_df_5m", pd.DataFrame())
                tf_dfs[tf] = df_tf
            except Exception:
                tf_dfs[tf] = pd.DataFrame()

        htf_map = {
            "5m": self._compute_df_trend(tf_dfs.get("1h")),
            "15m": self._compute_df_trend(tf_dfs.get("1h")),
            "1h": self._compute_df_trend(tf_dfs.get("1d")),
            "1d": "NEUTRAL",
        }

        locked_store = self._load_locked_patterns()
        locked_changed = False
        results: Dict[str, Any] = {}
        all_shapes: List[Dict[str, Any]] = []
        breakout_count = 0
        breakout_alerts: List[str] = []

        for tf in timeframes:
            try:
                df_tf = tf_dfs.get(tf, pd.DataFrame())
                primary = None
                pats: List[Dict[str, Any]] = []

                # 1. Check if a CONFIRMED_BREAKOUT pattern is already locked for this TF
                locked_pat = locked_store.get(tf)
                if locked_pat and locked_pat.get("status") == "CONFIRMED_BREAKOUT":
                    is_buy = "BUY" in str(locked_pat.get("direction", ""))
                    tgt = float(locked_pat.get("target_price") or 0.0)
                    sl = float(locked_pat.get("stop_loss") or 0.0)
                    hit_tgt = (cur_p >= tgt) if (is_buy and tgt > 0) else ((cur_p <= tgt) if tgt > 0 else False)
                    hit_sl = (cur_p <= sl) if (is_buy and sl > 0) else ((cur_p >= sl) if sl > 0 else False)
                    if not (hit_tgt or hit_sl) and not df_tf.empty:
                        lock_ts = float(locked_pat.get("locked_at_ts", 0) or 0)
                        hi_vals = df_tf["high"].astype(float)
                        lo_vals = df_tf["low"].astype(float)
                        for idx_t, hv, lv in zip(df_tf.index, hi_vals, lo_vals):
                            if _to_unix_sec(idx_t) >= lock_ts:
                                if is_buy:
                                    if tgt > 0 and hv >= tgt: hit_tgt = True; break
                                    if sl > 0 and lv <= sl: hit_sl = True; break
                                else:
                                    if tgt > 0 and lv <= tgt: hit_tgt = True; break
                                    if sl > 0 and hv >= sl: hit_sl = True; break
                    if hit_tgt or hit_sl:
                        locked_store.pop(tf, None)
                        locked_changed = True
                    else:
                        primary = locked_pat
                        pats = [locked_pat]

                if primary is None:
                    pats = self.detect_all_patterns(df_tf, timeframe=tf, cur_price=cur_p, htf_trend=htf_map.get(tf, "NEUTRAL"))
                    primary = pats[0] if pats else None
                    if primary and primary.get("status") == "CONFIRMED_BREAKOUT":
                        primary["locked_at_ts"] = int(time.time())
                        primary["is_locked"] = True
                        locked_store[tf] = primary
                        locked_changed = True

                if primary:
                    is_bo = primary.get("status") == "CONFIRMED_BREAKOUT"
                    if is_bo:
                        breakout_count += 1
                        breakout_alerts.append(f"{tf.upper()}: {primary['name']} ({primary['direction']})")

                    shapes_with_tf = []
                    for s in primary.get("drawing_shapes", []):
                        sc = dict(s)
                        sc["timeframe"] = tf
                        if sc.get("remark") and not sc["remark"].startswith(f"[{tf.upper()}]"):
                            sc["remark"] = f"[{tf.upper()}] {sc['remark']}"
                        shapes_with_tf.append(sc)

                    primary["drawing_shapes"] = shapes_with_tf
                    all_shapes.extend(shapes_with_tf)

                    results[tf] = {
                        "has_pattern": True,
                        "pattern": primary,
                        "primary_pattern": primary,
                        "active_patterns": pats,
                        "other_patterns_count": max(0, len(pats) - 1),
                        "status": primary.get("status"),
                        "is_breakout": is_bo,
                    }
                else:
                    results[tf] = {
                        "has_pattern": False,
                        "pattern": None,
                        "primary_pattern": None,
                        "active_patterns": [],
                        "message": "Rangebound Consolidation (No Natural Pattern)",
                        "status": "CONSOLIDATION",
                        "is_breakout": False,
                    }
            except Exception as e:
                logger.debug("Error scanning timeframe %s: %s", tf, e)
                results[tf] = {
                    "has_pattern": False,
                    "pattern": None,
                    "primary_pattern": None,
                    "active_patterns": [],
                    "message": "Consolidation",
                    "status": "CONSOLIDATION",
                    "is_breakout": False,
                }

        if locked_changed:
            self._save_locked_patterns(locked_store)
        total_active = sum(1 for v in results.values() if v.get("has_pattern"))
        return {
            "status": "ok",
            "spot_price": cur_p,
            "total_active_patterns": total_active,
            "breakout_count": breakout_count,
            "active_breakouts_count": breakout_count,
            "breakout_alerts": breakout_alerts,
            "timeframes": results,
            "all_drawing_shapes": all_shapes,
            "timestamp": datetime.now(IST).strftime("%H:%M:%S"),
        }


_detector_instance: Optional[PatternDetector] = None


def get_pattern_detector() -> PatternDetector:
    global _detector_instance
    if _detector_instance is None:
        _detector_instance = PatternDetector()
    return _detector_instance

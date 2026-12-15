"""
Support and Resistance (S&R) Level and Zone Detector.
Detects the most critical, high-impact Support and Resistance levels (Few clean lines: ~3 Support, ~3 Resistance).
Rules:
- 24H Live Updates:
  Any time the code runs or is opened, S&R lines update dynamically according to the newest candles.
  Also updates live in background when new candles form or price moves.
- Forward Projection (Current Candle + Next 100 Candles):
  Lines and rectangle zones extend from their touch pivots through the current candle and 100 candles ahead into the future.
- Clean few lines:
  Enforces limits on lines (<=3 Support, <=3 Resistance) so the chart is never cluttered with excessive levels.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from datetime import datetime, time
from typing import List, Dict, Any, Optional

import numpy as np
import pandas as pd
import pytz

logger = logging.getLogger("SupportResistance")
IST = pytz.timezone("Asia/Kolkata")
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(PROJECT_ROOT, "temp_storage")
SR_CACHE_FILE = os.path.join(CACHE_DIR, "sr_levels.json")
LEGACY_SR_FILE = os.path.join(PROJECT_ROOT, "data_cache", "sr_levels.json")


def is_within_sr_update_window(dt: Optional[datetime] = None) -> bool:
    """
    Returns True 24/7.
    S&R updates dynamically 24H any time the code is opened, and updates live with new candles.
    """
    return True


def load_sr_cache_from_disk(filepath: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Loads previously saved S&R lines from disk (temp_storage/sr_levels.json with data_cache fallback)."""
    path = filepath or SR_CACHE_FILE
    if not os.path.exists(path) and os.path.exists(LEGACY_SR_FILE):
        path = LEGACY_SR_FILE
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and "periods" in data:
                return data
    except Exception as e:
        logger.warning("Error reading S&R cache from %s: %s", path, e)
    return None


def save_sr_cache_to_disk(cache_dict: Dict[str, Any], filepath: Optional[str] = None) -> bool:
    """Atomically saves S&R lines and metadata to disk."""
    path = filepath or SR_CACHE_FILE
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = f"{path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(cache_dict, f, indent=2)
        if os.path.exists(path):
            os.replace(temp_path, path)
        else:
            os.rename(temp_path, path)
        return True
    except Exception as e:
        logger.error("Error saving S&R cache to %s: %s", path, e)
        return False


def _collect_pivots_and_enrich_clusters(
    df: pd.DataFrame,
    swing_window: int,
    line_tolerance: float,
    line_max_spread: float,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, int]:
    """
    Extracts swing pivots (including real-time trailing turns up to n-2),
    clusters them using closest-center matching within `line_tolerance`,
    and enriches clusters with non-pivot wick/rejection touches within
    `min(4.0, line_tolerance * 0.85)` points so 1-2+ point variances still match.
    Returns (pivots, line_clusters, last_time, bar_seconds).
    """
    highs = df["high"].values.astype(float)
    lows = df["low"].values.astype(float)
    closes = df["close"].values.astype(float)
    n = len(df)

    timestamps: List[int] = []
    for idx in df.index:
        try:
            t = int(idx.timestamp()) if hasattr(idx, "timestamp") else int(pd.to_datetime(idx).timestamp())
        except Exception:
            t = 0
        timestamps.append(t)

    last_time = timestamps[-1] if timestamps else 0
    bar_sec = 300
    if len(timestamps) >= 3:
        diffs = [timestamps[k] - timestamps[k - 1] for k in range(max(1, len(timestamps) - 20), len(timestamps)) if timestamps[k] > timestamps[k - 1]]
        intraday_diffs = [d for d in diffs if 60 <= d <= 7200]
        if intraday_diffs:
            bar_sec = int(sorted(intraday_diffs)[len(intraday_diffs) // 2])
        elif diffs:
            bar_sec = int(sorted(diffs)[len(diffs) // 2])

    pivots: List[Dict[str, Any]] = []
    # 1a. Full symmetric window pivots + 1b. Live trailing edge pivots up to n - 2
    for i in range(swing_window, max(swing_window, n - 1)):
        left_start = max(0, i - swing_window)
        right_end = min(n, i + swing_window + 1)
        if right_end - i < 2:
            continue
        h = float(highs[i])
        l = float(lows[i])
        t = timestamps[i]

        if h >= np.max(highs[left_start:right_end]):
            pivots.append({"price": h, "type": "high", "time": t, "idx": i})
        if l <= np.min(lows[left_start:right_end]):
            pivots.append({"price": l, "type": "low", "time": t, "idx": i})

    if not pivots:
        return [], [], last_time, bar_sec

    # Closest-cluster grouping (eliminates chronological order bias)
    line_clusters: List[Dict[str, Any]] = []
    for p in pivots:
        best_c = None
        best_dist = float("inf")
        for c in line_clusters:
            dist = abs(p["price"] - c["avg_price"])
            new_min = min(c["min_price"], p["price"])
            new_max = max(c["max_price"], p["price"])
            if dist <= line_tolerance and (new_max - new_min) <= line_max_spread and dist < best_dist:
                best_dist = dist
                best_c = c

        if best_c is not None:
            best_c["points"].append(p)
            best_c["prices"].append(p["price"])
            best_c["avg_price"] = sum(best_c["prices"]) / len(best_c["prices"])
            best_c["min_price"] = min(best_c["min_price"], p["price"])
            best_c["max_price"] = max(best_c["max_price"], p["price"])
            best_c["min_time"] = min(best_c["min_time"], p["time"])
            best_c["max_time"] = max(best_c["max_time"], p["time"])
            if p["type"] == "low":
                best_c["low_bounces"] += 1
            else:
                best_c["high_bounces"] += 1
        else:
            line_clusters.append({
                "points": [p],
                "prices": [p["price"]],
                "avg_price": p["price"],
                "min_price": p["price"],
                "max_price": p["price"],
                "min_time": p["time"],
                "max_time": p["time"],
                "low_bounces": 1 if p["type"] == "low" else 0,
                "high_bounces": 1 if p["type"] == "high" else 0,
            })

    # Strict wick/rejection confirmation within ±1.0pt on 5m (never >1pt deviation on same line)
    wick_tol = min(line_tolerance, 1.0) if line_tolerance <= 2.5 else max(1.0, min(line_tolerance * 0.65, 10.0))
    min_bar_sep = max(3, swing_window)
    bucket_step = max(1.0, wick_tol)
    wick_buckets: Dict[int, List[tuple[int, float, str]]] = {}

    for i in range(1, n):
        h_i = float(highs[i])
        l_i = float(lows[i])
        c_i = float(closes[i])
        prev_h = float(highs[i - 1])
        prev_l = float(lows[i - 1])
        next_h = float(highs[i + 1]) if i + 1 < n else h_i
        next_l = float(lows[i + 1]) if i + 1 < n else l_i

        if h_i >= max(prev_h, next_h) - (wick_tol * 0.4) and c_i <= h_i - max(0.5, wick_tol * 0.15):
            b_k = int(h_i // bucket_step)
            wick_buckets.setdefault(b_k, []).append((i, h_i, "high"))
        if l_i <= min(prev_l, next_l) + (wick_tol * 0.4) and c_i >= l_i + max(0.5, wick_tol * 0.15):
            b_k = int(l_i // bucket_step)
            wick_buckets.setdefault(b_k, []).append((i, l_i, "low"))

    for c in line_clusters:
        avg_p = c["avg_price"]
        used_indices = [pt["idx"] for pt in c["points"]]
        b_center = int(avg_p // bucket_step)
        candidates = []
        for bk in (b_center - 1, b_center, b_center + 1):
            if bk in wick_buckets:
                candidates.extend(wick_buckets[bk])
        candidates.sort(key=lambda x: x[0])

        for i, touch_price, touch_type in candidates:
            if abs(touch_price - avg_p) > wick_tol:
                continue
            if any(abs(i - u) < min_bar_sep for u in used_indices):
                continue
            new_min = min(c["min_price"], touch_price)
            new_max = max(c["max_price"], touch_price)
            if (new_max - new_min) <= line_max_spread:
                pt = {"price": touch_price, "type": touch_type, "time": timestamps[i], "idx": i}
                c["points"].append(pt)
                c["prices"].append(touch_price)
                c["avg_price"] = sum(c["prices"]) / len(c["prices"])
                c["min_price"] = new_min
                c["max_price"] = new_max
                c["min_time"] = min(c["min_time"], timestamps[i])
                c["max_time"] = max(c["max_time"], timestamps[i])
                if touch_type == "low":
                    c["low_bounces"] += 1
                else:
                    c["high_bounces"] += 1
                used_indices.append(i)
                avg_p = c["avg_price"]

    return pivots, line_clusters, last_time, bar_sec


def _direction_bias_and_color(low_bounces: int, high_bounces: int) -> tuple[str, str]:
    """
    Determines level color & direction bias:
    - Most touches bounced UP (low_bounces > high_bounces) -> ('up', '#22c55e' Green)
    - Most touches rejected DOWN (high_bounces > low_bounces) -> ('down', '#ef4444' Red)
    - Equal / neutral -> ('neutral', '#ffffff' White)
    """
    if low_bounces > high_bounces:
        return "up", "#22c55e"
    if high_bounces > low_bounces:
        return "down", "#ef4444"
    return "neutral", "#ffffff"


def _enrich_clusters_with_wicks(
    clusters: List[Dict[str, Any]],
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    timestamps: List[int],
    swing_window: int,
    tol: float,
    max_spread: float,
) -> None:
    """Enriches pivot clusters in-place with non-pivot wick/rejection touches within `tol` and `max_spread`."""
    n = len(highs)
    wick_tol = min(tol, 1.5) if tol <= 2.5 else max(1.0, min(tol * 0.65, 10.0))
    min_bar_sep = max(3, swing_window)
    bucket_step = max(0.5, wick_tol)
    wick_buckets: Dict[int, List[tuple[int, float, str]]] = {}

    for i in range(1, n):
        h_i = float(highs[i])
        l_i = float(lows[i])
        c_i = float(closes[i])
        prev_h = float(highs[i - 1])
        prev_l = float(lows[i - 1])
        next_h = float(highs[i + 1]) if i + 1 < n else h_i
        next_l = float(lows[i + 1]) if i + 1 < n else l_i

        if h_i >= max(prev_h, next_h) - (wick_tol * 0.4) and c_i <= h_i - max(0.5, wick_tol * 0.15):
            b_k = int(h_i // bucket_step)
            wick_buckets.setdefault(b_k, []).append((i, h_i, "high"))
        if l_i <= min(prev_l, next_l) + (wick_tol * 0.4) and c_i >= l_i + max(0.5, wick_tol * 0.15):
            b_k = int(l_i // bucket_step)
            wick_buckets.setdefault(b_k, []).append((i, l_i, "low"))

    for c in clusters:
        avg_p = c["avg_price"]
        used_indices = [pt["idx"] for pt in c["points"]]
        b_center = int(avg_p // bucket_step)
        candidates = []
        for bk in (b_center - 1, b_center, b_center + 1):
            if bk in wick_buckets:
                candidates.extend(wick_buckets[bk])
        candidates.sort(key=lambda x: x[0])

        for i, touch_price, touch_type in candidates:
            if abs(touch_price - avg_p) > wick_tol:
                continue
            if any(abs(i - u) < min_bar_sep for u in used_indices):
                continue
            new_min = min(c["min_price"], touch_price)
            new_max = max(c["max_price"], touch_price)
            if (new_max - new_min) <= max_spread:
                pt = {"price": touch_price, "type": touch_type, "time": timestamps[i], "idx": i}
                c["points"].append(pt)
                c["prices"].append(touch_price)
                c["avg_price"] = sum(c["prices"]) / len(c["prices"])
                c["min_price"] = new_min
                c["max_price"] = new_max
                c["min_time"] = min(c["min_time"], timestamps[i])
                c["max_time"] = max(c["max_time"], timestamps[i])
                if touch_type == "low":
                    c["low_bounces"] += 1
                else:
                    c["high_bounces"] += 1
                used_indices.append(i)
                avg_p = c["avg_price"]


def detect_support_resistance(
    df: pd.DataFrame,
    swing_window: int = 4,
    line_tolerance: float = 0.5,
    rect_tolerance: float = 1.0,
    line_min_bounces: int = 3,
    rect_min_bounces: int = 4,
    line_max_spread: float = 1.0,
    rect_max_spread: Optional[float] = None,
    max_lines: int = 8,
    max_rects: int = 8,
    min_price_gap: float = 10.0,
    future_candles: int = 100,
    current_price: Optional[float] = None,
    max_support: int = 8,
    max_resistance: int = 8,
    max_total: int = 8,
    origin_tag: str = "",
) -> List[Dict[str, Any]]:
    """
    Scans historical candles for exact Support & Resistance lines & rectangle zones:
    - Exact line: touches within ±line_tolerance (max spread <= line_max_spread) with >= line_min_bounces.
    - Rectangle zone: touches within ±rect_tolerance (spread > line_max_spread and <= rect_max_spread) with >= rect_min_bounces.
    - Color bias: Green (#22c55e) when most touches bounced UP, Red (#ef4444) when most rejected DOWN, White (#ffffff) otherwise.
    - Selects the top `max_total` (default 10) levels nearest to `current_price` (no forced 5+5 split).
    """
    if df is None or len(df) < swing_window * 3:
        return []

    if rect_max_spread is None:
        rect_max_spread = rect_tolerance * 2.0

    pivots, line_clusters, last_time, bar_sec = _collect_pivots_and_enrich_clusters(
        df,
        swing_window=swing_window,
        line_tolerance=line_tolerance,
        line_max_spread=line_max_spread,
    )
    if not pivots:
        return []

    future_extension_sec = future_candles * bar_sec

    cur_p = current_price
    if cur_p is None and df is not None and not df.empty and "close" in df:
        try:
            cur_p = float(df["close"].iloc[-1])
        except Exception:
            cur_p = None

    candidate_lines: List[Dict[str, Any]] = []
    for idx, c in enumerate(line_clusters):
        bounces = len(c["points"])
        spread = c["max_price"] - c["min_price"]
        if bounces >= line_min_bounces and spread <= line_max_spread:
            avg_p = round(c["avg_price"], 2)
            if cur_p is not None:
                is_support = avg_p < cur_p
            else:
                is_support = c["low_bounces"] >= c["high_bounces"]

            base_role = "Support" if is_support else "Resistance"
            if c["low_bounces"] > 0 and c["high_bounces"] > 0:
                role = f"S/R Flip ({base_role})"
            else:
                role = base_role

            dir_bias, level_color = _direction_bias_and_color(c["low_bounces"], c["high_bounces"])

            t_factor = min(max((bounces - 2) / 6.0, 0.0), 1.0)
            stroke_op = round(0.40 + t_factor * 0.60, 2)
            w = round(1.2 + t_factor * 3.2, 1)

            candidate_lines.append({
                "id": f"sr_line_{idx}_{int(avg_p)}",
                "type": "line",
                "time1": c["min_time"],
                "time2": last_time + future_extension_sec,
                "price1": avg_p,
                "price2": avg_p,
                "color": level_color,
                "direction_bias": dir_bias,
                "low_bounces": c["low_bounces"],
                "high_bounces": c["high_bounces"],
                "width": w,
                "opacity": stroke_op,
                "remark": f"{(origin_tag + ' • ') if origin_tag else ''}{role} ({bounces}x) ₹{avg_p:.2f}",
                "is_sr_auto": True,
                "is_local": False,
                "origin": origin_tag or "Major",
                "timeframe_tag": origin_tag or "Major",
                "role": role,
                "is_support": is_support,
                "category": "support" if is_support else "resistance",
                "bounces": bounces,
                "avg_price": avg_p,
                "spread": round(spread, 2),
            })

    # Rectangle zone detection within ±rect_tolerance (max spread <= rect_max_spread)
    rect_clusters: List[Dict[str, Any]] = []
    for p in pivots:
        best_rc = None
        best_dist = float("inf")
        for c in rect_clusters:
            dist = abs(p["price"] - c["avg_price"])
            new_min = min(c["min_price"], p["price"])
            new_max = max(c["max_price"], p["price"])
            if dist <= rect_tolerance and (new_max - new_min) <= rect_max_spread and dist < best_dist:
                best_dist = dist
                best_rc = c
        if best_rc is not None:
            best_rc["points"].append(p)
            best_rc["prices"].append(p["price"])
            best_rc["avg_price"] = sum(best_rc["prices"]) / len(best_rc["prices"])
            best_rc["min_price"] = min(best_rc["min_price"], p["price"])
            best_rc["max_price"] = max(best_rc["max_price"], p["price"])
            best_rc["min_time"] = min(best_rc["min_time"], p["time"])
            best_rc["max_time"] = max(best_rc["max_time"], p["time"])
            if p["type"] == "low":
                best_rc["low_bounces"] += 1
            else:
                best_rc["high_bounces"] += 1
        else:
            rect_clusters.append({
                "points": [p],
                "prices": [p["price"]],
                "avg_price": p["price"],
                "min_price": p["price"],
                "max_price": p["price"],
                "min_time": p["time"],
                "max_time": p["time"],
                "low_bounces": 1 if p["type"] == "low" else 0,
                "high_bounces": 1 if p["type"] == "high" else 0,
            })

    highs = df["high"].values.astype(float)
    lows = df["low"].values.astype(float)
    closes = df["close"].values.astype(float)
    timestamps = [
        int(idx.timestamp()) if hasattr(idx, "timestamp") else int(pd.to_datetime(idx).timestamp())
        for idx in df.index
    ]
    _enrich_clusters_with_wicks(
        rect_clusters, highs, lows, closes, timestamps, swing_window, rect_tolerance, rect_max_spread
    )

    candidate_rects: List[Dict[str, Any]] = []
    for idx, c in enumerate(rect_clusters):
        bounces = len(c["points"])
        spread = c["max_price"] - c["min_price"]
        if bounces >= rect_min_bounces and spread > line_max_spread and spread <= rect_max_spread:
            min_p = round(c["min_price"], 2)
            max_p = round(c["max_price"], 2)
            avg_p = round(c["avg_price"], 2)
            if cur_p is not None:
                is_support = avg_p < cur_p
            else:
                is_support = c["low_bounces"] >= c["high_bounces"]
            role = "Support Zone" if is_support else "Resistance Zone"
            if c["low_bounces"] > 0 and c["high_bounces"] > 0:
                role = f"S/R Flip ({'Support' if is_support else 'Resistance'})"

            dir_bias, level_color = _direction_bias_and_color(c["low_bounces"], c["high_bounces"])

            t_factor = min(max((bounces - 2) / 6.0, 0.0), 1.0)
            stroke_op = round(0.40 + t_factor * 0.60, 2)
            fill_op = round(0.08 + t_factor * 0.22, 2)
            w = round(1.2 + t_factor * 2.6, 1)

            upper_touches = sum(1 for p in c["points"] if p["price"] >= (min_p + 0.55 * spread))
            lower_touches = sum(1 for p in c["points"] if p["price"] <= (min_p + 0.45 * spread))
            middle_touches = max(0, bounces - upper_touches - lower_touches)

            if lower_touches > upper_touches:
                stronger_line = "lower"
                remark_detail = f"[Lower: {lower_touches}x ★ / Upper: {upper_touches}x]"
            elif upper_touches > lower_touches:
                stronger_line = "upper"
                remark_detail = f"[Upper: {upper_touches}x ★ / Lower: {lower_touches}x]"
            else:
                stronger_line = "equal"
                remark_detail = f"[{upper_touches}x Upper / {lower_touches}x Lower]"

            candidate_rects.append({
                "id": f"sr_rect_{idx}_{int(min_p)}_{int(max_p)}",
                "type": "rect",
                "time1": c["min_time"],
                "time2": last_time + future_extension_sec,
                "price1": max_p,
                "price2": min_p,
                "color": level_color,
                "direction_bias": dir_bias,
                "low_bounces": c["low_bounces"],
                "high_bounces": c["high_bounces"],
                "width": w,
                "opacity": stroke_op,
                "fill_opacity": fill_op,
                "remark": f"{(origin_tag + ' • ') if origin_tag else ''}{role} ({bounces}x) {remark_detail} ₹{min_p:.1f} - ₹{max_p:.1f}",
                "is_sr_auto": True,
                "is_local": False,
                "origin": origin_tag or "Major",
                "timeframe_tag": origin_tag or "Major",
                "is_support": is_support,
                "category": "support" if is_support else "resistance",
                "role": role,
                "bounces": bounces,
                "min_price": min_p,
                "max_price": max_p,
                "avg_price": avg_p,
                "spread": round(spread, 2),
                "upper_bounces": upper_touches,
                "lower_bounces": lower_touches,
                "middle_bounces": middle_touches,
                "stronger_line": stronger_line,
                "upper_color": "#ffd700" if stronger_line == "upper" else level_color,
                "lower_color": "#ffd700" if stronger_line == "lower" else level_color,
                "upper_width": round(w * 1.15, 1) if stronger_line == "upper" else round(max(1.5, w * 0.75), 1),
                "lower_width": round(w * 1.15, 1) if stronger_line == "lower" else round(max(1.5, w * 0.75), 1),
            })

    # Combine lines & rectangles, prioritize nearest to current_price (no 5+5 split)
    all_candidates = candidate_rects + candidate_lines
    if cur_p is not None:
        all_candidates.sort(key=lambda s: (abs(s["avg_price"] - cur_p), -s["bounces"], s["spread"]))
    else:
        all_candidates.sort(key=lambda s: (-s["bounces"], s["spread"]))

    selected: List[Dict[str, Any]] = []
    for item in all_candidates:
        if item["type"] == "line":
            inside_rect = any(
                (r["min_price"] - 1.0) <= item["avg_price"] <= (r["max_price"] + 1.0)
                for r in selected if r.get("type") == "rect"
            )
            if inside_rect:
                continue
        if any(abs(item["avg_price"] - s["avg_price"]) < min_price_gap for s in selected):
            continue
        selected.append(item)
        if len(selected) >= max_total:
            break

    return selected


def detect_local_support_resistance(
    df_5m: pd.DataFrame,
    major_levels: List[Dict[str, Any]],
    days_back: int = 10,
    swing_window: int = 2,
    line_tolerance: float = 0.5,
    line_max_spread: float = 1.0,
    min_bounces: int = 2,
    max_local: int = 3,
    min_price_gap: float = 10.0,
    major_clash_gap: float = 10.0,
    future_candles: int = 100,
    current_price: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Detects short-term Local Support and Resistance lines over recent trading days (last 10 days).
    Uses a 2-bar pivot window, strict ±0.5 pt tolerance (max spread <= 1.0 pt), min 2 bounces,
    and returns the nearest 3 local S&R lines to live price.
    """
    if df_5m is None or df_5m.empty:
        return []

    unique_days = sorted(df_5m.index.normalize().unique())
    days = unique_days[-days_back:] if len(unique_days) >= days_back else unique_days
    df_local = df_5m[df_5m.index.normalize().isin(days)].copy()

    if len(df_local) < swing_window * 3:
        return []

    cur_p = current_price
    if cur_p is None and "close" in df_local:
        try:
            cur_p = float(df_local["close"].iloc[-1])
        except Exception:
            cur_p = None

    pivots, clusters, last_time, bar_sec = _collect_pivots_and_enrich_clusters(
        df_local,
        swing_window=swing_window,
        line_tolerance=line_tolerance,
        line_max_spread=line_max_spread,
    )
    if not pivots:
        return []

    future_extension_sec = future_candles * bar_sec

    candidate_lines: List[Dict[str, Any]] = []
    for idx, c in enumerate(clusters):
        bounces = len(c["points"])
        spread = c["max_price"] - c["min_price"]
        if bounces >= min_bounces and spread <= line_max_spread:
            avg_p = round(c["avg_price"], 2)
            if cur_p is not None:
                is_support = avg_p < cur_p
            else:
                is_support = c["low_bounces"] >= c["high_bounces"]
            role = "Local Support" if is_support else "Local Resistance"
            if c["low_bounces"] > 0 and c["high_bounces"] > 0:
                role = "Local S/R"

            dir_bias, level_color = _direction_bias_and_color(c["low_bounces"], c["high_bounces"])

            # Dynamic Visibility & Thickness Scaling for Local Lines (2x to 8x+)
            t_factor = min(max((bounces - 2) / 6.0, 0.0), 1.0)
            stroke_op = round(0.45 + t_factor * 0.50, 2)
            w = round(1.3 + t_factor * 3.0, 1)

            candidate_lines.append({
                "id": f"sr_local_{idx}_{int(avg_p)}",
                "type": "line",
                "time1": c["min_time"],
                "time2": last_time + future_extension_sec,
                "price1": avg_p,
                "price2": avg_p,
                "color": level_color,
                "direction_bias": dir_bias,
                "low_bounces": c["low_bounces"],
                "high_bounces": c["high_bounces"],
                "width": w,
                "opacity": stroke_op,
                "remark": f"{role} ({bounces}x) ₹{avg_p:.2f}",
                "is_sr_auto": True,
                "is_local": True,
                "origin": "LOCAL",
                "timeframe_tag": "LOCAL",
                "role": role,
                "is_support": is_support,
                "category": "support" if is_support else "resistance",
                "bounces": bounces,
                "avg_price": avg_p,
                "spread": round(spread, 2),
            })

    if cur_p is not None:
        candidate_lines.sort(
            key=lambda s: (abs(s["avg_price"] - cur_p), -s["bounces"], s["spread"]),
        )
    else:
        candidate_lines.sort(key=lambda s: (s["bounces"], -s["spread"]), reverse=True)

    filtered_local: List[Dict[str, Any]] = []
    for cand in candidate_lines:
        clash_major = any(abs(cand["avg_price"] - m["avg_price"]) < major_clash_gap for m in major_levels)
        clash_local = any(abs(cand["avg_price"] - l["avg_price"]) < min_price_gap for l in filtered_local)
        if not clash_major and not clash_local:
            filtered_local.append(cand)
            if len(filtered_local) >= max_local:
                break

    return filtered_local


def combine_sr_levels(
    levels_1m: List[Dict[str, Any]],
    levels_2m: List[Dict[str, Any]],
    price_tolerance: float = 8.0,
    current_price: Optional[float] = None,
    max_support: int = 4,
    max_resistance: int = 4,
    max_rects: int = 3,
    max_total: int = 12,
) -> List[Dict[str, Any]]:
    """
    Combines 1-Month (1M / 20 trading days) and 2-Month (2M / 45 trading days) Support & Resistance levels.
    
    Rules:
    - Confluence Merging:
      If a 1M level and 2M level share polarity (both Support or both Resistance) and their prices
      are within <= price_tolerance (default 8.0 points):
      - They are merged into a single high-impact Confluence Level.
      - Price: Average price of the two levels.
      - Bounces: max(bounces_1m, bounces_2m) + (1 bonus bounce if min(b1, b2) >= 3).
      - Tagged: origin="1M + 2M Confluence", timeframe_tag="1M + 2M Confluence", is_confluence=True.
      - Color: Pure White (#ffffff), thickness boosted (+1.0px up to 5.0px), opacity 1.0.
      - Role: "Strong Support (1M+2M Confluence)" or "Strong Resistance (1M+2M Confluence)".
    - Unique Retained Levels:
      - Unique 1M levels: Tagged origin="1M Swing / Local", timeframe_tag="1M Swing / Local", is_confluence=False.
      - Unique 2M levels: Tagged origin="2M Macro", timeframe_tag="2M Macro", is_confluence=False.
    - Rectangle Merging:
      - If a line falls within or adjacent to a rectangle zone, it merges into the rectangle zone,
        boosting the rectangle's touches and tagging it as 1M + 2M Confluence.
    - Capped to max_total (prioritizing confluence and highest touches).
    """
    import copy
    copied_1m = [copy.deepcopy(x) for x in (levels_1m or [])]
    copied_2m = [copy.deepcopy(x) for x in (levels_2m or [])]

    for l in copied_1m:
        is_supp = l.get("is_support", "Support" in l.get("role", "") or "support" in l.get("category", ""))
        l["is_support"] = is_supp
        l["origin"] = "1M Swing / Local"
        l["timeframe_tag"] = "1M Swing / Local"
        l["is_confluence"] = False

    for l in copied_2m:
        is_supp = l.get("is_support", "Support" in l.get("role", "") or "support" in l.get("category", ""))
        l["is_support"] = is_supp
        l["origin"] = "2M Macro"
        l["timeframe_tag"] = "2M Macro"
        l["is_confluence"] = False

    matched_2m_idx = set()
    combined_raw: List[Dict[str, Any]] = []

    for l1 in copied_1m:
        l1_p = float(l1.get("avg_price", l1.get("price1", 0.0)))
        l1_is_supp = l1["is_support"]
        l1_is_rect = l1.get("type") == "rect"

        best_match_idx = None
        best_dist = float("inf")

        for idx, l2 in enumerate(copied_2m):
            if idx in matched_2m_idx:
                continue
            if l2["is_support"] != l1_is_supp:
                continue

            l2_p = float(l2.get("avg_price", l2.get("price1", 0.0)))
            l2_is_rect = l2.get("type") == "rect"

            if not l1_is_rect and not l2_is_rect:
                dist = abs(l1_p - l2_p)
            elif l1_is_rect and not l2_is_rect:
                min_p = float(l1.get("min_price", l1_p - 4.0))
                max_p = float(l1.get("max_price", l1_p + 4.0))
                if min_p - price_tolerance <= l2_p <= max_p + price_tolerance:
                    dist = 0.0
                else:
                    dist = min(abs(l2_p - min_p), abs(l2_p - max_p))
            elif not l1_is_rect and l2_is_rect:
                min_p = float(l2.get("min_price", l2_p - 4.0))
                max_p = float(l2.get("max_price", l2_p + 4.0))
                if min_p - price_tolerance <= l1_p <= max_p + price_tolerance:
                    dist = 0.0
                else:
                    dist = min(abs(l1_p - min_p), abs(l1_p - max_p))
            else:
                dist = abs(l1_p - l2_p)

            if dist <= price_tolerance and dist < best_dist:
                best_dist = dist
                best_match_idx = idx

        if best_match_idx is not None:
            matched_2m_idx.add(best_match_idx)
            l2 = copied_2m[best_match_idx]
            l2_p = float(l2.get("avg_price", l2.get("price1", 0.0)))
            l2_is_rect = l2.get("type") == "rect"

            b1 = int(l1.get("bounces", 3))
            b2 = int(l2.get("bounces", 3))
            comb_bounces = max(b1, b2) + (1 if min(b1, b2) >= 3 else 0)
            comb_p = round((l1_p + l2_p) / 2.0, 2)
            comb_spread = round(max(float(l1.get("spread", 0.0)), float(l2.get("spread", 0.0))), 2)
            is_supp = l1_is_supp
            base_role = "Support" if is_supp else "Resistance"
            role_text = f"Strong {base_role} (1M+2M Confluence)"

            # If either is rectangle, produce merged rectangle
            if l1_is_rect or l2_is_rect:
                rect_obj = l1 if l1_is_rect else l2
                other_obj = l2 if l1_is_rect else l1
                other_p = float(other_obj.get("avg_price", other_obj.get("price1", 0.0)))
                min_p = round(min(float(rect_obj.get("min_price", rect_obj.get("price2", comb_p))), other_p), 2)
                max_p = round(max(float(rect_obj.get("max_price", rect_obj.get("price1", comb_p))), other_p), 2)
                w = round(min(max(float(l1.get("width", 2.0)), float(l2.get("width", 2.0))) + 0.8, 5.0), 1)

                comb_level = {
                    "id": f"sr_comb_rect_{int(min_p)}_{int(max_p)}",
                    "type": "rect",
                    "time1": min(l1.get("time1", 0), l2.get("time1", 0)),
                    "time2": max(l1.get("time2", 0), l2.get("time2", 0)),
                    "price1": max_p,
                    "price2": min_p,
                    "color": "#ffffff",
                    "width": w,
                    "opacity": 1.0,
                    "fill_opacity": 0.16,
                    "remark": f"{role_text} Zone ({comb_bounces}x) ₹{min_p:.1f} - ₹{max_p:.1f}",
                    "is_sr_auto": True,
                    "is_confluence": True,
                    "origin": "1M + 2M Confluence",
                    "timeframe_tag": "1M + 2M Confluence",
                    "role": f"{role_text} Zone",
                    "is_support": is_supp,
                    "category": "support" if is_supp else "resistance",
                    "bounces": comb_bounces,
                    "min_price": min_p,
                    "max_price": max_p,
                    "avg_price": comb_p,
                    "spread": round(max_p - min_p, 2),
                    "upper_color": "#ffd700",
                    "lower_color": "#ffd700",
                    "upper_width": round(w * 1.15, 1),
                    "lower_width": round(w * 1.15, 1),
                }
            else:
                # Merged line
                w = round(min(max(float(l1.get("width", 2.0)), float(l2.get("width", 2.0))) + 1.0, 5.0), 1)
                comb_level = {
                    "id": f"sr_comb_{int(comb_p)}_{comb_bounces}x",
                    "type": "line",
                    "time1": min(l1.get("time1", 0), l2.get("time1", 0)),
                    "time2": max(l1.get("time2", 0), l2.get("time2", 0)),
                    "price1": comb_p,
                    "price2": comb_p,
                    "color": "#ffffff",
                    "width": w,
                    "opacity": 1.0,
                    "remark": f"{role_text} ({comb_bounces}x) ₹{comb_p:.2f}",
                    "is_sr_auto": True,
                    "is_confluence": True,
                    "origin": "1M + 2M Confluence",
                    "timeframe_tag": "1M + 2M Confluence",
                    "role": role_text,
                    "is_support": is_supp,
                    "category": "support" if is_supp else "resistance",
                    "bounces": comb_bounces,
                    "avg_price": comb_p,
                    "spread": comb_spread,
                }
            combined_raw.append(comb_level)
        else:
            combined_raw.append(l1)

    for idx, l2 in enumerate(copied_2m):
        if idx not in matched_2m_idx:
            combined_raw.append(l2)

    # De-duplicate any remaining clashing levels (within 10.0 pts)
    sorted_raw = sorted(
        combined_raw,
        key=lambda x: (
            1 if x.get("is_confluence") else 0,
            x.get("bounces", 0),
            -abs(x.get("avg_price", 0.0) - (current_price or 0.0)) if current_price else 0
        ),
        reverse=True
    )

    filtered_combined: List[Dict[str, Any]] = []
    for item in sorted_raw:
        item_p = float(item.get("avg_price", item.get("price1", 0.0)))
        item_is_supp = item.get("is_support", True)
        clash = False
        for ex in filtered_combined:
            if ex.get("is_support") == item_is_supp:
                ex_p = float(ex.get("avg_price", ex.get("price1", 0.0)))
                if abs(item_p - ex_p) < 10.0:
                    clash = True
                    break
        if not clash:
            filtered_combined.append(item)

    # Separate Supports and Resistances and cap them
    supports = [l for l in filtered_combined if l.get("is_support")]
    resistances = [l for l in filtered_combined if not l.get("is_support")]

    if current_price is not None:
        supports.sort(key=lambda s: (-1 if s.get("is_confluence") else 0, -s.get("bounces", 0), abs(s.get("avg_price", current_price) - current_price)))
        resistances.sort(key=lambda r: (-1 if r.get("is_confluence") else 0, -r.get("bounces", 0), abs(r.get("avg_price", current_price) - current_price)))
    else:
        supports.sort(key=lambda s: (-1 if s.get("is_confluence") else 0, -s.get("bounces", 0)))
        resistances.sort(key=lambda r: (-1 if r.get("is_confluence") else 0, -r.get("bounces", 0)))

    eff_supp = max_support if max_support > 0 else 4
    eff_res = max_resistance if max_resistance > 0 else 4
    final_levels = supports[:eff_supp] + resistances[:eff_res]

    # Re-sort final levels by bounces descending
    final_levels.sort(key=lambda s: (-1 if s.get("is_confluence") else 0, -s.get("bounces", 0)))

    if len(final_levels) > max_total:
        final_levels = final_levels[:max_total]

    return final_levels


def combine_multi_period_sr(
    periods_with_tags: List[tuple[str, List[Dict[str, Any]]]],
    price_tolerance: float = 1.0,
    current_price: Optional[float] = None,
    max_support: int = 4,
    max_resistance: int = 4,
    max_rects: int = 3,
    max_total: int = 12,
    confluence_title: str = "Multi-Month Confluence",
    require_min_tags: int = 2,
) -> List[Dict[str, Any]]:
    """
    Combines Support & Resistance levels across multiple rolling monthly horizons (e.g. 1M, 2M, 3M, 4M).
    Clusters levels within tight price_tolerance (default 4.0 points) with matching polarity.
    Prioritizes genuine multi-horizon overlap (tag_count >= require_min_tags) so switching durations
    and confluences displays genuinely distinct, authentic institutional S&R levels.
    """
    raw_items = []
    for tag, lvls in periods_with_tags:
        for l in (lvls or []):
            item = copy.deepcopy(l)
            item["_tag"] = tag
            raw_items.append(item)

    if not raw_items:
        return []

    supports = [x for x in raw_items if x.get("is_support", "Support" in x.get("role", ""))]
    resistances = [x for x in raw_items if not x.get("is_support", "Support" in x.get("role", ""))]

    def _cluster_side(items: List[Dict[str, Any]], is_support: bool) -> List[Dict[str, Any]]:
        clusters = []
        for it in items:
            p = float(it.get("avg_price", it.get("price1", 0.0)))
            matched = False
            for c in clusters:
                c_p = c["avg_p"]
                if abs(p - c_p) <= price_tolerance:
                    c["items"].append(it)
                    c["prices"].append(p)
                    c["avg_p"] = sum(c["prices"]) / len(c["prices"])
                    matched = True
                    break
            if not matched:
                clusters.append({
                    "items": [it],
                    "prices": [p],
                    "avg_p": p,
                })

        merged_levels = []
        for idx, c in enumerate(clusters):
            c_items = c["items"]
            tags = list(dict.fromkeys(x["_tag"] for x in c_items))
            bounces_list = [x.get("bounces", 3) for x in c_items]
            max_b = max(bounces_list)
            comb_bounces = max_b + (len(tags) - 1)
            comb_p = round(c["avg_p"], 2)
            is_rect = any(x.get("type") == "rect" for x in c_items)
            all_local = all(x.get("is_local") for x in c_items)
            base_role = "Support" if is_support else "Resistance"

            is_confluence = (len(tags) > 1) and not all_local
            if all_local:
                role_label = c_items[0].get("role", f"Local {base_role}")
            elif len(tags) >= 4:
                role_label = f"Ultra-Strong {base_role} (All 4M Confluence)"
            elif len(tags) == 3:
                role_label = f"Strong {base_role} (1,2,3M Confluence)"
            elif len(tags) == 2:
                role_label = f"Strong {base_role} ({'+'.join(tags)} Confluence)"
            else:
                role_label = c_items[0].get("role", f"Major {base_role}")

            w = round(min(max(float(x.get("width", 2.0)) for x in c_items) + (1.0 if is_confluence else 0.0), 5.0), 1)
            time1 = min(x.get("time1", 0) for x in c_items)
            time2 = max(x.get("time2", 0) for x in c_items)
            low_b = sum(int(x.get("low_bounces", 0)) for x in c_items)
            high_b = sum(int(x.get("high_bounces", 0)) for x in c_items)
            dir_bias, level_color = _direction_bias_and_color(low_b, high_b)

            if is_rect:
                min_p = round(min(float(x.get("min_price", comb_p - 1.0)) for x in c_items), 2)
                max_p = round(max(float(x.get("max_price", comb_p + 1.0)) for x in c_items), 2)
                merged_levels.append({
                    "id": f"sr_multi_rect_{int(min_p)}_{int(max_p)}_{idx}",
                    "type": "rect",
                    "time1": time1,
                    "time2": time2,
                    "price1": max_p,
                    "price2": min_p,
                    "color": level_color,
                    "direction_bias": dir_bias,
                    "low_bounces": low_b,
                    "high_bounces": high_b,
                    "width": w,
                    "opacity": 1.0,
                    "fill_opacity": 0.16,
                    "remark": f"{role_label} Zone ({comb_bounces}x) ₹{min_p:.1f} - ₹{max_p:.1f}",
                    "is_sr_auto": True,
                    "is_local": all_local,
                    "is_confluence": is_confluence,
                    "tag_count": len(tags),
                    "origin": "+".join(tags),
                    "timeframe_tag": "+".join(tags),
                    "role": f"{role_label} Zone",
                    "is_support": is_support,
                    "category": "support" if is_support else "resistance",
                    "bounces": comb_bounces,
                    "min_price": min_p,
                    "max_price": max_p,
                    "avg_price": comb_p,
                    "spread": round(max_p - min_p, 2),
                    "upper_color": "#ffd700",
                    "lower_color": "#ffd700",
                    "upper_width": round(w * 1.15, 1),
                    "lower_width": round(w * 1.15, 1),
                })
            else:
                merged_levels.append({
                    "id": f"sr_multi_line_{int(comb_p)}_{comb_bounces}x_{idx}",
                    "type": "line",
                    "time1": time1,
                    "time2": time2,
                    "price1": comb_p,
                    "price2": comb_p,
                    "color": level_color,
                    "direction_bias": dir_bias,
                    "low_bounces": low_b,
                    "high_bounces": high_b,
                    "width": w,
                    "opacity": max((float(x.get("opacity", 0.5)) for x in c_items), default=0.5) if all_local else 1.0,
                    "remark": f"{role_label} ({comb_bounces}x) ₹{comb_p:.2f}",
                    "is_sr_auto": True,
                    "is_local": all_local,
                    "is_confluence": is_confluence,
                    "tag_count": len(tags),
                    "origin": "LOCAL" if all_local else "+".join(tags),
                    "timeframe_tag": "LOCAL" if all_local else "+".join(tags),
                    "role": role_label,
                    "is_support": is_support,
                    "category": "support" if is_support else "resistance",
                    "bounces": comb_bounces,
                    "avg_price": comb_p,
                    "spread": round(max(float(x.get("spread", 0.0)) for x in c_items), 2),
                })
        return merged_levels

    merged_supp = _cluster_side(supports, is_support=True)
    merged_res = _cluster_side(resistances, is_support=False)
    combined_all = merged_supp + merged_res

    def _nearest_rank(x: Dict[str, Any]) -> tuple:
        dist = abs(x.get("avg_price", current_price) - current_price) if current_price is not None else 0.0
        t_cnt = int(x.get("tag_count", 1))
        meets_conf = 0 if t_cnt >= require_min_tags else 1
        return (meets_conf, dist, -x.get("bounces", 0))

    combined_all.sort(key=_nearest_rank)
    selected: List[Dict[str, Any]] = []
    for item in combined_all:
        if any(abs(item.get("avg_price", 0.0) - s.get("avg_price", 0.0)) < 10.0 for s in selected):
            continue
        selected.append(item)
        if len(selected) >= max_total:
            break
    return selected



def calculate_sr_periods(
    df_5m: pd.DataFrame,
    current_price: Optional[float] = None,
    max_support: int = 8,
    max_resistance: int = 8,
    max_rects: int = 8,
    rect_min_bounces: int = 4,
    include_local: bool = True,
    max_local: int = 3,
    days_back: int = 10,
    max_total: int = 8,
    future_candles: int = 100,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Calculates Support & Resistance levels per monthly horizon:
    - 1M (last 20 days): Line min 4 touches (±0.4pt, spread<=1.0), Rect min 5 touches (±0.8pt, spread<=2.0)
    - 2M (last 45 days): Line min 5 touches (±0.5pt, spread<=1.0), Rect min 6 touches (±1.0pt, spread<=2.0)
    - 3M (last 65 days): Line min 6 touches (±0.75pt, spread<=1.5), Rect min 7 touches (±1.1pt, spread<=2.2)
    - 4M (last 90 days): Line min 8 touches (±0.85pt, spread<=1.5), Rect min 9 touches (±1.3pt, spread<=2.4)
    - Minimum distance between any two lines/zones: 10 points
    - 1&2&3&4 (All 90D): Line min 5 touches (±0.5pt, spread<=1.0), Rect min 6 touches (±1.0pt, spread<=2.0)
    - Local S&R: Nearest 3 lines (min 2 touches, ±0.5pt, min 10pt gap)
    - Top 8 nearest levels to live price per period.
    """
    if df_5m is None or df_5m.empty:
        return {"1m": [], "2m": [], "3m": [], "4m": [], "1_2m": [], "1_2_3m": [], "all": [], "combined": [], "major_1m": [], "major_2m": [], "major_3m": [], "major_4m": [], "local_1m": [], "local_2m": [], "local": []}

    cur_p = current_price
    if cur_p is None and df_5m is not None and not df_5m.empty and "close" in df_5m:
        try:
            cur_p = float(df_5m["close"].iloc[-1])
        except Exception:
            cur_p = None

    unique_days = sorted(df_5m.index.normalize().unique())

    # 1 Month (last 20 trading days): Line >= 4 (±0.4, spread <= 1.0), Rect >= 5 (±0.8, spread <= 2.0)
    days_1m = unique_days[-20:] if len(unique_days) >= 20 else unique_days
    df_1m = df_5m[df_5m.index.normalize().isin(days_1m)].copy()
    major_1m = detect_support_resistance(
        df_1m,
        current_price=cur_p,
        line_tolerance=0.4,
        line_max_spread=1.0,
        line_min_bounces=4,
        rect_tolerance=0.8,
        rect_max_spread=2.0,
        rect_min_bounces=5,
        min_price_gap=10.0,
        max_total=max_total,
        future_candles=future_candles,
        origin_tag="1M",
    )

    # 2 Months (last 45 trading days): Line >= 5 (±0.5, spread <= 1.0), Rect >= 6 (±1.0, spread <= 2.0)
    days_2m = unique_days[-45:] if len(unique_days) >= 45 else unique_days
    df_2m = df_5m[df_5m.index.normalize().isin(days_2m)].copy()
    major_2m = detect_support_resistance(
        df_2m,
        current_price=cur_p,
        line_tolerance=0.5,
        line_max_spread=1.0,
        line_min_bounces=5,
        rect_tolerance=1.0,
        rect_max_spread=2.0,
        rect_min_bounces=6,
        min_price_gap=10.0,
        max_total=max_total,
        future_candles=future_candles,
        origin_tag="2M",
    )

    # 3 Months (last 65 trading days): Line >= 6 (±0.75, spread <= 1.5), Rect >= 7 (±1.1, spread <= 2.2)
    days_3m = unique_days[-65:] if len(unique_days) >= 65 else unique_days
    df_3m = df_5m[df_5m.index.normalize().isin(days_3m)].copy()
    major_3m = detect_support_resistance(
        df_3m,
        current_price=cur_p,
        line_tolerance=0.75,
        line_max_spread=1.5,
        line_min_bounces=6,
        rect_tolerance=1.1,
        rect_max_spread=2.2,
        rect_min_bounces=7,
        min_price_gap=10.0,
        max_total=max_total,
        future_candles=future_candles,
        origin_tag="3M",
    )

    # 4 Months (last 90 trading days): Line >= 8 (±0.85, spread <= 1.5), Rect >= 9 (±1.3, spread <= 2.4)
    days_4m = unique_days[-90:] if len(unique_days) >= 90 else unique_days
    df_4m = df_5m[df_5m.index.normalize().isin(days_4m)].copy()
    major_4m = detect_support_resistance(
        df_4m,
        current_price=cur_p,
        line_tolerance=0.85,
        line_max_spread=1.5,
        line_min_bounces=8,
        rect_tolerance=1.3,
        rect_max_spread=2.4,
        rect_min_bounces=9,
        min_price_gap=10.0,
        max_total=max_total,
        future_candles=future_candles,
        origin_tag="4M",
    )

    # Local S&R (last 10 trading days, min 2 bounces, ±0.5pt tolerance, nearest 3 lines, 10pt gap)
    if include_local and max_local > 0:
        local_pool = detect_local_support_resistance(
            df_5m,
            [],
            days_back=days_back,
            line_tolerance=0.5,
            line_max_spread=1.0,
            min_bounces=2,
            min_price_gap=10.0,
            major_clash_gap=10.0,
            max_local=max_local + 5,
            future_candles=future_candles,
            current_price=cur_p,
        )
    else:
        local_pool = []

    def _attach_local(majors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not include_local or not local_pool:
            return list(majors)
        non_clash = [
            copy.deepcopy(loc)
            for loc in local_pool
            if not any(abs(loc["avg_price"] - m["avg_price"]) < 10.0 for m in majors)
        ][:max_local]
        return list(majors) + non_clash

    local_1m = _attach_local(major_1m)[len(major_1m):]
    local_2m = _attach_local(major_2m)[len(major_2m):]

    levels_1m = _attach_local(major_1m)
    levels_2m = _attach_local(major_2m)
    levels_3m = _attach_local(major_3m)
    levels_4m = _attach_local(major_4m)

    # Pure Multi-Month Confluences computed STRICTLY on Major levels (not diluted by Local lines)
    conf_1_2m = combine_multi_period_sr(
        [("1M", major_1m), ("2M", major_2m)],
        price_tolerance=1.0,
        current_price=cur_p,
        max_support=max_support,
        max_resistance=max_resistance,
        max_rects=max_rects,
        max_total=max_total,
        confluence_title="1M+2M Confluence",
        require_min_tags=2,
    )
    levels_1_2m = _attach_local(conf_1_2m)

    conf_1_2_3m = combine_multi_period_sr(
        [("1M", major_1m), ("2M", major_2m), ("3M", major_3m)],
        price_tolerance=1.0,
        current_price=cur_p,
        max_support=max_support,
        max_resistance=max_resistance,
        max_rects=max_rects,
        max_total=max_total,
        confluence_title="1,2,3M Confluence",
        require_min_tags=2,
    )
    levels_1_2_3m = _attach_local(conf_1_2_3m)

    # 1&2&3&4 (All 4 Months / 90D): Line >= 5 (±0.5, spread <= 1.0), Rect >= 6 (±1.0, spread <= 2.0)
    major_all = detect_support_resistance(
        df_4m,
        current_price=cur_p,
        line_tolerance=0.5,
        line_max_spread=1.0,
        line_min_bounces=5,
        rect_tolerance=1.0,
        rect_max_spread=2.0,
        rect_min_bounces=6,
        min_price_gap=10.0,
        max_total=max_total,
        future_candles=future_candles,
        origin_tag="1&2&3&4",
    )
    levels_all = _attach_local(major_all)

    return {
        "1m": levels_1m,
        "2m": levels_2m,
        "3m": levels_3m,
        "4m": levels_4m,
        "1_2m": levels_1_2m,
        "1_2_3m": levels_1_2_3m,
        "all": levels_all,
        "combined": levels_all,
        "major_1m": major_1m,
        "major_2m": major_2m,
        "major_3m": major_3m,
        "major_4m": major_4m,
        "local_1m": local_1m,
        "local_2m": local_2m,
        "local": local_pool[:max_local],
    }


def update_or_get_sr_levels(
    df_5m: pd.DataFrame,
    current_price: Optional[float] = None,
    force: bool = False,
    now_dt: Optional[datetime] = None,
    max_support: int = 8,
    max_resistance: int = 8,
    max_rects: int = 8,
    rect_min_bounces: int = 4,
    include_local: bool = True,
    max_local: int = 3,
    days_back: int = 10,
    max_total: int = 8,
    future_candles: int = 100,
    filepath: Optional[str] = None,
) -> Dict[str, Any]:
    """
    24H Live S&R Trading Engine:
    
    1. 24H Any Time Update:
       - Any time the user opens the code or requests levels, S&R updates dynamically according to the newest candles.
       - Continuously updates live when new candles form or price moves.
       - Mode: '24h_live_updated'.
       
    2. Forward Projection (Current Candle + Next 100 Candles):
       - Lines and rectangle zones extend from their touch pivots through the current candle
         and forward for 100 candles into the future (future_candles=100 -> 30,000 seconds).
         
    3. Strictly Limited Levels (Max 8 to 10 Levels Total):
       - ▲ Resistance: Max 4 lines above price (strongest levels closest to price).
       - ▼ Support: Max 4 lines below price (strongest levels closest to price).
       - ■ Rectangles: Max 3 major flip zones (only levels with >= 6x bounces).
       - ┄ Local S&R: Max 4 short-term lines (recent 5-7 days).
       - Total on chart strictly capped to max 10 levels.
       - Purges and replaces old lines with newly generated lines.
    """
    if now_dt is None:
        now_ist = datetime.now(IST)
    elif now_dt.tzinfo is None:
        now_ist = now_dt.replace(tzinfo=IST)
    else:
        now_ist = now_dt.astimezone(IST)

    cached_data = load_sr_cache_from_disk(filepath)

    if df_5m is None or df_5m.empty:
        if cached_data is not None:
            cached_data["mode"] = "24h_live_updated"
            return cached_data
        return {
            "mode": "empty",
            "is_within_window": True,
            "periods": {"1m": [], "2m": [], "3m": [], "4m": [], "1_2m": [], "1_2_3m": [], "all": [], "combined": [], "major_1m": [], "major_2m": [], "major_3m": [], "major_4m": []}
        }

    cur_p = current_price
    if cur_p is None and not df_5m.empty and "close" in df_5m:
        try:
            cur_p = float(df_5m["close"].iloc[-1])
        except Exception:
            cur_p = None

    last_candle_ts = str(df_5m.index[-1]) if len(df_5m) > 0 else ""
    candle_count = len(df_5m)

    # Fast cache check: if not forced and cached data already matches current candle count & ts & future_candles
    if not force and cached_data is not None:
        c_count = cached_data.get("last_candle_count")
        c_ts = cached_data.get("last_candle_ts")
        c_fut = cached_data.get("future_candles", 100)
        c_lim = cached_data.get("limits", {})
        if (
            cached_data.get("algo_version") == "v10_10pt_all4"
            and c_count == candle_count
            and c_ts == last_candle_ts
            and c_fut == future_candles
            and c_lim.get("max_total") == max_total
            and c_lim.get("max_local") == max_local
        ):
            cached_data["mode"] = "24h_live_updated"
            cached_data["is_within_window"] = True
            return cached_data

    # Otherwise (new candle added, or code opened, or price moved, or forced):
    # Calculate fresh new lines with current candle + next 100 candles
    computed = calculate_sr_periods(
        df_5m,
        current_price=cur_p,
        max_support=max_support,
        max_resistance=max_resistance,
        max_rects=max_rects,
        rect_min_bounces=rect_min_bounces,
        include_local=include_local,
        max_local=max_local,
        days_back=days_back,
        max_total=max_total,
        future_candles=future_candles,
    )

    new_cache = {
        "algo_version": "v10_10pt_all4",
        "last_updated_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
        "last_updated_iso": now_ist.isoformat(),
        "updated_date": now_ist.strftime("%Y-%m-%d"),
        "window": "24H_live",
        "mode": "24h_live_updated",
        "is_within_window": True,
        "window_rule": "24H Live: S&R updates anytime code runs and updates live with new candles (current + next 100 candles).",
        "current_price": round(cur_p, 2) if cur_p else None,
        "last_candle_count": candle_count,
        "last_candle_ts": last_candle_ts,
        "future_candles": future_candles,
        "limits": {
            "max_support": max_support,
            "max_resistance": max_resistance,
            "max_rects": max_rects,
            "rect_min_bounces": rect_min_bounces,
            "max_local": max_local,
            "days_back": days_back,
            "max_total": max_total,
        },
        "periods": computed,
    }

    # Replace old lines completely with new lines on disk
    save_sr_cache_to_disk(new_cache, filepath)
    logger.info(
        "[%s] 24H Live S&R updated with 4M candles (2M: %d, 4M: %d, 1&2M: %d, 1,2,3M: %d, All 4M: %d, candles=%d, future=%d).",
        now_ist.strftime("%H:%M:%S IST"),
        len(computed.get("2m", [])),
        len(computed.get("4m", [])),
        len(computed.get("1_2m", [])),
        len(computed.get("1_2_3m", [])),
        len(computed.get("all", [])),
        candle_count,
        future_candles,
    )
    return new_cache


def calculate_timeframe_sr(
    df: pd.DataFrame,
    timeframe: str = "5m",
    current_price: Optional[float] = None,
    max_support: int = 4,
    max_resistance: int = 4,
    max_rects: int = 3,
    include_local: bool = True,
    max_local: int = 4,
) -> List[Dict[str, Any]]:
    """
    Computes Support & Resistance levels tailored specifically to each individual timeframe:
    - 5m: Strict ±1.0pt tolerance (4-bar window, max spread 2.0pt, min 2 bounces + up to 4 local).
    - 15m: Tactical swing barriers (3-bar window, ±2.5pt tolerance, min 2 bounces + local).
    - 1h: Strategic hourly supply/demand zones (2-bar window, ±5.0pt tolerance, min 2 bounces + local).
    - 1d: Macro daily structural pivots (2-bar window, ±12.0pt tolerance, min 1-2 bounces).
    """
    if df is None or df.empty:
        return []

    tf = str(timeframe).lower()
    cur_p = current_price
    if cur_p is None and not df.empty and "close" in df:
        try:
            cur_p = float(df["close"].iloc[-1])
        except Exception:
            cur_p = None

    if tf in ("1d", "d", "daily"):
        params = {
            "swing_window": 2,
            "line_tolerance": 12.0,
            "line_max_spread": 24.0,
            "line_min_bounces": 1,
            "min_price_gap": 35.0,
            "future_candles": 20,
            "origin_tag": "1D",
        }
        local_params = None
    elif tf in ("1h", "60m", "1hr", "hourly"):
        params = {
            "swing_window": 2,
            "line_tolerance": 5.0,
            "line_max_spread": 10.0,
            "line_min_bounces": 2,
            "min_price_gap": 24.0,
            "future_candles": 35,
            "origin_tag": "1H",
        }
        local_params = {
            "days_back": 15,
            "swing_window": 2,
            "line_tolerance": 4.0,
            "line_max_spread": 8.0,
            "min_price_gap": 18.0,
            "major_clash_gap": 18.0,
            "future_candles": 35,
        }
    elif tf in ("15m", "15min"):
        params = {
            "swing_window": 3,
            "line_tolerance": 2.5,
            "line_max_spread": 5.0,
            "line_min_bounces": 2,
            "min_price_gap": 16.0,
            "future_candles": 60,
            "origin_tag": "15M",
        }
        local_params = {
            "days_back": 10,
            "swing_window": 2,
            "line_tolerance": 2.0,
            "line_max_spread": 4.0,
            "min_price_gap": 12.0,
            "major_clash_gap": 12.0,
            "future_candles": 60,
        }
    else:  # default 5m
        params = {
            "swing_window": 4,
            "line_tolerance": 1.0,
            "line_max_spread": 2.0,
            "line_min_bounces": 2,
            "min_price_gap": 14.0,
            "future_candles": 100,
            "origin_tag": "5M",
        }
        local_params = {
            "days_back": 10,
            "swing_window": 2,
            "line_tolerance": 1.0,
            "line_max_spread": 2.0,
            "min_price_gap": 12.0,
            "major_clash_gap": 12.0,
            "future_candles": 100,
        }

    levels = detect_support_resistance(
        df,
        current_price=cur_p,
        max_support=max_support,
        max_resistance=max_resistance,
        max_rects=max_rects,
        **params
    )

    if include_local and local_params is not None and max_local > 0:
        local_tf = detect_local_support_resistance(
            df,
            levels,
            max_local=max_local,
            current_price=cur_p,
            **local_params,
        )
        levels.extend(local_tf)

    # Standardize colors and tags: Support = Green, Resistance = Red, Local = Soft Tint, Flip = White
    for l in levels:
        l["timeframe_tag"] = tf.upper()
        is_supp = l.get("is_support", False)
        role = l.get("role", "")
        if "Flip" in role or "Breakout" in role:
            l["color"] = "#ffffff"
        elif l.get("is_local"):
            l["color"] = "#86efac" if is_supp else "#fca5a5"
        elif is_supp or "Support" in role:
            l["color"] = "#22c55e"
        elif not is_supp or "Resistance" in role:
            l["color"] = "#ef4444"
        else:
            l["color"] = "#ffffff"

    return levels


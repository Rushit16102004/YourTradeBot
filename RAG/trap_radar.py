"""
RAG/trap_radar.py
Institutional Smart Money & Trap Radar.
Continuously scans price action, Option Chain OI walls, Session VWAP bands,
and S&R touch criteria to detect institutional retail traps in real time.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional
import pandas as pd


class TrapRadar:
    """
    Detects institutional traps and smart-money counter-positions:
    1. Bull Trap: Breakout into Call OI wall with call writing resistance.
    2. Bear Trap: Breakdown into Put OI wall with put writing support.
    3. Weak S&R Trap: Level broken with < 5 touches (smart money liquidity sweep).
    4. VWAP Exhaustion Trap: Price beyond ±1.8σ or ±2σ exhaustion band.
    5. Lunch Chop Trap: 11:30–13:15 IST low-volume option decay chop.
    """

    @staticmethod
    def get_ist_now() -> datetime.datetime:
        utc_now = datetime.datetime.now(datetime.timezone.utc)
        ist_offset = datetime.timedelta(hours=5, minutes=30)
        return (utc_now + ist_offset).replace(tzinfo=None)

    @classmethod
    def scan_active_traps(
        cls,
        spot_price: float,
        df_5m: Optional[pd.DataFrame] = None,
        indicators: Optional[Dict[str, Any]] = None,
        option_chain: Optional[Dict[str, Any]] = None,
        comb_sr: Optional[List[Dict[str, Any]]] = None,
        vix_val: float = 17.16,
        hmm_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Scans all market variables and returns active institutional traps,
        severity level, and actionable defensive instructions.
        """
        now = cls.get_ist_now()
        t = now.time()
        traps: List[Dict[str, Any]] = []

        spot = float(spot_price or 0.0)
        ind = indicators or {}
        oc = option_chain or {}
        sr_list = comb_sr or []

        vwap = float(ind.get("vwap", 0.0) or 0.0)
        vwap_u2 = float(ind.get("vwap_upper_2", 0.0) or 0.0)
        vwap_l2 = float(ind.get("vwap_lower_2", 0.0) or 0.0)
        vwap_u1 = float(ind.get("vwap_upper_1", 0.0) or 0.0)
        vwap_l1 = float(ind.get("vwap_lower_1", 0.0) or 0.0)

        max_call = float(oc.get("max_call_oi_strike", 0.0) or 0.0)
        max_put = float(oc.get("max_put_oi_strike", 0.0) or 0.0)
        pcr = float(oc.get("pcr", 1.0) or 1.0)
        bias = oc.get("institutional_bias", "NEUTRAL")

        # 1. Bull Trap / Call Wall Trap
        if max_call > 0 and spot > 0:
            call_dist = max_call - spot
            if 0 <= call_dist <= 35.0:
                traps.append({
                    "trap_id": "CALL_WALL_BULL_TRAP",
                    "type": "BULL_TRAP",
                    "severity": "CRITICAL",
                    "title": f"⚠️ Bull Trap Warning near ₹{max_call:,.0f} Call Wall",
                    "detail": (
                        f"Spot (₹{spot:,.1f}) is within {call_dist:.1f} pts of Max Call OI resistance at ₹{max_call:,.0f}. "
                        f"Institutions are actively writing calls here. Breakouts without heavy Put OI unwinding are high-probability traps."
                    ),
                    "action": f"Do NOT chase Longs/Calls here. Wait for a rejection or an institutional volume breakout above ₹{max_call:,.0f}."
                })

        # 2. Bear Trap / Put Wall Sweep
        if max_put > 0 and spot > 0:
            put_dist = spot - max_put
            if 0 <= put_dist <= 35.0:
                traps.append({
                    "trap_id": "PUT_WALL_BEAR_TRAP",
                    "type": "BEAR_TRAP",
                    "severity": "CRITICAL",
                    "title": f"⚠️ Bear Trap Warning near ₹{max_put:,.0f} Put Wall",
                    "detail": (
                        f"Spot (₹{spot:,.1f}) is within {put_dist:.1f} pts of Max Put OI support at ₹{max_put:,.0f}. "
                        f"Smart money is defending this floor. Shorting breakdowns here carries extreme bounce risk."
                    ),
                    "action": f"Avoid Shorting/Puts here. Watch for bullish wick rejections off the ₹{max_put:,.0f} support floor."
                })

        # 3. Weak S&R Trap (< 5 touches)
        if spot > 0 and sr_list:
            for sr in sr_list:
                lvl = float(sr.get("price") or sr.get("level") or 0.0)
                touches = int(sr.get("touches") or sr.get("bounces") or 0)
                if lvl > 0 and abs(spot - lvl) <= 20.0 and touches > 0 and touches < 5:
                    traps.append({
                        "trap_id": "WEAK_SR_TRAP",
                        "type": "LIQUIDITY_SWEEP",
                        "severity": "WARNING",
                        "title": f"⚠️ Liquidity Sweep Trap at S&R ₹{lvl:,.1f}",
                        "detail": (
                            f"Current price is testing S&R level ₹{lvl:,.1f} which has only {touches} touches (< 5 touch threshold). "
                            f"Smart money frequently fakes breakouts on under-tested levels to harvest retail liquidity."
                        ),
                        "action": "Strictly require > 5 confirmed touches before taking breakout entries."
                    })
                    break

        h_ctx = hmm_context or {}
        combine_dir = str(h_ctx.get("combine_dir", "") or "").upper()
        combine_reg = str(h_ctx.get("combine_regime", "") or "")
        prod_reg = str(h_ctx.get("prod_regime", "") or "")
        new_reg = str(h_ctx.get("new_regime", "") or "")

        # 4. VWAP Exhaustion Band Trap (±2.1σ; relaxed when Combine HMM confirms trend)
        if vwap > 0 and spot > 0 and vwap_u2 > 0 and vwap_l2 > 0:
            sigma_bandwidth = (vwap_u2 - vwap) / 2.0
            if sigma_bandwidth > 0:
                z_score = (spot - vwap) / sigma_bandwidth
                if z_score >= 2.1:
                    aligned = (combine_dir == "UP")
                    traps.append({
                        "trap_id": "VWAP_OVERBOUGHT_EXHAUSTION",
                        "type": "EXHAUSTION_TRAP",
                        "severity": "WARNING",
                        "title": f"⚠️ VWAP Overextension (+{z_score:.2f}σ)" + (" — Trend Aligned" if aligned else ""),
                        "detail": (
                            f"Price ₹{spot:,.1f} is +{z_score:.2f}σ above VWAP ₹{vwap:,.1f}. "
                            + ("Combine HMM is UP, so trail profits rather than shorting." if aligned else "Extreme extension without HMM trend confirmation; high mean-reversion risk.")
                        ),
                        "action": "Trail SL tightly on existing Longs; avoid chasing fresh breakouts."
                    })
                elif z_score <= -2.1:
                    aligned = (combine_dir == "DOWN")
                    traps.append({
                        "trap_id": "VWAP_OVERSOLD_EXHAUSTION",
                        "type": "EXHAUSTION_TRAP",
                        "severity": "WARNING",
                        "title": f"⚠️ VWAP Oversold Extension ({z_score:.2f}σ)" + (" — Trend Aligned" if aligned else ""),
                        "detail": (
                            f"Price ₹{spot:,.1f} is {z_score:.2f}σ below VWAP ₹{vwap:,.1f}. "
                            + ("Combine HMM is DOWN, so trail profits rather than catching knives." if aligned else "Extreme oversold extension without HMM trend confirmation; sharp short-covering risk.")
                        ),
                        "action": "Trail SL tightly on existing Shorts; avoid late short entries."
                    })

        # 5. Combine HMM Chop / Sideways Market Trap (replaces hardcoded 11:30-13:15 lunch clock)
        if combine_dir in ("NEUTRAL", "CONFLICT") or combine_reg == "Compression":
            traps.append({
                "trap_id": "HMM_CHOP_SIDEWAYS_TRAP",
                "type": "CHOP_TRAP",
                "severity": "WARNING",
                "title": "🟡 Chop / Sideways Market (Combine HMM Conflict)",
                "detail": (
                    f"Prod HMM ({prod_reg or 'N/A'}) & New HMM ({new_reg or 'N/A'}) are in conflict or Compression. "
                    f"Directional breakouts carry elevated whipsaw & option-decay risk."
                ),
                "action": "Wait for Combine HMM to align UP or DOWN, or trade only strict S&R bounces with small size."
            })

        # 6. Combine HMM Counter-Trend Breakout Trap (fakeout filter)
        if df_5m is not None and not df_5m.empty and len(df_5m) >= 21 and spot > 0 and combine_dir in ("UP", "DOWN"):
            prev_20_hi = float(df_5m["high"].iloc[-21:-1].max())
            prev_20_lo = float(df_5m["low"].iloc[-21:-1].min())
            if spot > prev_20_hi and combine_dir == "DOWN":
                traps.append({
                    "trap_id": "HMM_COUNTER_TREND_TRAP",
                    "type": "FAKEOUT_TRAP",
                    "severity": "WARNING",
                    "title": "⚠️ Counter-HMM Upside Breakout Warning",
                    "detail": (
                        f"Spot (₹{spot:,.1f}) broke above 20-bar high (₹{prev_20_hi:,.1f}) while Combine HMM is DOWN "
                        f"(Prod={prod_reg}, New={new_reg}). High fakeout / bull-trap risk."
                    ),
                    "action": "Do not chase Call breakouts unless Combine HMM flips UP."
                })
            elif spot < prev_20_lo and combine_dir == "UP":
                traps.append({
                    "trap_id": "HMM_COUNTER_TREND_TRAP",
                    "type": "FAKEOUT_TRAP",
                    "severity": "WARNING",
                    "title": "⚠️ Counter-HMM Downside Breakdown Warning",
                    "detail": (
                        f"Spot (₹{spot:,.1f}) broke below 20-bar low (₹{prev_20_lo:,.1f}) while Combine HMM is UP "
                        f"(Prod={prod_reg}, New={new_reg}). High fakeout / bear-trap risk."
                    ),
                    "action": "Do not chase Put breakdowns unless Combine HMM flips DOWN."
                })

        # Overall Status
        has_critical = any(tr["severity"] == "CRITICAL" for tr in traps)
        has_warning = any(tr["severity"] == "WARNING" for tr in traps)
        radar_status = "CRITICAL_TRAP_ACTIVE" if has_critical else "WARNING_TRAP_ACTIVE" if has_warning else "CLEAN_MARKET"
        radar_badge = "🔴 TRAP ALERT" if has_critical else "🟡 TRAP WARNING" if has_warning else "🟢 CLEAR MARKET"

        return {
            "radar_status": radar_status,
            "badge": radar_badge,
            "traps_count": len(traps),
            "traps": traps,
            "hmm_context": {
                "combine_dir": combine_dir or "N/A",
                "combine_regime": combine_reg or "N/A",
                "prod_regime": prod_reg or "N/A",
                "new_regime": new_reg or "N/A",
            },
            "vix": vix_val,
            "pcr": pcr,
            "max_call_oi": max_call,
            "max_put_oi": max_put,
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        }

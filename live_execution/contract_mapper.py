"""
Cross-Broker Contract Mapper (Angel One SmartAPI <-> Groww Trade API)
& Weekly Tuesday Expiry Engine for NIFTY Options.

Rules implemented:
- NIFTY options only (NFO / OPTIDX).
- ATM strike nearest to NIFTY spot at entry time (50-pt strike step).
- Up signal -> CE, Down signal -> PE.
- Weekly Tuesday expiry:
  * Wed, Thu, Fri, Sat, Sun, Mon -> coming Tuesday.
  * On Tuesday -> next week's Tuesday (NEVER today's expiry).
  * For market holidays -> use the actual expiry date from the instrument file.
- Verify lot size from the latest instrument file (default 65 if offline/mocked,
  strictly verified across both brokers when live masters are loaded).
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pytz
import requests

from live_execution.config import DATA_DIR, GrowwConfig

logger = logging.getLogger("ContractMapper")
IST = pytz.timezone("Asia/Kolkata")

ANGEL_SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
)
GROWW_INSTRUMENTS_CSV_URL = "https://growwapi-assets.groww.in/instruments/instrument.csv"


def _load_nse_holidays() -> Dict[str, str]:
    try:
        from engine.background_engine import NSE_HOLIDAYS_MAP
        return dict(NSE_HOLIDAYS_MAP)
    except Exception:
        return {}


@dataclass(frozen=True)
class MatchedOptionContract:
    expiry_date: str          # YYYY-MM-DD
    strike: int               # e.g. 24500
    option_type: str          # "CE" or "PE"
    lot_size: int             # verified from instrument file (e.g. 65)
    tick_size: float          # e.g. 0.05
    angel_symbol: str         # e.g. NIFTY08DEC2624500CE
    angel_token: str          # e.g. "45123"
    groww_symbol: str         # e.g. NIFTY26D0824500CE or NIFTY08DEC2624500CE
    groww_exchange_token: str
    source: str               # "live_master" | "cached_master"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def compute_atm_strike(spot_price: float, step: int = 50) -> int:
    """Returns nearest NIFTY strike (50-pt interval, half-up rounding)."""
    if spot_price <= 0:
        raise ValueError(f"Invalid NIFTY spot price: {spot_price}")
    return int((float(spot_price) + (step / 2.0)) // step) * step


def normalize_option_type(direction: str) -> str:
    d = str(direction or "").strip().upper()
    if d in ("UP", "CE", "CALL", "BULL", "BUY_CE"):
        return "CE"
    if d in ("DOWN", "PE", "PUT", "BEAR", "BUY_PE"):
        return "PE"
    raise ValueError(f"Unsupported signal direction for option type: {direction}")


def compute_nominal_target_tuesday(today_ist: date) -> date:
    """
    Weekly Tuesday expiry target:
    - Wed (2), Thu (3), Fri (4), Sat (5), Sun (6), Mon (0) -> coming Tuesday
    - Tue (1) -> next week's Tuesday (+7 days), NEVER today's expiry.
    """
    wd = today_ist.weekday()  # Mon=0, Tue=1, ..., Sun=6
    if wd == 1:
        return today_ist + timedelta(days=7)
    days_ahead = (1 - wd) % 7
    if days_ahead == 0:
        days_ahead = 7
    return today_ist + timedelta(days=days_ahead)


def select_expiry_from_available(
    today_ist: date, available_expiries: List[date]
) -> Optional[date]:
    """
    Selects the actual expiry date from the instrument file matching the Tuesday rule
    and accounting for NSE market holidays (e.g. if Tuesday is a holiday, NSE shifts
    expiry to Monday or preceding trading day).
    """
    if not available_expiries:
        return None

    target_tue = compute_nominal_target_tuesday(today_ist)
    # On Tuesday, NEVER use today's expiry
    if today_ist.weekday() == 1:
        candidates = sorted({e for e in available_expiries if e > today_ist})
    else:
        candidates = sorted({e for e in available_expiries if e >= today_ist})

    if not candidates:
        return None

    # Exact target Tuesday match
    if target_tue in candidates:
        return target_tue

    # Check if Tuesday was a holiday and expiry shifted earlier in the same target week
    week_start = target_tue - timedelta(days=6)
    same_week = [e for e in candidates if week_start <= e <= target_tue]
    if same_week:
        return same_week[-1]

    # Otherwise pick the nearest upcoming expiry after target_tue
    after = [e for e in candidates if e >= target_tue]
    return after[0] if after else candidates[0]


def _parse_angel_expiry(val: str) -> Optional[date]:
    s = str(val or "").strip().upper()
    if not s:
        return None
    for fmt in ("%d%b%Y", "%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_groww_expiry(val: Any) -> Optional[date]:
    s = str(val or "").strip()
    if not s or s.lower() == "nan":
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d%b%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    try:
        return pd.to_datetime(s).date()
    except Exception:
        return None


class ContractMapper:
    """
    Loads and caches daily Angel One & Groww NIFTY OPTIDX instrument tables
    and maps (expiry, strike, CE/PE) cleanly across both brokers.
    """

    _instance: Optional[ContractMapper] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> ContractMapper:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache_dir = Path(cache_dir or DATA_DIR)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.angel_df: Optional[pd.DataFrame] = None
        self.groww_df: Optional[pd.DataFrame] = None
        self.last_refresh_date: Optional[date] = None
        self.last_error: str = ""
        self.source: str = "uninitialized"
        # Daily pre-indexed cache (selected once in morning, O(1) lookup at signal time)
        self._daily_date: Optional[date] = None
        self._daily_expiry: Optional[date] = None
        self._daily_contracts: Dict[int, Dict[str, MatchedOptionContract]] = {}

    def _angel_cache_path(self, d: date) -> Path:
        return self.cache_dir / f"angel_nifty_options_{d.isoformat()}.csv"

    def _groww_cache_path(self, d: date) -> Path:
        return self.cache_dir / f"groww_nifty_options_{d.isoformat()}.csv"

    def is_market_holiday(self, d: Optional[date] = None) -> Tuple[bool, str]:
        d = d or datetime.now(IST).date()
        if d.weekday() >= 5:
            return True, "Weekend"
        holidays = _load_nse_holidays()
        name = holidays.get(d.isoformat(), "")
        return (bool(name), name)

    @staticmethod
    def normalize_angel_records(raw_records: List[Dict[str, Any]]) -> pd.DataFrame:
        rows = []
        for item in raw_records:
            if (
                str(item.get("exch_seg", "")).upper() != "NFO"
                or str(item.get("name", "")).upper() != "NIFTY"
                or str(item.get("instrumenttype", "")).upper() != "OPTIDX"
            ):
                continue
            sym = str(item.get("symbol", "")).strip()
            opt_type = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else "")
            if not opt_type:
                continue
            exp_d = _parse_angel_expiry(item.get("expiry", ""))
            if exp_d is None:
                continue
            try:
                raw_strike = float(item.get("strike", 0))
                # SmartAPI stores strike multiplied by 100 (e.g. 2450000.000000 -> 24500)
                strike = int(round(raw_strike / 100.0)) if raw_strike > 100000 else int(round(raw_strike))
                lot = int(float(item.get("lotsize", 65)))
                tick_raw = float(item.get("tick_size", 5.0))
                tick = round(tick_raw / 100.0, 4) if tick_raw >= 1.0 else round(tick_raw, 4)
                if tick <= 0:
                    tick = 0.05
            except Exception:
                continue

            rows.append(
                {
                    "expiry_date": exp_d.isoformat(),
                    "strike": strike,
                    "option_type": opt_type,
                    "angel_symbol": sym,
                    "angel_token": str(item.get("token", "")).strip(),
                    "lot_size": lot,
                    "tick_size": tick,
                }
            )
        return pd.DataFrame(rows)

    @staticmethod
    def normalize_groww_dataframe(df_raw: pd.DataFrame) -> pd.DataFrame:
        if df_raw is None or df_raw.empty:
            return pd.DataFrame()
        df = df_raw.copy()
        cols = {c.lower().strip(): c for c in df.columns}

        def col(*names: str) -> Optional[str]:
            for n in names:
                if n in cols:
                    return cols[n]
            return None

        c_seg = col("segment")
        c_exch = col("exchange")
        c_sym = col("trading_symbol", "tradingsymbol")
        c_exp = col("expiry_date", "expiry")
        c_strike = col("strike_price", "strike")
        c_type = col("instrument_type", "option_type")
        c_lot = col("lot_size", "lotsize")
        c_tick = col("tick_size")
        c_tok = col("exchange_token", "token")
        c_under = col("underlying_symbol", "name")

        if not (c_sym and c_exp and c_strike):
            return pd.DataFrame()

        if c_seg:
            df = df[df[c_seg].astype(str).str.upper() == "FNO"]
        if c_exch:
            df = df[df[c_exch].astype(str).str.upper() == "NSE"]
        if c_under:
            df = df[df[c_under].astype(str).str.upper() == "NIFTY"]
        else:
            df = df[df[c_sym].astype(str).str.upper().str.startswith("NIFTY")]

        rows = []
        for _, r in df.iterrows():
            sym = str(r[c_sym]).strip()
            if not sym.upper().startswith("NIFTY") or sym.upper().startswith("NIFTYNXT"):
                continue
            otype = str(r[c_type]).strip().upper() if c_type else ""
            if otype not in ("CE", "PE"):
                if sym.upper().endswith("CE"):
                    otype = "CE"
                elif sym.upper().endswith("PE"):
                    otype = "PE"
                else:
                    continue
            exp_d = _parse_groww_expiry(r[c_exp])
            if exp_d is None:
                continue
            try:
                strike = int(round(float(r[c_strike])))
                lot = int(float(r[c_lot])) if c_lot and pd.notna(r[c_lot]) else 65
                tick = float(r[c_tick]) if c_tick and pd.notna(r[c_tick]) else 0.05
                if tick <= 0:
                    tick = 0.05
            except Exception:
                continue
            tok = str(r[c_tok]).strip() if c_tok and pd.notna(r[c_tok]) else ""
            rows.append(
                {
                    "expiry_date": exp_d.isoformat(),
                    "strike": strike,
                    "option_type": otype,
                    "groww_symbol": sym,
                    "groww_exchange_token": tok,
                    "lot_size": lot,
                    "tick_size": tick,
                }
            )
        return pd.DataFrame(rows)

    def load_from_dataframes(
        self,
        angel_df: pd.DataFrame,
        groww_df: pd.DataFrame,
        as_of_date: Optional[date] = None,
        source: str = "injected_master",
    ) -> None:
        with self._lock:
            self.angel_df = angel_df.copy()
            self.groww_df = groww_df.copy()
            self.last_refresh_date = as_of_date or datetime.now(IST).date()
            self.source = source
            self.last_error = ""
            self._build_daily_chain_index_locked(self.last_refresh_date)

    def refresh_instruments(self, force: bool = False) -> bool:
        """
        Loads today's Angel One & Groww NIFTY option instruments.
        Uses daily disk cache unless force=True or today's file is absent.
        """
        with self._lock:
            today = datetime.now(IST).date()
            angel_cache = self._angel_cache_path(today)
            groww_cache = self._groww_cache_path(today)

            if (
                not force
                and self.last_refresh_date == today
                and self.angel_df is not None
                and self.groww_df is not None
                and not self.angel_df.empty
                and not self.groww_df.empty
            ):
                return True

            if not force and angel_cache.exists() and groww_cache.exists():
                try:
                    self.angel_df = pd.read_csv(angel_cache, dtype={"angel_token": str})
                    self.groww_df = pd.read_csv(groww_cache, dtype={"groww_exchange_token": str})
                    if not self.angel_df.empty and not self.groww_df.empty:
                        self.last_refresh_date = today
                        self.source = "cached_master"
                        self.last_error = ""
                        self._build_daily_chain_index_locked(today)
                        return True
                except Exception as ex:
                    logger.warning("Failed reading cached instrument files: %s", ex)

            # Download fresh masters
            errors: List[str] = []
            angel_df = pd.DataFrame()
            groww_df = pd.DataFrame()

            try:
                resp = requests.get(ANGEL_SCRIP_MASTER_URL, timeout=25)
                resp.raise_for_status()
                angel_df = self.normalize_angel_records(resp.json())
                if not angel_df.empty:
                    angel_df.to_csv(angel_cache, index=False)
            except Exception as ex:
                errors.append(f"Angel master fetch failed: {ex}")

            try:
                groww_raw = self._fetch_groww_raw_instruments()
                groww_df = self.normalize_groww_dataframe(groww_raw)
                if not groww_df.empty:
                    groww_df.to_csv(groww_cache, index=False)
            except Exception as ex:
                errors.append(f"Groww master fetch failed: {ex}")

            if not angel_df.empty and not groww_df.empty:
                self.angel_df = angel_df
                self.groww_df = groww_df
                self.last_refresh_date = today
                self.source = "live_master"
                self.last_error = ""
                self._build_daily_chain_index_locked(today)
                logger.info(
                    "Refreshed NIFTY option masters: Angel=%d, Groww=%d (Daily expiry=%s, strikes=%d)",
                    len(angel_df),
                    len(groww_df),
                    self._daily_expiry.isoformat() if self._daily_expiry else "none",
                    len(self._daily_contracts),
                )
                return True

            self.last_error = "; ".join(errors) or "Empty instrument master(s)"
            logger.error("Instrument refresh failed: %s", self.last_error)
            return False

    def _fetch_groww_raw_instruments(self) -> pd.DataFrame:
        cfg = GrowwConfig()
        if cfg.access_token:
            try:
                from growwapi import GrowwAPI
                client = GrowwAPI(cfg.access_token)
                return client.get_all_instruments()
            except Exception as ex:
                logger.warning("growwapi get_all_instruments fallback to CSV URL: %s", ex)
        return pd.read_csv(GROWW_INSTRUMENTS_CSV_URL, low_memory=False)

    def get_available_expiries(self) -> List[date]:
        with self._lock:
            if self.angel_df is None or self.groww_df is None:
                return []
            if self.angel_df.empty or self.groww_df.empty:
                return []
            a_exp = {datetime.strptime(x, "%Y-%m-%d").date() for x in self.angel_df["expiry_date"].unique()}
            g_exp = {datetime.strptime(x, "%Y-%m-%d").date() for x in self.groww_df["expiry_date"].unique()}
            return sorted(a_exp & g_exp)

    def _build_daily_chain_index_locked(self, today: date) -> Optional[date]:
        """Pre-selects the day's single active weekly expiry and indexes all CE/PE strikes in O(1)."""
        self._daily_date = today
        self._daily_expiry = None
        self._daily_contracts = {}
        available = self.get_available_expiries()
        expiry_d = select_expiry_from_available(today, available)
        if expiry_d is None or self.angel_df is None or self.groww_df is None:
            return None

        exp_str = expiry_d.isoformat()
        a_sub = self.angel_df[self.angel_df["expiry_date"] == exp_str]
        g_sub = self.groww_df[self.groww_df["expiry_date"] == exp_str]
        if a_sub.empty or g_sub.empty:
            return None

        a_map: Dict[Tuple[int, str], pd.Series] = {}
        for _, row in a_sub.iterrows():
            key = (int(row["strike"]), str(row["option_type"]))
            if key not in a_map:
                a_map[key] = row

        contracts_by_strike: Dict[int, Dict[str, MatchedOptionContract]] = {}
        for _, g_row in g_sub.iterrows():
            strike = int(g_row["strike"])
            opt_type = str(g_row["option_type"])
            a_row = a_map.get((strike, opt_type))
            if a_row is None:
                continue
            a_lot = int(a_row["lot_size"])
            g_lot = int(g_row["lot_size"])
            if a_lot != g_lot:
                continue
            tick = float(g_row.get("tick_size", a_row.get("tick_size", 0.05)))
            if tick <= 0:
                tick = 0.05
            contracts_by_strike.setdefault(strike, {})[opt_type] = MatchedOptionContract(
                expiry_date=exp_str,
                strike=strike,
                option_type=opt_type,
                lot_size=a_lot,
                tick_size=tick,
                angel_symbol=str(a_row["angel_symbol"]),
                angel_token=str(a_row["angel_token"]),
                groww_symbol=str(g_row["groww_symbol"]),
                groww_exchange_token=str(g_row.get("groww_exchange_token", "")),
                source=self.source,
            )

        self._daily_expiry = expiry_d
        self._daily_contracts = contracts_by_strike
        logger.info(
            "Pre-selected daily NIFTY expiry %s for %s (%d strikes indexed for O(1) execution)",
            exp_str,
            today.isoformat(),
            len(contracts_by_strike),
        )
        return expiry_d

    def prepare_daily_chain(self, as_of_date: Optional[date] = None) -> Optional[date]:
        """Ensures daily expiry & O(1) strike index are ready before signals arrive."""
        with self._lock:
            today = as_of_date or datetime.now(IST).date()
            if self.angel_df is None or self.groww_df is None or self.angel_df.empty or self.groww_df.empty:
                if not self.refresh_instruments(force=False):
                    return None
            if self._daily_date != today or self._daily_expiry is None or not self._daily_contracts:
                return self._build_daily_chain_index_locked(today)
            return self._daily_expiry

    def get_prewarm_contracts(
        self,
        spot_price: float,
        span_steps: int = 2,
        as_of_date: Optional[date] = None,
    ) -> List[MatchedOptionContract]:
        """Returns CE & PE contracts around current 50-pt ATM strike for live WebSocket pre-subscription."""
        with self._lock:
            if self.prepare_daily_chain(as_of_date) is None:
                return []
            atm = compute_atm_strike(spot_price)
            out: List[MatchedOptionContract] = []
            for offset in range(-span_steps, span_steps + 1):
                st = atm + offset * 50
                pair = self._daily_contracts.get(st)
                if not pair:
                    continue
                for opt_type in ("CE", "PE"):
                    c = pair.get(opt_type)
                    if c is not None:
                        out.append(c)
            return out

    def resolve_contract(
        self,
        spot_price: float,
        direction: str,
        as_of_date: Optional[date] = None,
    ) -> MatchedOptionContract:
        """
        Resolves the exact NIFTY ATM option contract matching BOTH Angel One and Groww
        in O(1) from the morning pre-indexed daily expiry chain.
        """
        with self._lock:
            today = as_of_date or datetime.now(IST).date()
            if self.prepare_daily_chain(today) is None or self._daily_expiry is None:
                if self.last_error:
                    raise RuntimeError(f"Instrument masters unavailable: {self.last_error}")
                raise RuntimeError("No valid upcoming NIFTY Tuesday expiry found in instrument files")

            strike = compute_atm_strike(spot_price)
            opt_type = normalize_option_type(direction)
            pair = self._daily_contracts.get(strike)
            if pair and opt_type in pair:
                return pair[opt_type]

            exp_str = self._daily_expiry.isoformat()
            raise RuntimeError(
                f"Contract unavailable for {exp_str} {strike} {opt_type} across Angel One & Groww masters"
            )

    def resolve_next_expiry_contract(
        self,
        spot_price: float,
        direction: str,
        after_expiry: date,
    ) -> MatchedOptionContract:
        """
        Resolves the ATM option contract for the NEXT weekly expiry strictly after `after_expiry`
        (used for Monday EOD expiry rollover into next week's contract).
        """
        with self._lock:
            if self.angel_df is None or self.groww_df is None or self.angel_df.empty or self.groww_df.empty:
                if not self.refresh_instruments(force=False):
                    raise RuntimeError(f"Instrument masters unavailable: {self.last_error}")

            avail = sorted(e for e in self.get_available_expiries() if e > after_expiry)
            if not avail:
                raise RuntimeError(f"No upcoming NIFTY expiry found after {after_expiry.isoformat()}")
            next_exp_str = avail[0].isoformat()
            strike = compute_atm_strike(spot_price)
            opt_type = normalize_option_type(direction)

            a_sub = self.angel_df[
                (self.angel_df["expiry_date"] == next_exp_str)
                & (self.angel_df["strike"] == strike)
                & (self.angel_df["option_type"] == opt_type)
            ]
            g_sub = self.groww_df[
                (self.groww_df["expiry_date"] == next_exp_str)
                & (self.groww_df["strike"] == strike)
                & (self.groww_df["option_type"] == opt_type)
            ]
            if a_sub.empty or g_sub.empty:
                raise RuntimeError(f"Rollover contract unavailable for {next_exp_str} {strike} {opt_type}")
            a_row = a_sub.iloc[0]
            g_row = g_sub.iloc[0]
            tick = float(g_row.get("tick_size", a_row.get("tick_size", 0.05)) or 0.05)
            return MatchedOptionContract(
                expiry_date=next_exp_str,
                strike=strike,
                option_type=opt_type,
                lot_size=int(a_row["lot_size"]),
                tick_size=tick if tick > 0 else 0.05,
                angel_symbol=str(a_row["angel_symbol"]),
                angel_token=str(a_row["angel_token"]),
                groww_symbol=str(g_row["groww_symbol"]),
                groww_exchange_token=str(g_row.get("groww_exchange_token", "")),
                source=self.source,
            )

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            today = datetime.now(IST).date()
            is_hol, hol_name = self.is_market_holiday(today)
            avail = self.get_available_expiries()
            next_exp = select_expiry_from_available(today, avail)
            lot_size = None
            if next_exp and self.angel_df is not None and not self.angel_df.empty:
                sub = self.angel_df[self.angel_df["expiry_date"] == next_exp.isoformat()]
                if not sub.empty:
                    lot_size = int(sub.iloc[0]["lot_size"])
            return {
                "loaded": bool(
                    self.angel_df is not None
                    and self.groww_df is not None
                    and not self.angel_df.empty
                    and not self.groww_df.empty
                ),
                "source": self.source,
                "last_refresh_date": self.last_refresh_date.isoformat() if self.last_refresh_date else "",
                "angel_count": 0 if self.angel_df is None else len(self.angel_df),
                "groww_count": 0 if self.groww_df is None else len(self.groww_df),
                "next_expiry": next_exp.isoformat() if next_exp else "",
                "verified_lot_size": lot_size,
                "is_holiday": is_hol,
                "holiday_name": hol_name,
                "last_error": self.last_error,
            }

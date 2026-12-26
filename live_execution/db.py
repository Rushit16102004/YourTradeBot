"""
Dedicated SQLite WAL Database & Daily CSV Export Manager for live_execution.
Stores settings, trades (LIVE & PAPER), signals (all including ignored/cancelled),
daily P&L state (separate for LIVE & PAPER), HMM regimes, and order audit logs.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytz

from live_execution.config import CSV_DIR, DB_PATH, DEFAULT_SETTINGS, SHORTOM_DEFAULT_SETTINGS

logger = logging.getLogger("LiveExecDB")
IST = pytz.timezone("Asia/Kolkata")

TRADE_CSV_COLUMNS = [
    "date",
    "mode",
    "group_name",
    "strategy",
    "trade_id",
    "groww_order_ids",
    "signal_time",
    "entry_time",
    "exit_time",
    "symbol",
    "expiry",
    "strike",
    "option_type",
    "lots",
    "quantity",
    "entry_premium",
    "exit_premium",
    "highest_premium",
    "target_rupees",
    "sl_rupees",
    "tsl_rupees",
    "exit_reason",
    "gross_pnl",
    "charges",
    "net_pnl",
    "day_total_pnl",
    "status",
    "regime_entry",
    "regime_exit",
]

SIGNAL_CSV_COLUMNS = [
    "date",
    "time",
    "source",
    "direction_or_regime",
    "nifty_price",
    "switch_status",
    "action",
    "reason",
    "linked_trade_id",
]


def _now_ist() -> datetime:
    return datetime.now(IST)


def _today_ist_str() -> str:
    return _now_ist().strftime("%Y-%m-%d")


class LiveExecDB:
    """Thread-safe SQLite WAL manager + in-memory runtime switch controller."""

    _instance: Optional[LiveExecDB] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls, db_path: Optional[Path] = None) -> LiveExecDB:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls(db_path=db_path)
            return cls._instance

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else DB_PATH
        os.makedirs(self.db_path.parent, exist_ok=True)
        self._lock = threading.RLock()

        # Runtime switch ALWAYS resets to OFF on server startup / restart and every new IST day!
        self._live_trading_on: bool = False
        self._live_switch_date: str = _today_ist_str()
        self._group_live_switches: Dict[str, bool] = {"GROUP_A": False, "GROUP_B": False, "GROUP_C": False}

        # Independent Shortom runtime switch (resets to OFF on startup and every new IST day)
        self._shortom_live_on: bool = False
        self._shortom_switch_date: str = _today_ist_str()

        self._init_schema()
        self._seed_default_settings()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS auto_trade_settings (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS trades (
                        trade_id TEXT PRIMARY KEY,
                        date TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        group_name TEXT NOT NULL,
                        strategy TEXT NOT NULL,
                        groww_order_ids TEXT DEFAULT '',
                        signal_time TEXT NOT NULL,
                        entry_time TEXT DEFAULT '',
                        exit_time TEXT DEFAULT '',
                        symbol TEXT NOT NULL,
                        expiry TEXT NOT NULL,
                        strike REAL NOT NULL,
                        option_type TEXT NOT NULL,
                        lots INTEGER NOT NULL,
                        quantity INTEGER NOT NULL,
                        entry_premium REAL NOT NULL,
                        exit_premium REAL DEFAULT 0.0,
                        highest_premium REAL DEFAULT 0.0,
                        target_rupees REAL NOT NULL,
                        sl_rupees REAL NOT NULL,
                        tsl_rupees REAL DEFAULT 0.0,
                        exit_reason TEXT DEFAULT '',
                        gross_pnl REAL DEFAULT 0.0,
                        charges REAL DEFAULT 0.0,
                        net_pnl REAL DEFAULT 0.0,
                        day_total_pnl REAL DEFAULT 0.0,
                        status TEXT NOT NULL,
                        regime_entry TEXT DEFAULT '',
                        regime_exit TEXT DEFAULT '',
                        meta_json TEXT DEFAULT '{}',
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_trades_date_mode ON trades(date, mode);
                    CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);

                    CREATE TABLE IF NOT EXISTS signals_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        date TEXT NOT NULL,
                        time TEXT NOT NULL,
                        source TEXT NOT NULL,
                        direction_or_regime TEXT NOT NULL,
                        nifty_price REAL NOT NULL,
                        switch_status TEXT NOT NULL,
                        action TEXT NOT NULL,
                        reason TEXT DEFAULT '',
                        linked_trade_id TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_signals_date ON signals_log(date);

                    CREATE TABLE IF NOT EXISTS daily_pnl_state (
                        date TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        closed_pnl REAL NOT NULL DEFAULT 0.0,
                        trades_count INTEGER NOT NULL DEFAULT 0,
                        limit_hit_reason TEXT DEFAULT '',
                        is_blocked INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (date, mode)
                    );

                    CREATE TABLE IF NOT EXISTS hmm_regimes (
                        timestamp TEXT PRIMARY KEY,
                        candle_close REAL NOT NULL,
                        regime_id INTEGER NOT NULL,
                        regime_label TEXT NOT NULL,
                        confidence REAL DEFAULT 0.0,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS order_audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        trade_id TEXT DEFAULT '',
                        idempotency_key TEXT UNIQUE,
                        action TEXT NOT NULL,
                        request_json TEXT DEFAULT '{}',
                        response_json TEXT DEFAULT '{}',
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS shortom_settings (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS shortom_trades (
                        trade_id TEXT PRIMARY KEY,
                        date TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        status TEXT NOT NULL,
                        strike REAL NOT NULL,
                        expiry TEXT NOT NULL,
                        lots INTEGER NOT NULL,
                        quantity INTEGER NOT NULL,
                        ce_symbol TEXT NOT NULL,
                        ce_token TEXT DEFAULT '',
                        pe_symbol TEXT NOT NULL,
                        pe_token TEXT DEFAULT '',
                        ce_entry_premium REAL NOT NULL,
                        pe_entry_premium REAL NOT NULL,
                        ce_exit_premium REAL DEFAULT 0.0,
                        pe_exit_premium REAL DEFAULT 0.0,
                        ce_order_ids TEXT DEFAULT '',
                        pe_order_ids TEXT DEFAULT '',
                        cpr_pct REAL DEFAULT 0.0,
                        cpr_width REAL DEFAULT 0.0,
                        prev_high REAL DEFAULT 0.0,
                        prev_low REAL DEFAULT 0.0,
                        prev_close REAL DEFAULT 0.0,
                        combined_sl_rupees REAL NOT NULL,
                        gross_pnl REAL DEFAULT 0.0,
                        charges REAL DEFAULT 0.0,
                        net_pnl REAL DEFAULT 0.0,
                        signal_time TEXT NOT NULL,
                        entry_time TEXT DEFAULT '',
                        exit_time TEXT DEFAULT '',
                        exit_reason TEXT DEFAULT '',
                        meta_json TEXT DEFAULT '{}',
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_shortom_trades_date ON shortom_trades(date, mode);
                    CREATE INDEX IF NOT EXISTS idx_shortom_trades_status ON shortom_trades(status);

                    CREATE TABLE IF NOT EXISTS shortom_signals (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        date TEXT NOT NULL,
                        time TEXT NOT NULL,
                        prev_high REAL NOT NULL,
                        prev_low REAL NOT NULL,
                        prev_close REAL NOT NULL,
                        pp REAL NOT NULL,
                        bc REAL NOT NULL,
                        tc REAL NOT NULL,
                        cpr_width REAL NOT NULL,
                        cpr_pct REAL NOT NULL,
                        threshold_pct REAL NOT NULL,
                        nifty_price REAL NOT NULL,
                        switch_status TEXT NOT NULL,
                        action TEXT NOT NULL,
                        reason TEXT DEFAULT '',
                        linked_trade_id TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_shortom_signals_date ON shortom_signals(date);
                    """
                )

    def _seed_default_settings(self) -> None:
        now_str = _now_ist().isoformat()
        with self._lock:
            with self._connect() as conn:
                for k, v in DEFAULT_SETTINGS.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO auto_trade_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                        (k, json.dumps(v), now_str),
                    )
                for k, v in SHORTOM_DEFAULT_SETTINGS.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO shortom_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                        (k, json.dumps(v), now_str),
                    )
                # One-time migration from legacy option-rupee defaults (9000/6000/3000/2500) to PF9_4 spot points
                row_ga = conn.execute("SELECT value_json FROM auto_trade_settings WHERE key='group_a_target'").fetchone()
                if row_ga and json.loads(row_ga[0]) == 9000.0:
                    for mk in (
                        "group_a_target", "group_a_hard_sl", "group_a_tsl_activate", "group_a_tsl_trail",
                        "group_b_target", "group_b_tsl_activate", "group_b_tsl_trail", "group_b_candle_sl", "group_b_hard_sl",
                    ):
                        conn.execute(
                            "UPDATE auto_trade_settings SET value_json = ?, updated_at = ? WHERE key = ?",
                            (json.dumps(DEFAULT_SETTINGS[mk]), now_str, mk),
                        )

    # ------------------------------------------------------------------
    # Switch & Runtime Safety State (Resets to OFF daily & on restart)
    # ------------------------------------------------------------------
    def get_live_switch(self) -> bool:
        with self._lock:
            today = _today_ist_str()
            if self._live_switch_date != today:
                self._live_trading_on = False
                self._group_live_switches = {"GROUP_A": False, "GROUP_B": False, "GROUP_C": False}
                self._live_switch_date = today
            return self._live_trading_on

    def set_live_switch(self, enabled: bool) -> bool:
        with self._lock:
            self._live_switch_date = _today_ist_str()
            val = bool(enabled)
            self._live_trading_on = val
            self._group_live_switches = {"GROUP_A": val, "GROUP_B": val, "GROUP_C": val}
            return self._live_trading_on

    def get_group_live_switches(self) -> Dict[str, bool]:
        with self._lock:
            self.get_live_switch()
            return dict(self._group_live_switches)

    def get_group_live_switch(self, group_name: str) -> bool:
        with self._lock:
            self.get_live_switch()
            return bool(self._group_live_switches.get(str(group_name).upper(), False))

    def set_group_live_switch(self, group_name: str, enabled: bool) -> Dict[str, bool]:
        with self._lock:
            self.get_live_switch()
            self._live_switch_date = _today_ist_str()
            g = str(group_name).upper()
            if g in self._group_live_switches:
                self._group_live_switches[g] = bool(enabled)
            self._live_trading_on = any(self._group_live_switches.values())
            return dict(self._group_live_switches)

    # ------------------------------------------------------------------
    # Settings CRUD
    # ------------------------------------------------------------------
    def get_settings(self) -> Dict[str, Any]:
        result = dict(DEFAULT_SETTINGS)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT key, value_json FROM auto_trade_settings").fetchall()
                for r in rows:
                    try:
                        result[r["key"]] = json.loads(r["value_json"])
                    except Exception:
                        pass
        return result

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        now_str = _now_ist().isoformat()
        allowed_keys = set(DEFAULT_SETTINGS.keys())
        with self._lock:
            with self._connect() as conn:
                for k, v in updates.items():
                    if k in allowed_keys:
                        conn.execute(
                            """
                            INSERT INTO auto_trade_settings (key, value_json, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                            """,
                            (k, json.dumps(v), now_str),
                        )
        return self.get_settings()

    # ------------------------------------------------------------------
    # Daily P&L State (Separate for LIVE and PAPER)
    # ------------------------------------------------------------------
    def get_daily_pnl_state(self, date_str: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        d = date_str or _today_ist_str()
        now_str = _now_ist().isoformat()
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            with self._connect() as conn:
                for mode in ("LIVE", "PAPER"):
                    row = conn.execute(
                        "SELECT * FROM daily_pnl_state WHERE date = ? AND mode = ?",
                        (d, mode),
                    ).fetchone()
                    if row is None:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO daily_pnl_state (date, mode, closed_pnl, trades_count, limit_hit_reason, is_blocked, updated_at)
                            VALUES (?, ?, 0.0, 0, '', 0, ?)
                            """,
                            (d, mode, now_str),
                        )
                        out[mode] = {
                            "date": d,
                            "mode": mode,
                            "closed_pnl": 0.0,
                            "trades_count": 0,
                            "limit_hit_reason": "",
                            "is_blocked": False,
                        }
                    else:
                        out[mode] = {
                            "date": row["date"],
                            "mode": row["mode"],
                            "closed_pnl": round(float(row["closed_pnl"]), 2),
                            "trades_count": int(row["trades_count"]),
                            "limit_hit_reason": row["limit_hit_reason"] or "",
                            "is_blocked": bool(row["is_blocked"]),
                        }
        return out

    def record_closed_trade_pnl(
        self,
        mode: str,
        net_pnl: float,
        profit_limit: float,
        loss_limit: float,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Updates daily closed P&L for LIVE or PAPER separately and locks mode if limit hit."""
        mode_u = mode.upper()
        d = date_str or _today_ist_str()
        now_str = _now_ist().isoformat()
        with self._lock:
            state = self.get_daily_pnl_state(d)[mode_u]
            new_total = round(float(state["closed_pnl"]) + float(net_pnl), 2)
            new_count = int(state["trades_count"]) + 1
            is_blocked = bool(state["is_blocked"])
            reason = state["limit_hit_reason"]

            if not is_blocked:
                if new_total > float(profit_limit):
                    is_blocked = True
                    reason = f"Daily profit limit hit (+Rs {new_total:.2f} > Rs {profit_limit:.2f})"
                elif new_total < -abs(float(loss_limit)):
                    is_blocked = True
                    reason = f"Daily loss limit hit (Rs {new_total:.2f} < -Rs {abs(float(loss_limit)):.2f})"

            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE daily_pnl_state
                    SET closed_pnl = ?, trades_count = ?, limit_hit_reason = ?, is_blocked = ?, updated_at = ?
                    WHERE date = ? AND mode = ?
                    """,
                    (new_total, new_count, reason, 1 if is_blocked else 0, now_str, d, mode_u),
                )
        return {
            "date": d,
            "mode": mode_u,
            "closed_pnl": new_total,
            "trades_count": new_count,
            "limit_hit_reason": reason,
            "is_blocked": is_blocked,
        }

    # ------------------------------------------------------------------
    # Trades, Signals, Regimes & Daily CSV Sync
    # ------------------------------------------------------------------
    def upsert_trade(self, trade: Dict[str, Any]) -> None:
        now_str = _now_ist().isoformat()
        d = trade.get("date") or _today_ist_str()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO trades (
                        trade_id, date, mode, group_name, strategy, groww_order_ids,
                        signal_time, entry_time, exit_time, symbol, expiry, strike, option_type,
                        lots, quantity, entry_premium, exit_premium, highest_premium,
                        target_rupees, sl_rupees, tsl_rupees, exit_reason,
                        gross_pnl, charges, net_pnl, day_total_pnl, status,
                        regime_entry, regime_exit, meta_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trade_id) DO UPDATE SET
                        groww_order_ids=excluded.groww_order_ids,
                        exit_time=excluded.exit_time,
                        exit_premium=excluded.exit_premium,
                        highest_premium=excluded.highest_premium,
                        tsl_rupees=excluded.tsl_rupees,
                        exit_reason=excluded.exit_reason,
                        gross_pnl=excluded.gross_pnl,
                        charges=excluded.charges,
                        net_pnl=excluded.net_pnl,
                        day_total_pnl=excluded.day_total_pnl,
                        status=excluded.status,
                        regime_exit=excluded.regime_exit,
                        meta_json=excluded.meta_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        trade["trade_id"],
                        d,
                        trade["mode"],
                        trade["group_name"],
                        trade["strategy"],
                        trade.get("groww_order_ids", ""),
                        trade["signal_time"],
                        trade.get("entry_time", ""),
                        trade.get("exit_time", ""),
                        trade["symbol"],
                        trade["expiry"],
                        float(trade["strike"]),
                        trade["option_type"],
                        int(trade["lots"]),
                        int(trade["quantity"]),
                        float(trade["entry_premium"]),
                        float(trade.get("exit_premium", 0.0)),
                        float(trade.get("highest_premium", trade["entry_premium"])),
                        float(trade["target_rupees"]),
                        float(trade["sl_rupees"]),
                        float(trade.get("tsl_rupees", 0.0)),
                        trade.get("exit_reason", ""),
                        float(trade.get("gross_pnl", 0.0)),
                        float(trade.get("charges", 0.0)),
                        float(trade.get("net_pnl", 0.0)),
                        float(trade.get("day_total_pnl", 0.0)),
                        trade["status"],
                        trade.get("regime_entry", ""),
                        trade.get("regime_exit", ""),
                        json.dumps(trade.get("meta", {})),
                        now_str,
                    ),
                )
        self.sync_daily_trade_csv(d)

    def insert_trade(self, trade: Dict[str, Any]) -> None:
        meta = dict(trade.get("meta") or {})
        for k in (
            "angel_symbol",
            "angel_token",
            "groww_symbol",
            "regime_exit_count",
            "last_regime_candle_ts",
            "broker_sl_order_id",
            "tick_size",
        ):
            if k in trade:
                meta[k] = trade[k]
        rec = dict(trade)
        rec["meta"] = meta
        self.upsert_trade(rec)

    def _hydrate_trade_meta(self, row_dict: Dict[str, Any]) -> Dict[str, Any]:
        try:
            meta = json.loads(row_dict.get("meta_json") or "{}")
            if isinstance(meta, dict):
                for k, v in meta.items():
                    row_dict.setdefault(k, v)
        except Exception:
            pass
        return row_dict

    def update_trade_runtime(self, trade_id: str, updates: Dict[str, Any]) -> None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM trades WHERE trade_id = ?", (trade_id,)).fetchone()
                if not row:
                    return
                t = self._hydrate_trade_meta(dict(row))
                meta = json.loads(t.get("meta_json") or "{}")
                for k, v in updates.items():
                    if k in ("highest_premium", "tsl_rupees", "groww_order_ids"):
                        t[k] = v
                    else:
                        meta[k] = v
                t["meta"] = meta
        self.upsert_trade(t)

    def close_trade(self, trade_id: str, exit_data: Dict[str, Any]) -> None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM trades WHERE trade_id = ?", (trade_id,)).fetchone()
                if not row:
                    return
                t = self._hydrate_trade_meta(dict(row))
                t["meta"] = json.loads(t.get("meta_json") or "{}")
                t.update(exit_data)
                t["status"] = "CLOSED"
        self.upsert_trade(t)

    def log_order_audit(
        self,
        trade_id: str,
        ref_id: str,
        groww_order_id: str,
        action: str,
        status: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        now_str = _now_ist().isoformat()
        idem_key = f"{ref_id}:{action}:{now_str}" if ref_id else f"{trade_id}:{action}:{now_str}"
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO order_audit_log
                    (trade_id, idempotency_key, action, request_json, response_json, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id,
                        idem_key,
                        action,
                        json.dumps({"ref_id": ref_id, "groww_order_id": groww_order_id}),
                        json.dumps(payload or {}, default=str),
                        status,
                        now_str,
                    ),
                )

    def log_signal(self, sig: Dict[str, Any]) -> int:
        now_dt = _now_ist()
        d = sig.get("date") or now_dt.strftime("%Y-%m-%d")
        t = sig.get("time") or now_dt.strftime("%H:%M:%S")
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO signals_log (
                        date, time, source, direction_or_regime, nifty_price,
                        switch_status, action, reason, linked_trade_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        d,
                        t,
                        sig["source"],
                        sig["direction_or_regime"],
                        float(sig.get("nifty_price", 0.0)),
                        sig.get("switch_status", "OFF"),
                        sig["action"],
                        sig.get("reason", ""),
                        sig.get("linked_trade_id", ""),
                        now_dt.isoformat(),
                    ),
                )
                row_id = int(cur.lastrowid)
        self.sync_daily_signal_csv(d)
        return row_id

    def get_open_trades(self) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM trades WHERE status = 'OPEN' ORDER BY entry_time ASC"
                ).fetchall()
                return [self._hydrate_trade_meta(dict(r)) for r in rows]

    def get_trades(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        d1 = date_from or _today_ist_str()
        d2 = date_to or d1
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM trades WHERE date >= ? AND date <= ? ORDER BY entry_time DESC, rowid DESC LIMIT ?",
                    (d1, d2, int(limit)),
                ).fetchall()
                return [dict(r) for r in rows]

    def get_signals(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        d1 = date_from or _today_ist_str()
        d2 = date_to or d1
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM signals_log WHERE date >= ? AND date <= ? ORDER BY id DESC LIMIT ?",
                    (d1, d2, int(limit)),
                ).fetchall()
                return [dict(r) for r in rows]

    def save_hmm_regime(
        self,
        timestamp_str: str,
        candle_close: float,
        regime_id: int,
        regime_label: str,
        confidence: float = 0.0,
    ) -> bool:
        """
        Persists a closed-candle HMM regime signal.
        Uses INSERT OR IGNORE so past historical signals are NEVER overwritten or modified.
        Returns True if newly inserted, False if already existed.
        """
        now_str = _now_ist().isoformat()
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO hmm_regimes (timestamp, candle_close, regime_id, regime_label, confidence, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (timestamp_str, float(candle_close), int(regime_id), regime_label, float(confidence), now_str),
                )
                return cur.rowcount > 0

    def get_recent_regimes(self, limit: int = 80) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM hmm_regimes ORDER BY timestamp DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
                return [dict(r) for r in rows]

    def get_hmm_regimes_24h(self) -> List[Dict[str, Any]]:
        """Returns HMM regimes recorded within the last 24 hours (IST), newest first."""
        cutoff = (_now_ist() - __import__("datetime").timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM hmm_regimes WHERE timestamp >= ? ORDER BY timestamp DESC LIMIT 120",
                    (cutoff,),
                ).fetchall()
                return [dict(r) for r in rows]

    def sync_daily_trade_csv(self, date_str: str) -> Path:
        rows = self.get_trades(date_from=date_str, date_to=date_str, limit=5000)
        csv_path = CSV_DIR / f"trades_{date_str}.csv"
        with self._lock:
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=TRADE_CSV_COLUMNS)
                writer.writeheader()
                for r in reversed(rows):
                    writer.writerow({col: r.get(col, "") for col in TRADE_CSV_COLUMNS})
        return csv_path

    def sync_daily_signal_csv(self, date_str: str) -> Path:
        rows = self.get_signals(date_from=date_str, date_to=date_str, limit=10000)
        csv_path = CSV_DIR / f"signals_{date_str}.csv"
        with self._lock:
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=SIGNAL_CSV_COLUMNS)
                writer.writeheader()
                for r in reversed(rows):
                    writer.writerow({col: r.get(col, "") for col in SIGNAL_CSV_COLUMNS})
        return csv_path

    def export_trades_csv_text(self, date_from: str, date_to: str) -> str:
        rows = self.get_trades(date_from=date_from, date_to=date_to, limit=20000)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=TRADE_CSV_COLUMNS)
        writer.writeheader()
        for r in reversed(rows):
            writer.writerow({col: r.get(col, "") for col in TRADE_CSV_COLUMNS})
        return buf.getvalue()

    def export_signals_csv_text(self, date_from: str, date_to: str) -> str:
        rows = self.get_signals(date_from=date_from, date_to=date_to, limit=50000)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=SIGNAL_CSV_COLUMNS)
        writer.writeheader()
        for r in reversed(rows):
            writer.writerow({col: r.get(col, "") for col in SIGNAL_CSV_COLUMNS})
        return buf.getvalue()

    # =========================================================================
    # SHORTOM ISOLATED DB METHODS (Separate Settings, Switch, Trades & Signals)
    # =========================================================================

    def is_shortom_live_enabled(self) -> bool:
        with self._lock:
            today = _today_ist_str()
            if today != self._shortom_switch_date:
                self._shortom_live_on = False
                self._shortom_switch_date = today
            return bool(self._shortom_live_on)

    def set_shortom_live_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._shortom_switch_date = _today_ist_str()
            self._shortom_live_on = bool(enabled)
            return self._shortom_live_on

    def get_shortom_settings(self) -> Dict[str, Any]:
        res = dict(SHORTOM_DEFAULT_SETTINGS)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT key, value_json FROM shortom_settings").fetchall()
                for r in rows:
                    try:
                        res[r["key"]] = json.loads(r["value_json"])
                    except Exception:
                        pass
        return res

    def update_shortom_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        now_str = _now_ist().isoformat()
        allowed = set(SHORTOM_DEFAULT_SETTINGS.keys())
        with self._lock:
            with self._connect() as conn:
                for k, v in updates.items():
                    if k in allowed:
                        conn.execute(
                            "INSERT INTO shortom_settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                            (k, json.dumps(v), now_str),
                        )
        return self.get_shortom_settings()

    def reset_shortom_settings(self) -> Dict[str, Any]:
        now_str = _now_ist().isoformat()
        with self._lock:
            with self._connect() as conn:
                for k, v in SHORTOM_DEFAULT_SETTINGS.items():
                    conn.execute(
                        "INSERT INTO shortom_settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                        (k, json.dumps(v), now_str),
                    )
        return self.get_shortom_settings()

    def insert_shortom_trade(self, t: Dict[str, Any]) -> None:
        now_str = _now_ist().isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO shortom_trades (
                        trade_id, date, mode, status, strike, expiry, lots, quantity,
                        ce_symbol, ce_token, pe_symbol, pe_token,
                        ce_entry_premium, pe_entry_premium, ce_exit_premium, pe_exit_premium,
                        ce_order_ids, pe_order_ids,
                        cpr_pct, cpr_width, prev_high, prev_low, prev_close,
                        combined_sl_rupees, gross_pnl, charges, net_pnl,
                        signal_time, entry_time, exit_time, exit_reason, meta_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        t["trade_id"], t["date"], t["mode"], t["status"],
                        float(t["strike"]), t["expiry"], int(t["lots"]), int(t["quantity"]),
                        t["ce_symbol"], t.get("ce_token", ""), t["pe_symbol"], t.get("pe_token", ""),
                        float(t["ce_entry_premium"]), float(t["pe_entry_premium"]),
                        float(t.get("ce_exit_premium", 0.0)), float(t.get("pe_exit_premium", 0.0)),
                        t.get("ce_order_ids", ""), t.get("pe_order_ids", ""),
                        float(t.get("cpr_pct", 0.0)), float(t.get("cpr_width", 0.0)),
                        float(t.get("prev_high", 0.0)), float(t.get("prev_low", 0.0)), float(t.get("prev_close", 0.0)),
                        float(t["combined_sl_rupees"]),
                        float(t.get("gross_pnl", 0.0)), float(t.get("charges", 0.0)), float(t.get("net_pnl", 0.0)),
                        t["signal_time"], t.get("entry_time", ""), t.get("exit_time", ""),
                        t.get("exit_reason", ""), json.dumps(t.get("meta", {})), now_str,
                    ),
                )

    def update_shortom_trade(self, trade_id: str, updates: Dict[str, Any]) -> None:
        if not updates:
            return
        now_str = _now_ist().isoformat()
        allowed = {
            "status", "ce_exit_premium", "pe_exit_premium", "ce_order_ids", "pe_order_ids",
            "gross_pnl", "charges", "net_pnl", "exit_time", "exit_reason", "meta_json",
        }
        cols, vals = [], []
        for k, v in updates.items():
            if k in allowed:
                cols.append(f"{k}=?")
                vals.append(v)
        if not cols:
            return
        cols.append("updated_at=?")
        vals.append(now_str)
        vals.append(trade_id)
        with self._lock:
            with self._connect() as conn:
                conn.execute(f"UPDATE shortom_trades SET {', '.join(cols)} WHERE trade_id=?", vals)

    def get_shortom_open_trades(self) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM shortom_trades WHERE status='OPEN' ORDER BY entry_time DESC"
                ).fetchall()
                return [dict(r) for r in rows]

    def get_shortom_trades(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                q = "SELECT * FROM shortom_trades WHERE 1=1"
                params: List[Any] = []
                if date_from:
                    q += " AND date >= ?"
                    params.append(date_from)
                if date_to:
                    q += " AND date <= ?"
                    params.append(date_to)
                q += " ORDER BY entry_time DESC, rowid DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(q, params).fetchall()
                return [dict(r) for r in rows]

    def get_shortom_closed_pnl_summary(self, date_str: str) -> Dict[str, Dict[str, Any]]:
        out = {
            "LIVE": {"closed_pnl": 0.0, "trades_count": 0},
            "PAPER": {"closed_pnl": 0.0, "trades_count": 0},
        }
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT mode, COUNT(*) AS cnt, COALESCE(SUM(net_pnl), 0.0) AS pnl "
                    "FROM shortom_trades WHERE date=? AND status='CLOSED' GROUP BY mode",
                    (date_str,),
                ).fetchall()
                for r in rows:
                    m = str(r["mode"]).upper()
                    if m in out:
                        out[m] = {"closed_pnl": round(float(r["pnl"]), 2), "trades_count": int(r["cnt"])}
        return out

    def has_shortom_signal_today(self, date_str: str) -> bool:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM shortom_signals WHERE date=? LIMIT 1",
                    (date_str,),
                ).fetchone()
                if row:
                    return True
                row2 = conn.execute(
                    "SELECT 1 FROM shortom_trades WHERE date=? LIMIT 1",
                    (date_str,),
                ).fetchone()
                return bool(row2)

    def log_shortom_signal(self, s: Dict[str, Any]) -> None:
        now_str = _now_ist().isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO shortom_signals (
                        date, time, prev_high, prev_low, prev_close,
                        pp, bc, tc, cpr_width, cpr_pct, threshold_pct,
                        nifty_price, switch_status, action, reason, linked_trade_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        s["date"], s["time"],
                        float(s["prev_high"]), float(s["prev_low"]), float(s["prev_close"]),
                        float(s["pp"]), float(s["bc"]), float(s["tc"]),
                        float(s["cpr_width"]), float(s["cpr_pct"]), float(s["threshold_pct"]),
                        float(s["nifty_price"]), s["switch_status"], s["action"],
                        s.get("reason", ""), s.get("linked_trade_id", ""), now_str,
                    ),
                )

    def get_shortom_signals(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                q = "SELECT * FROM shortom_signals WHERE 1=1"
                params: List[Any] = []
                if date_from:
                    q += " AND date >= ?"
                    params.append(date_from)
                if date_to:
                    q += " AND date <= ?"
                    params.append(date_to)
                q += " ORDER BY id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(q, params).fetchall()
                return [dict(r) for r in rows]

    def export_shortom_trades_csv_text(self, date_from: str, date_to: str) -> str:
        cols = [
            "date", "mode", "trade_id", "status", "strike", "expiry", "lots", "quantity",
            "ce_symbol", "pe_symbol", "ce_entry_premium", "pe_entry_premium",
            "ce_exit_premium", "pe_exit_premium", "cpr_pct", "cpr_width",
            "combined_sl_rupees", "gross_pnl", "charges", "net_pnl",
            "signal_time", "entry_time", "exit_time", "exit_reason",
            "ce_order_ids", "pe_order_ids",
        ]
        rows = self.get_shortom_trades(date_from=date_from, date_to=date_to, limit=20000)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=cols)
        writer.writeheader()
        for r in reversed(rows):
            writer.writerow({c: r.get(c, "") for c in cols})
        return buf.getvalue()

    def export_shortom_signals_csv_text(self, date_from: str, date_to: str) -> str:
        cols = [
            "date", "time", "prev_high", "prev_low", "prev_close",
            "pp", "bc", "tc", "cpr_width", "cpr_pct", "threshold_pct",
            "nifty_price", "switch_status", "action", "reason", "linked_trade_id",
        ]
        rows = self.get_shortom_signals(date_from=date_from, date_to=date_to, limit=50000)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=cols)
        writer.writeheader()
        for r in reversed(rows):
            writer.writerow({c: r.get(c, "") for c in cols})
        return buf.getvalue()

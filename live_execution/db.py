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
    "angel_one_order_ids",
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
    "entry_spot",
    "exit_spot",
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
        self._restore_live_switch_state()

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

                    CREATE TABLE IF NOT EXISTS capital_withdrawals (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        month TEXT NOT NULL,
                        net_profit REAL NOT NULL DEFAULT 0.0,
                        suggested_withdraw REAL NOT NULL DEFAULT 0.0,
                        actual_withdrawn REAL NOT NULL DEFAULT 0.0,
                        angel_balance_after REAL NOT NULL DEFAULT 0.0,
                        note TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS capital_tasks (
                        task_id TEXT PRIMARY KEY,
                        task_type TEXT NOT NULL,
                        title TEXT NOT NULL,
                        message TEXT NOT NULL,
                        payload_json TEXT DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        created_at TEXT NOT NULL,
                        resolved_at TEXT DEFAULT ''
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
    # Switch & Runtime Safety State (Persists same IST day across restarts; resets to OFF on new IST day)
    # ------------------------------------------------------------------
    def _save_live_switch_state(self) -> None:
        now_str = _now_ist().isoformat()
        payload = json.dumps({
            "date": self._live_switch_date,
            "enabled": bool(self._live_trading_on),
            "groups": dict(self._group_live_switches),
        })
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO auto_trade_settings (key, value_json, updated_at)
                VALUES ('live_switch_state', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (payload, now_str),
            )

    def _restore_live_switch_state(self) -> None:
        today = _today_ist_str()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT value_json FROM auto_trade_settings WHERE key = 'live_switch_state'"
                ).fetchone()
            if not row:
                return
            try:
                st = json.loads(row["value_json"])
            except Exception:
                return
            if isinstance(st, dict) and st.get("date") == today:
                grps = st.get("groups") or {}
                self._group_live_switches = {
                    "GROUP_A": bool(grps.get("GROUP_A", False)),
                    "GROUP_B": bool(grps.get("GROUP_B", False)),
                    "GROUP_C": bool(grps.get("GROUP_C", False)),
                }
                self._live_trading_on = bool(st.get("enabled", False)) or any(self._group_live_switches.values())
                self._live_switch_date = today

    def get_live_switch(self) -> bool:
        with self._lock:
            today = _today_ist_str()
            if self._live_switch_date != today:
                self._live_trading_on = False
                self._group_live_switches = {"GROUP_A": False, "GROUP_B": False, "GROUP_C": False}
                self._live_switch_date = today
                self._save_live_switch_state()
            return self._live_trading_on

    def set_live_switch(self, enabled: bool) -> bool:
        with self._lock:
            self._live_switch_date = _today_ist_str()
            val = bool(enabled)
            self._live_trading_on = val
            self._group_live_switches = {"GROUP_A": val, "GROUP_B": val, "GROUP_C": val}
            self._save_live_switch_state()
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
            self._save_live_switch_state()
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
            "entry_spot",
            "exit_spot",
        ):
            if k in trade:
                meta[k] = trade[k]
        rec = dict(trade)
        rec["meta"] = meta
        self.upsert_trade(rec)

    def _hydrate_trade_meta(self, row_dict: Dict[str, Any]) -> Dict[str, Any]:
        if "angel_one_order_ids" not in row_dict or not row_dict.get("angel_one_order_ids"):
            row_dict["angel_one_order_ids"] = row_dict.get("groww_order_ids", "")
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
                meta = json.loads(t.get("meta_json") or "{}")
                if "exit_spot" in exit_data:
                    meta["exit_spot"] = exit_data["exit_spot"]
                t["meta"] = meta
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
                return [self._hydrate_trade_meta(dict(r)) for r in rows]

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
                    row_out = {col: r.get(col, "") for col in TRADE_CSV_COLUMNS}
                    if not row_out.get("angel_one_order_ids"):
                        row_out["angel_one_order_ids"] = r.get("groww_order_ids", "")
                    writer.writerow(row_out)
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
            row_out = {col: r.get(col, "") for col in TRADE_CSV_COLUMNS}
            if not row_out.get("angel_one_order_ids"):
                row_out["angel_one_order_ids"] = r.get("groww_order_ids", "")
            writer.writerow(row_out)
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

    # ------------------------------------------------------------------
    # Capital & Smart Lot Scaling Manager (₹34,999 base, C->B->A, 50% monthly withdraw)
    # ------------------------------------------------------------------
    def get_capital_state(self) -> Dict[str, Any]:
        default_state = {
            "start_capital": 34999.0,
            "peak_capital": 34999.0,
            "next_add_target": 65000.0,
            "scale_step": 0,
            "c_unlocked": False,
            "total_withdrawn": 0.0,
            "last_angel_cash": 0.0,
            "last_sync_at": "",
        }
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT value_json FROM auto_trade_settings WHERE key = 'capital_manager_state'"
                ).fetchone()
                if row:
                    try:
                        saved = json.loads(row["value_json"])
                        if isinstance(saved, dict):
                            default_state.update(saved)
                    except Exception:
                        pass
                return default_state

    def save_capital_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        now_str = _now_ist().isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO auto_trade_settings (key, value_json, updated_at)
                    VALUES ('capital_manager_state', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (json.dumps(state), now_str),
                )
        return state

    def update_start_capital(self, amount: float) -> Dict[str, Any]:
        st = self.get_capital_state()
        amt = max(1000.0, float(amount))
        st["start_capital"] = round(amt, 2)
        if st["peak_capital"] < amt:
            st["peak_capital"] = round(amt, 2)
        return self.save_capital_state(st)

    def _upsert_pending_task(self, conn: sqlite3.Connection, task_id: str, task_type: str, title: str, message: str, payload: Dict[str, Any]) -> None:
        now_str = _now_ist().isoformat()
        existing = conn.execute(
            "SELECT status FROM capital_tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if existing:
            return
        conn.execute(
            """
            INSERT INTO capital_tasks (task_id, task_type, title, message, payload_json, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (task_id, task_type, title, message, json.dumps(payload), now_str),
        )

    def evaluate_capital_and_tasks(self, angel_cash: Optional[float] = None) -> Dict[str, Any]:
        settings = self.get_settings()
        st = self.get_capital_state()
        now_dt = _now_ist()
        if angel_cash is not None and angel_cash >= 0:
            st["last_angel_cash"] = round(float(angel_cash), 2)
            st["last_sync_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

        with self._lock:
            with self._connect() as conn:
                # 1. Open LIVE trades & blocked margin
                open_rows = conn.execute(
                    "SELECT group_name, lots, quantity, entry_premium, option_type, symbol FROM trades WHERE status = 'OPEN' AND mode = 'LIVE'"
                ).fetchall()
                open_by_group = {"GROUP_A": 0, "GROUP_B": 0, "GROUP_C": 0}
                blocked_margin = 0.0
                for r in open_rows:
                    gn = str(r["group_name"] or "")
                    if gn in open_by_group:
                        open_by_group[gn] += 1
                    blocked_margin += float(r["entry_premium"] or 0.0) * int(r["quantity"] or 0)

                # 2. Closed LIVE trades -> total P&L, daily ledger, monthly P&L, and trade-based Peak/DD (after charges)
                closed_rows = conn.execute(
                    "SELECT date, net_pnl, exit_time FROM trades WHERE status = 'CLOSED' AND mode = 'LIVE' ORDER BY date ASC, exit_time ASC"
                ).fetchall()
                total_live_closed_pnl = 0.0
                pnl_peak = 0.0
                daily_map: Dict[str, Dict[str, Any]] = {}
                monthly_map: Dict[str, float] = {}
                for r in closed_rows:
                    d_str = str(r["date"] or "")
                    pnl = float(r["net_pnl"] or 0.0)
                    total_live_closed_pnl += pnl
                    if total_live_closed_pnl > pnl_peak:
                        pnl_peak = total_live_closed_pnl
                    if d_str:
                        if d_str not in daily_map:
                            daily_map[d_str] = {"date": d_str, "trades": 0, "net_pnl": 0.0}
                        daily_map[d_str]["trades"] += 1
                        daily_map[d_str]["net_pnl"] = round(daily_map[d_str]["net_pnl"] + pnl, 2)
                        ym = d_str[:7]
                        monthly_map[ym] = round(monthly_map.get(ym, 0.0) + pnl, 2)

                # Build running daily ledger
                start_cap = 34999.0
                st["start_capital"] = start_cap
                daily_ledger = []
                running = start_cap
                for d_str in sorted(daily_map.keys()):
                    item = daily_map[d_str]
                    running = round(running + item["net_pnl"], 2)
                    daily_ledger.append({
                        "date": d_str,
                        "trades": item["trades"],
                        "net_pnl": item["net_pnl"],
                        "running_equity": running,
                    })
                daily_ledger.reverse()

                # Current live equity from Angel One (cash + blocked margin), fallback to ledger
                cash_val = float(st["last_angel_cash"] or 0.0)
                if cash_val > 0 or blocked_margin > 0:
                    live_equity = round(cash_val + blocked_margin, 2)
                else:
                    live_equity = round(start_cap + total_live_closed_pnl - float(st["total_withdrawn"]), 2)

                # Peak & DD strictly based on closed LIVE trade net_pnl (after charges)
                st["peak_capital"] = round(start_cap + pnl_peak, 2)
                dd_amt = round(max(0.0, pnl_peak - total_live_closed_pnl), 2)

                a_lots = int(settings.get("group_a_lots", 1) or 1)
                b_lots = int(settings.get("group_b_lots", 1) or 1)
                c_lots = int(settings.get("group_c_lots", 1) or 1)
                gsw = self.get_group_live_switches()
                c_live_on = bool(gsw.get("GROUP_C", False))
                c_unlocked = bool(st.get("c_unlocked", False)) or (c_live_on and live_equity >= 65000.0)
                st["c_unlocked"] = c_unlocked

                # 3. Generate pending tasks (UNLOCK_C, ADD_LOT, REDUCE_LOT, MONTH_WITHDRAW)
                scale_step = int(st.get("scale_step", 0) or 0)
                next_add = float(st.get("next_add_target", 65000.0) or 65000.0)
                order = ["GROUP_C", "GROUP_B", "GROUP_A"]

                if not c_unlocked and live_equity >= 65000.0:
                    self._upsert_pending_task(
                        conn,
                        "UNLOCK_C_65K",
                        "UNLOCK_C",
                        "Unlock Group C LIVE (1 Lot)",
                        f"Account equity reached ₹{live_equity:,.0f} (>= ₹65,000). Turn Group C LIVE permanently at 1 lot.",
                        {"target_group": "GROUP_C", "new_lots": 1, "equity": live_equity},
                    )
                elif live_equity >= next_add and scale_step < 58:
                    grp = order[scale_step % 3]
                    cur_l = a_lots if grp == "GROUP_A" else (b_lots if grp == "GROUP_B" else c_lots)
                    if cur_l < 20:
                        self._upsert_pending_task(
                            conn,
                            f"ADD_LOT_STEP_{scale_step + 1}",
                            "ADD_LOT",
                            f"Add +1 Lot in {grp.replace('_', ' ')}",
                            f"Equity ₹{live_equity:,.0f} crossed ₹{next_add:,.0f} (+₹25k milestone). Increase {grp.replace('_', ' ')} from {cur_l} → {cur_l + 1} lots.",
                            {"target_group": grp, "old_lots": cur_l, "new_lots": cur_l + 1, "next_step": scale_step + 1, "equity": live_equity},
                        )

                extra_lots = max(0, a_lots - 1) + max(0, b_lots - 1) + (max(0, c_lots - 1) if c_unlocked else 0)
                dd_trigger = extra_lots * 10000.0
                if extra_lots > 0 and dd_amt >= dd_trigger and scale_step > (1 if c_unlocked else 0):
                    prev_step = scale_step - 1
                    grp = order[prev_step % 3]
                    cur_l = a_lots if grp == "GROUP_A" else (b_lots if grp == "GROUP_B" else c_lots)
                    min_l = 1
                    if cur_l > min_l:
                        self._upsert_pending_task(
                            conn,
                            f"REDUCE_LOT_{prev_step}_{int(st['peak_capital'])}",
                            "REDUCE_LOT",
                            f"Reduce -1 Lot in {grp.replace('_', ' ')}",
                            f"Drawdown ₹{dd_amt:,.0f} hit {extra_lots} extra lots × ₹10k (₹{dd_trigger:,.0f}). Reduce {grp.replace('_', ' ')} from {cur_l} → {cur_l - 1} lots.",
                            {"target_group": grp, "old_lots": cur_l, "new_lots": cur_l - 1, "next_step": prev_step, "equity": live_equity},
                        )

                cur_ym = now_dt.strftime("%Y-%m")
                recorded_months = {
                    str(r["month"])
                    for r in conn.execute("SELECT month FROM capital_withdrawals").fetchall()
                }
                for ym, m_net in sorted(monthly_map.items()):
                    if ym < cur_ym and m_net > 0 and ym not in recorded_months:
                        sug = round(m_net * 0.50, 2)
                        self._upsert_pending_task(
                            conn,
                            f"MONTH_WITHDRAW_{ym}",
                            "MONTH_WITHDRAW",
                            f"Month-End 50% Withdrawal ({ym})",
                            f"{ym} closed with +₹{m_net:,.2f} net LIVE profit. Suggested 50% withdrawal: ₹{sug:,.2f}. Withdraw from Angel One and click Complete to sync new balance.",
                            {"month": ym, "net_profit": m_net, "suggested_withdraw": sug},
                        )

                pending_tasks = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM capital_tasks WHERE status = 'PENDING' ORDER BY created_at DESC"
                    ).fetchall()
                ]
                recent_tasks = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM capital_tasks ORDER BY created_at DESC LIMIT 20"
                    ).fetchall()
                ]
                withdrawals = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM capital_withdrawals ORDER BY id DESC LIMIT 30"
                    ).fetchall()
                ]

        self.save_capital_state(st)
        return {
            "state": st,
            "live_equity": live_equity,
            "angel_cash": cash_val,
            "blocked_margin": round(blocked_margin, 2),
            "total_live_closed_pnl": round(total_live_closed_pnl, 2),
            "open_by_group": open_by_group,
            "lots": {"GROUP_A": a_lots, "GROUP_B": b_lots, "GROUP_C": c_lots},
            "group_live_switches": gsw,
            "extra_lots": extra_lots,
            "step_down_trigger": dd_trigger,
            "current_drawdown": max(0.0, dd_amt),
            "pending_tasks": pending_tasks,
            "recent_tasks": recent_tasks,
            "withdrawals": withdrawals,
            "daily_ledger": daily_ledger[:45],
        }

    def resolve_capital_task(self, task_id: str, action: str, angel_cash_after: Optional[float] = None) -> Dict[str, Any]:
        act = str(action or "").upper().strip()
        if act not in ("COMPLETE", "DISMISS"):
            raise ValueError("Action must be COMPLETE or DISMISS")
        now_str = _now_ist().isoformat()

        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM capital_tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                if not row:
                    raise ValueError(f"Task {task_id} not found")
                task = dict(row)
                payload = json.loads(task.get("payload_json") or "{}")
                t_type = str(task["task_type"])

                if act == "COMPLETE":
                    st = self.get_capital_state()
                    if t_type == "UNLOCK_C":
                        self.update_settings({"group_c_lots": max(1, int(payload.get("new_lots", 1)))})
                        self.set_group_live_switch("GROUP_C", True)
                        st["c_unlocked"] = True
                        st["scale_step"] = max(1, int(st.get("scale_step", 0)))
                        eq_now = float(payload.get("equity") or st.get("peak_capital") or 65000.0)
                        st["next_add_target"] = round(eq_now + 25000.0, 2)
                        self.save_capital_state(st)
                    elif t_type == "ADD_LOT":
                        grp = str(payload.get("target_group", ""))
                        new_l = int(payload.get("new_lots", 1))
                        key_map = {"GROUP_A": "group_a_lots", "GROUP_B": "group_b_lots", "GROUP_C": "group_c_lots"}
                        if grp in key_map:
                            self.update_settings({key_map[grp]: new_l})
                        st["scale_step"] = int(payload.get("next_step", int(st.get("scale_step", 0)) + 1))
                        st["next_add_target"] = round(float(st.get("next_add_target", 65000.0)) + 25000.0, 2)
                        self.save_capital_state(st)
                    elif t_type == "REDUCE_LOT":
                        grp = str(payload.get("target_group", ""))
                        new_l = max(1, int(payload.get("new_lots", 1)))
                        key_map = {"GROUP_A": "group_a_lots", "GROUP_B": "group_b_lots", "GROUP_C": "group_c_lots"}
                        if grp in key_map:
                            self.update_settings({key_map[grp]: new_l})
                        eq_now = float(payload.get("equity") or st.get("last_angel_cash") or 40000.0)
                        st["scale_step"] = max(1 if st.get("c_unlocked") else 0, int(payload.get("next_step", 0)))
                        st["peak_capital"] = round(eq_now, 2)
                        st["next_add_target"] = round(eq_now + 25000.0, 2)
                        self.save_capital_state(st)
                    elif t_type == "MONTH_WITHDRAW":
                        sug = float(payload.get("suggested_withdraw", 0.0))
                        m_net = float(payload.get("net_profit", 0.0))
                        ym = str(payload.get("month", ""))
                        prev_cash = float(st.get("last_angel_cash") or 0.0)
                        new_cash = float(angel_cash_after) if (angel_cash_after is not None and angel_cash_after >= 0) else max(0.0, prev_cash - sug)
                        actual_wd = round(max(0.0, prev_cash - new_cash), 2) if (prev_cash > new_cash and angel_cash_after is not None) else round(sug, 2)
                        conn.execute(
                            """
                            INSERT INTO capital_withdrawals (month, net_profit, suggested_withdraw, actual_withdrawn, angel_balance_after, note, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (ym, m_net, sug, actual_wd, new_cash, "Monthly 50% withdrawal confirmed", now_str),
                        )
                        st["total_withdrawn"] = round(float(st.get("total_withdrawn", 0.0)) + actual_wd, 2)
                        if angel_cash_after is not None and angel_cash_after >= 0:
                            st["last_angel_cash"] = round(new_cash, 2)
                            st["last_sync_at"] = _now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
                        st["peak_capital"] = round(new_cash, 2)
                        st["next_add_target"] = round(max(float(st.get("next_add_target", 65000.0)), new_cash + 25000.0), 2)
                        self.save_capital_state(st)

                new_status = "COMPLETED" if act == "COMPLETE" else "DISMISSED"
                conn.execute(
                    "UPDATE capital_tasks SET status = ?, resolved_at = ? WHERE task_id = ?",
                    (new_status, now_str, task_id),
                )
        return self.evaluate_capital_and_tasks(angel_cash=angel_cash_after)

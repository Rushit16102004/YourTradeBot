"""
Persistent SQLite store for chart signals (Main Strategy & PF9_4 HMM Signals).
Seeds past 3+ months once from historical candles, then appends only newly
closed 5m signals incrementally so live market ticks never re-scan 5,400+ bars.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytz

IST = pytz.timezone("Asia/Kolkata")
logger = logging.getLogger("ChartSignalsDB")

DB_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "chart_signals.db",
)


class ChartSignalsDB:
    _instance: Optional["ChartSignalsDB"] = None
    _init_lock = threading.Lock()

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @classmethod
    def get_instance(cls) -> "ChartSignalsDB":
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chart_signals (
                        signal_type TEXT NOT NULL,
                        time_ts INTEGER NOT NULL,
                        timestamp TEXT NOT NULL,
                        signal TEXT NOT NULL,
                        price REAL NOT NULL,
                        entry_price REAL,
                        target_price REAL,
                        stop_loss REAL,
                        reason TEXT DEFAULT '',
                        position TEXT DEFAULT '',
                        color TEXT DEFAULT '',
                        shape TEXT DEFAULT '',
                        text TEXT DEFAULT '',
                        PRIMARY KEY (signal_type, time_ts)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cs_type_ts ON chart_signals(signal_type, time_ts);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chart_signals_meta (
                        signal_type TEXT PRIMARY KEY,
                        last_processed_ts INTEGER NOT NULL DEFAULT 0,
                        seeded_at TEXT NOT NULL
                    )
                    """
                )

    def get_last_processed_ts(self, signal_type: str) -> int:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT last_processed_ts FROM chart_signals_meta WHERE signal_type = ?",
                    (signal_type,),
                ).fetchone()
                return int(row["last_processed_ts"]) if row else 0

    def set_last_processed_ts(self, signal_type: str, ts: int) -> None:
        now_iso = datetime.now(IST).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO chart_signals_meta (signal_type, last_processed_ts, seeded_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(signal_type) DO UPDATE SET
                        last_processed_ts = excluded.last_processed_ts,
                        seeded_at = excluded.seeded_at
                    """,
                    (signal_type, int(ts), now_iso),
                )

    def delete_pf9_before(self, cutoff_ts: int) -> None:
        """Remove historical PF9_A/B/C markers before cutoff_ts so they can be re-seeded cleanly."""
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM chart_signals WHERE signal_type IN ('PF9_A', 'PF9_B', 'PF9_C') AND time_ts < ?",
                    (int(cutoff_ts),),
                )

    def bulk_insert_signals(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["signal_type"]),
                int(r["time_ts"]),
                str(r.get("timestamp", "")),
                str(r.get("signal", "")),
                float(r.get("price", 0.0)),
                float(r["entry_price"]) if r.get("entry_price") is not None else None,
                float(r["target_price"]) if r.get("target_price") is not None else None,
                float(r["stop_loss"]) if r.get("stop_loss") is not None else None,
                str(r.get("reason", "")),
                str(r.get("position", "")),
                str(r.get("color", "")),
                str(r.get("shape", "")),
                str(r.get("text", "")),
            )
            for r in rows
        ]
        with self._lock:
            with self._connect() as conn:
                cur = conn.executemany(
                    """
                    INSERT OR IGNORE INTO chart_signals (
                        signal_type, time_ts, timestamp, signal, price,
                        entry_price, target_price, stop_loss, reason,
                        position, color, shape, text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tuples,
                )
                return cur.rowcount

    def get_main_signals(self, since_ts: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT time_ts, timestamp, signal, price, entry_price, target_price, stop_loss, reason
                    FROM chart_signals
                    WHERE signal_type = 'MAIN' AND time_ts >= ?
                    ORDER BY time_ts ASC
                    """,
                    (int(since_ts),),
                ).fetchall()
        return [
            {
                "timestamp": r["timestamp"],
                "time_ts": int(r["time_ts"]),
                "signal": r["signal"],
                "price": float(r["price"]),
                "entry_price": float(r["entry_price"]) if r["entry_price"] is not None else None,
                "target_price": float(r["target_price"]) if r["target_price"] is not None else None,
                "stop_loss": float(r["stop_loss"]) if r["stop_loss"] is not None else None,
                "reason": r["reason"],
            }
            for r in rows
        ]

    def get_pf9_markers(self, since_ts: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT time_ts, position, color, shape, text
                    FROM chart_signals
                    WHERE signal_type IN ('PF9_A', 'PF9_B', 'PF9_C') AND time_ts >= ?
                    ORDER BY time_ts ASC
                    """,
                    (int(since_ts),),
                ).fetchall()
        return [
            {
                "time": int(r["time_ts"]),
                "position": r["position"],
                "color": r["color"],
                "shape": r["shape"],
                "text": r["text"],
            }
            for r in rows
        ]

"""
Configuration and defaults for live_execution Option Auto Trading.
Angel One SmartAPI credentials are read strictly from environment variables (.env).
Never hardcoded or exposed to frontend/logs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

LIVE_EXEC_DIR = Path(__file__).resolve().parent
DATA_DIR = LIVE_EXEC_DIR / "data"
CSV_DIR = DATA_DIR / "csv"
MODELS_DIR = LIVE_EXEC_DIR / "models"
TEMPLATES_DIR = LIVE_EXEC_DIR / "templates"
DB_PATH = DATA_DIR / "auto_trading.db"

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(CSV_DIR, exist_ok=True)
os.makedirs(MODELS_DIR, exist_ok=True)
os.makedirs(TEMPLATES_DIR, exist_ok=True)


@dataclass(frozen=True)
class AngelExecConfig:
    api_key: str = os.getenv("ANGEL_API_KEY", "")
    client_id: str = os.getenv("ANGEL_CLIENT_ID", "")
    password: str = os.getenv("ANGEL_PASSWORD", "")
    totp_secret: str = os.getenv("ANGEL_TOTP_SECRET", "")

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.client_id and self.password and self.totp_secret)


DEFAULT_SETTINGS = {
    "lots": 1,
    "group_a_lots": 1,
    "group_a_max_open": 1,
    "group_b_lots": 1,
    "group_b_max_open": 1,
    "default_lot_size": 65,
    "group_a_target": 230.0,        # NIFTY spot pts
    "group_a_hard_sl": 65.0,        # NIFTY spot pts
    "group_a_tsl_activate": 100.0,  # NIFTY spot pts
    "group_a_tsl_trail": 70.0,      # NIFTY spot pts
    "group_b_target": 275.0,        # NIFTY spot pts
    "group_b_tsl_activate": 100.0,  # NIFTY spot pts
    "group_b_tsl_trail": 70.0,      # NIFTY spot pts
    "group_b_candle_sl": 65.0,      # NIFTY spot pts
    "group_b_hard_sl": 85.0,        # NIFTY spot pts
    "group_c_lots": 1,
    "group_c_max_open": 1,
    "group_c_target": 200.0,        # NIFTY spot pts
    "group_c_hard_sl": 80.0,        # NIFTY spot pts
    "group_c_tsl_activate": 100.0,  # NIFTY spot pts
    "group_c_tsl_trail": 70.0,      # NIFTY spot pts
    "group_c_cooldown_bars": 12,    # 60-min cooldown after SL
    "group_c_prob_threshold": 0.72,
    "post_tp_trail": 30.0,          # Post-TP trailing stop (pts) once TP Activate point is reached (0 = fixed TP exit)
    "daily_profit_limit": 600000.0,
    "daily_loss_limit": 350000.0,
    "max_trades_per_day": 0,  # 0 = Unlimited (OFF by default per admin preference)
    "max_sl_per_group_per_day": 2,  # Block a group for the rest of the day after 2 SLs (0 = Unlimited)
    "no_entry_after": "14:30",
    "force_exit_time": "15:20",
    "use_broker_sl": False,
    "broker_sl_delta": 0.55,
    "enhance_distup_plus1": False,
    "enhance_vix_strike": False,
    "daily_vix_value": 0.0,
    "daily_vix_date": "",
    "paused": False,
    "emergency_stopped": False,
}

SHORTOM_DEFAULT_SETTINGS = {
    "lots": 1,
    "default_lot_size": 65,
    "cpr_threshold_pct": 0.11,
    "combined_sl_rupees": 5000.0,
    "entry_start_time": "09:15:05",
    "entry_end_time": "09:16:00",
    "force_exit_time": "15:25",
    "paused": False,
    "emergency_stopped": False,
}

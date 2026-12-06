"""
Configuration and defaults for live_execution Option Auto Trading.
Groww credentials are read strictly from environment variables (.env) and are left
blank until provided by the admin. Never hardcoded or exposed to frontend/logs.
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
class GrowwConfig:
    api_key: str = os.getenv("GROWW_API_KEY", "")
    api_secret: str = os.getenv("GROWW_API_SECRET", "")
    totp_secret: str = os.getenv("GROWW_TOTP_SECRET", "")
    access_token: str = os.getenv("GROWW_ACCESS_TOKEN", "")
    static_ip: str = os.getenv("GROWW_STATIC_IP", "130.210.26.32")

    @property
    def is_configured(self) -> bool:
        return bool((self.api_key and (self.api_secret or self.totp_secret)) or self.access_token)


DEFAULT_SETTINGS = {
    "lots": 1,
    "default_lot_size": 65,
    "group_a_target": 9000.0,
    "group_a_hard_sl": 6000.0,
    "group_a_tsl_activate": 3500.0,
    "group_a_tsl_trail": 2000.0,
    "group_b_target": 3000.0,
    "group_b_tsl_activate": 1500.0,
    "group_b_tsl_trail": 1000.0,
    "group_b_candle_sl": 2000.0,
    "group_b_hard_sl": 2500.0,
    "daily_profit_limit": 6000.0,
    "daily_loss_limit": 3500.0,
    "max_trades_per_day": 0,  # 0 = Unlimited (OFF by default per admin preference)
    "no_entry_after": "14:30",
    "force_exit_time": "15:20",
    "use_broker_sl": True,
    "paused": False,
    "emergency_stopped": False,
}

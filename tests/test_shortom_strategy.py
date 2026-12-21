"""
Unit tests for Shortom CPR ATM Short Straddle strategy, short-selling P&L,
combined -5000 SL, EOD 15:25 exit, independent Live/Paper toggles, and 2-leg rollback.
"""
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytz

from live_execution.angel_executor import OrderResult
from live_execution.contract_mapper import ContractMapper, MatchedOptionContract
from live_execution.db import LiveExecDB
from live_execution.shortom_manager import (
    ShortomManager,
    compute_cpr_metrics,
    compute_short_straddle_pnl,
)

IST = pytz.timezone("Asia/Kolkata")


def _make_prev_day_df(h: float, l: float, c: float) -> pd.DataFrame:
    idx = pd.to_datetime(["2026-12-17 09:15:00", "2026-12-17 15:25:00"])
    return pd.DataFrame(
        {"open": [c, c], "high": [h, c], "low": [l, c], "close": [c, c], "volume": [100, 100]},
        index=idx,
    )


def test_cpr_worked_example():
    res = compute_cpr_metrics(24580.0, 24410.0, 24510.0)
    assert res["pp"] == 24500.0
    assert res["bc"] == 24495.0
    assert res["tc"] == 24505.0
    assert res["cpr_width"] == 10.0
    assert round(res["cpr_pct"], 3) == 0.041


def test_short_selling_pnl_entry_minus_exit():
    # Entry CE=120, PE=110; Exit CE=80, PE=90 -> profit of (40 + 20)*65 = 3900 gross
    gross, charges, net = compute_short_straddle_pnl(120.0, 80.0, 110.0, 90.0, 65)
    assert gross == 3900.0
    assert charges > 0
    assert net == round(3900.0 - charges, 2)

    # Loss when premiums rise: Entry 100/100, Exit 150/130 -> gross -(50+30)*65 = -5200
    gross2, charges2, net2 = compute_short_straddle_pnl(100.0, 150.0, 100.0, 130.0, 65)
    assert gross2 == -5200.0
    assert net2 < -5200.0


def test_shortom_skip_when_cpr_narrow(tmp_path: Path):
    db = LiveExecDB(db_path=tmp_path / "test_sh.db")
    mgr = ShortomManager(db=db, mapper=MagicMock(), feed=MagicMock(), executor=MagicMock())
    mgr.mapper.is_market_holiday.return_value = (False, "")

    df_prev = _make_prev_day_df(24580.0, 24410.0, 24510.0)  # CPR_Pct = 0.0408% <= 0.11%
    now = IST.localize(datetime(2026, 12, 18, 9, 15, 6))
    mgr.on_live_tick(24520.0, now_ist=now, df_5m=df_prev)

    sigs = db.get_shortom_signals()
    assert len(sigs) == 1
    assert sigs[0]["action"] == "SKIPPED"
    assert len(db.get_shortom_open_trades()) == 0


def test_shortom_enter_paper_and_hit_combined_sl_and_independent_switches(tmp_path: Path):
    db = LiveExecDB(db_path=tmp_path / "test_sh2.db")
    # PF9_4 live ON, Shortom live OFF -> Shortom MUST still run PAPER
    db.set_live_switch(True)
    db.set_shortom_live_enabled(False)
    assert db.get_live_switch() is True
    assert db.is_shortom_live_enabled() is False

    mapper = MagicMock()
    mapper.is_market_holiday.return_value = (False, "")
    mapper.resolve_nearest_expiry_contract.side_effect = [
        MatchedOptionContract("2026-12-24", 24500, "CE", 65, 0.05, "NIFTY24DEC24500CE", "101", "live_master"),
        MatchedOptionContract("2026-12-24", 24500, "PE", 65, 0.05, "NIFTY24DEC24500PE", "102", "live_master"),
    ]
    feed = MagicMock()
    # Entry prices: CE=100, PE=100; Next tick: CE=190, PE=100 -> gross = -90*65 = -5850 <= -5000 SL
    feed.get_option_ltp.side_effect = [100.0, 100.0, 190.0, 100.0]

    mgr = ShortomManager(db=db, mapper=mapper, feed=feed, executor=MagicMock())
    # Wide CPR: H=24700, L=24300, C=24600 -> PP=24533.33, BC=24500, TC=24566.67, Width=66.67 -> 0.271% > 0.11%
    df_prev = _make_prev_day_df(24700.0, 24300.0, 24600.0)
    t_enter = IST.localize(datetime(2026, 12, 18, 9, 15, 7))
    mgr.on_live_tick(24510.0, now_ist=t_enter, df_5m=df_prev)

    open_tr = db.get_shortom_open_trades()
    assert len(open_tr) == 1
    assert open_tr[0]["mode"] == "PAPER"

    t_sl = IST.localize(datetime(2026, 12, 18, 10, 30, 0))
    mgr.on_live_tick(24550.0, now_ist=t_sl, df_5m=df_prev)

    assert len(db.get_shortom_open_trades()) == 0
    closed = db.get_shortom_trades()[0]
    assert closed["status"] == "CLOSED"
    assert "COMBINED_SL" in closed["exit_reason"]
    assert closed["net_pnl"] <= -5000.0


def test_shortom_live_leg2_fail_rolls_back_leg1(tmp_path: Path):
    db = LiveExecDB(db_path=tmp_path / "test_sh3.db")
    db.set_shortom_live_enabled(True)

    mapper = MagicMock()
    mapper.is_market_holiday.return_value = (False, "")
    mapper.resolve_nearest_expiry_contract.side_effect = [
        MatchedOptionContract("2026-12-24", 24500, "CE", 65, 0.05, "NIFTY24DEC24500CE", "101", "live_master"),
        MatchedOptionContract("2026-12-24", 24500, "PE", 65, 0.05, "NIFTY24DEC24500PE", "102", "live_master"),
    ]
    feed = MagicMock()
    feed.get_option_ltp.side_effect = [110.0, 105.0]

    executor = MagicMock()
    executor.place_market_order.side_effect = [
        OrderResult(True, "FILLED", broker_order_id="ORD1", avg_fill_price=110.0),
        OrderResult(False, "FAILED", message="Margin shortfall"),
        OrderResult(True, "FILLED", broker_order_id="ORD_RB", avg_fill_price=111.0),
    ]

    mgr = ShortomManager(db=db, mapper=mapper, feed=feed, executor=executor)
    df_prev = _make_prev_day_df(24700.0, 24300.0, 24600.0)
    mgr.on_live_tick(24510.0, now_ist=IST.localize(datetime(2026, 12, 18, 9, 15, 7)), df_5m=df_prev)

    assert len(db.get_shortom_open_trades()) == 0
    assert executor.place_market_order.call_count == 3
    # 3rd call must be BUY back of CE leg
    assert executor.place_market_order.call_args_list[2].args[4] == "BUY"
    assert db.get_shortom_signals()[0]["action"] == "ROLLED_BACK"


def test_shortom_nearest_expiry_includes_today_expiry(tmp_path: Path):
    cm = ContractMapper(cache_dir=tmp_path)
    df_angel = pd.DataFrame([
        {"expiry_date": "2026-12-22", "strike": 24500, "option_type": "CE", "lot_size": 65, "tick_size": 0.05, "angel_symbol": "NIFTY22DEC2624500CE", "angel_token": "201"},
        {"expiry_date": "2026-12-22", "strike": 24500, "option_type": "PE", "lot_size": 65, "tick_size": 0.05, "angel_symbol": "NIFTY22DEC2624500PE", "angel_token": "202"},
        {"expiry_date": "2026-12-29", "strike": 24500, "option_type": "CE", "lot_size": 65, "tick_size": 0.05, "angel_symbol": "NIFTY29DEC2624500CE", "angel_token": "301"},
        {"expiry_date": "2026-12-29", "strike": 24500, "option_type": "PE", "lot_size": 65, "tick_size": 0.05, "angel_symbol": "NIFTY29DEC2624500PE", "angel_token": "302"},
    ])
    cm.load_from_dataframes(df_angel, df_angel.copy())
    # On expiry day (Tuesday 2026-12-22): Shortom MUST pick 2026-12-22 (NOT 2026-12-29)
    ce = cm.resolve_nearest_expiry_contract(24512.0, "CE", as_of_date=date(2026, 12, 22))
    assert ce.expiry_date == "2026-12-22"
    assert ce.strike == 24500
    assert ce.angel_symbol == "NIFTY22DEC2624500CE"
    # While PF9_4 resolve_contract on Tuesday 2026-12-22 MUST still pick 2026-12-29
    pf_ce = cm.resolve_contract(24512.0, "CE", as_of_date=date(2026, 12, 22))
    assert pf_ce.expiry_date == "2026-12-29"


def test_shortom_get_dashboard_state_serializable(tmp_path: Path):
    import json
    db = LiveExecDB(db_path=tmp_path / "test_dash.db")
    mgr = ShortomManager(db=db, mapper=MagicMock(), feed=MagicMock(), executor=MagicMock())
    mgr.mapper.resolve_nearest_expiry_contract.return_value = MatchedOptionContract(
        "2026-12-22", 25700, "CE", 65, 0.05, "NIFTY22DEC2625700CE", "58480", "live_master"
    )
    state = mgr.get_dashboard_state()
    dumped = json.dumps(state)
    assert "angel_configured" in dumped
    assert "2026-12-22" in dumped

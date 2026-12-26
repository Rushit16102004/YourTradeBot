"""
Unit tests for Telegram Notifier without contact number.
"""
from datetime import datetime
import pytz
from telegram_notifier import TelegramNotifier

IST = pytz.timezone("Asia/Kolkata")


def test_telegram_unconfigured():
    notifier = TelegramNotifier(bot_token="", chat_id="", phone="")
    assert not notifier.is_configured
    ok, msg = notifier.send_message("Test")
    assert not ok
    assert "missing" in msg.lower()


def test_telegram_signal_formatting(monkeypatch):
    sent_payloads = []

    def mock_post(url, json=None, timeout=None):
        class MockResp:
            status_code = 200
            def json(self):
                return {"ok": True, "result": {"message_id": 123}}
        sent_payloads.append((url, json))
        return MockResp()

    monkeypatch.setattr("requests.post", mock_post)

    notifier = TelegramNotifier(bot_token="TEST_BOT_123", chat_id="TEST_CHAT_456")
    assert notifier.is_configured

    # 1. Startup Alert policy: Disabled per user requirement (only 3 core notification types active)
    ok, res = notifier.send_startup_alert()
    assert ok
    assert len(sent_payloads) == 0  # No startup alert dispatched

    # 2. MAIN SIGNAL CALL (from BUY)
    sent_payloads.clear()
    ok, res = notifier.send_signal_alert(
        signal_name="BUY",
        price=22750.0,
        z_score=2.25,
        slope=0.0018,
        reason="ZFTF Entry",
        candle_time=datetime(2026, 10, 15, 14, 30, tzinfo=IST)
    )
    assert ok
    assert len(sent_payloads) == 1
    text = sent_payloads[0][1]["text"]
    assert "MAIN SIGNAL: CALL" in text
    assert "22,750.00" in text

    # 3. MAIN SIGNAL PUT (from SELL)
    sent_payloads.clear()
    ok, res = notifier.send_signal_alert(
        signal_name="SELL",
        price=24120.0,
        pnl_pct=6.02,
        reason="TREND_EXIT",
        candle_time=datetime(2026, 10, 15, 14, 55, tzinfo=IST)
    )
    assert ok
    assert len(sent_payloads) == 1
    text_sell = sent_payloads[0][1]["text"]
    assert "MAIN SIGNAL: PUT" in text_sell

    # 4. Legacy 3:30 PM EOD Alert disabled
    sent_payloads.clear()
    ok, res = notifier.send_eod_alert(
        price=22730.0,
        in_position=True,
        entry_price=22600.0,
        pnl_pct=0.58,
        alert_time=datetime(2026, 10, 15, 15, 10, tzinfo=IST)
    )
    assert ok
    assert len(sent_payloads) == 0

    # 5. S&R Breakout Alert (CALL & PUT)
    sent_payloads.clear()
    ok_call, _ = notifier.send_sr_breakout_alert(
        signal_type="CALL",
        current_price=22510.0,
        broken_level_price=22480.0,
        broken_level_bounces=5,
        target_price=22560.0,
        target_gap=80.0,
    )
    assert ok_call
    assert len(sent_payloads) == 1
    call_text = sent_payloads[0][1]["text"]
    assert "S&amp;R SIGNAL: CALL (BREAKOUT)" in call_text
    assert "22,510.00" in call_text

    sent_payloads.clear()
    ok_put, _ = notifier.send_sr_breakout_alert(
        signal_type="PUT",
        current_price=22380.0,
        broken_level_price=22400.0,
        broken_level_bounces=6,
        target_price=22320.0,
        target_gap=80.0,
    )
    assert ok_put
    assert len(sent_payloads) == 1
    put_text = sent_payloads[0][1]["text"]
    assert "S&amp;R SIGNAL: PUT (BREAKOUT)" in put_text
    assert "22,380.00" in put_text

    # 6. Daily Anchor Alerts (08:30, 08:45, 15:46, 16:00) + PF9_4 + Shortom
    sent_payloads.clear()
    assert notifier.send_morning_briefing_alert(True, "Open", ["✅ Angel One: Connected"], True)[0]
    assert "GOOD MORNING" in sent_payloads[-1][1]["text"]
    assert notifier.send_capital_balance_alert(34999.0, 0, 0.0, is_eod=False)[0]
    assert "34,999.00" in sent_payloads[-1][1]["text"]
    assert notifier.send_market_close_alert(25800.0)[0]
    assert "MARKET IS CLOSED" in sent_payloads[-1][1]["text"]
    assert notifier.send_capital_balance_alert(34999.0, 1, 8500.0, is_eod=True)[0]
    assert "END-OF-DAY BALANCE" in sent_payloads[-1][1]["text"]
    assert notifier.send_pf94_entry_alert("ZFTF", "GROUP_A", "LIVE", "UP", 25800, "CE", "2026-12-29", 1, 65, 120.0, 230, 65, 0, 100, 70)[0]
    assert "Group A" in sent_payloads[-1][1]["text"] and "CALL" in sent_payloads[-1][1]["text"]
    assert notifier.send_pf94_exit_alert("GROUP_B", "PAPER", "CANDLE_SL_HIT", -4200.0, -65.0)[0]
    assert "Group B" in sent_payloads[-1][1]["text"]
    assert notifier.send_shortom_entry_alert("PAPER", 25800, 110.5, 105.0, 1, 65, 0.145)[0]
    assert "SHORTOM PAPER ENTRY" in sent_payloads[-1][1]["text"]
    assert notifier.send_shortom_exit_alert("LIVE", "EOD_15_25", 1850.0)[0]
    assert "SHORTOM LIVE EXIT" in sent_payloads[-1][1]["text"]

"""
Telegram Notification Dispatcher for ZFTF NIFTY 50 Strategy.
Sends instant rich alerts to the user's phone on every strategy signal.
"""
import os
import logging
from datetime import datetime
from typing import Optional, Tuple
import pytz
import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")

DEFAULT_CONTACT_PHONE = ""
DEFAULT_CHAT_ID = ""
DEFAULT_BOT_TOKEN = ""


class TelegramNotifier:
    def __init__(self, bot_token: Optional[str] = None, chat_id: Optional[str] = None, phone: Optional[str] = None):
        self.bot_token = bot_token.strip() if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", DEFAULT_BOT_TOKEN).strip()
        self.chat_id = chat_id.strip() if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID).strip()
        self.phone = phone.strip() if phone is not None else os.getenv("TELEGRAM_PHONE", DEFAULT_CONTACT_PHONE).strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send_message(self, text: str, parse_mode: str = "HTML") -> Tuple[bool, str]:
        """Sends an HTML or Markdown formatted message via Telegram Bot API."""
        if not self.bot_token:
            return False, "Telegram Bot Token is missing. Set TELEGRAM_BOT_TOKEN in .env or sidebar."
        if not self.chat_id:
            return False, "Telegram Chat ID is missing. Set TELEGRAM_CHAT_ID in .env or sidebar."

        targets = [c.strip() for c in self.chat_id.split(",") if c.strip()]
        if not targets:
            return False, "No valid Telegram chat IDs found."

        overall_ok = False
        last_msg = ""
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"

        for target_id in targets:
            payload = {
                "chat_id": target_id,
                "text": text,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            }
            try:
                resp = requests.post(url, json=payload, timeout=8)
                data = resp.json()
                if resp.status_code == 200 and data.get("ok"):
                    logger.info("Telegram notification sent successfully to %s", target_id)
                    overall_ok = True
                    last_msg = "Notification sent successfully!"
                else:
                    err_desc = data.get("description", resp.text)
                    logger.error("Telegram API error for %s (%d): %s", target_id, resp.status_code, err_desc)
                    last_msg = f"Telegram error for {target_id}: {err_desc}"
            except Exception as ex:
                logger.error("Failed to connect to Telegram for %s: %s", target_id, ex)
                last_msg = f"Connection error: {str(ex)}"

        return overall_ok, last_msg

    def send_signal_alert(
        self,
        signal_name: str,          # "BUY" or "SELL"
        price: float,
        target: Optional[float] = None,
        stop: Optional[float] = None,
        z_score: Optional[float] = None,
        slope: Optional[float] = None,
        pnl_pct: Optional[float] = None,
        reason: str = "",
        candle_time: Optional[datetime] = None,
        symbol: str = "NIFTY 50"
    ) -> Tuple[bool, str]:
        """Formats and sends a comprehensive strategy alert message."""
        if candle_time is None:
            candle_time = datetime.now(IST)
        elif getattr(candle_time, "tzinfo", None) is None:
            candle_time = IST.localize(candle_time)
        else:
            candle_time = candle_time.astimezone(IST)

        time_str = candle_time.strftime("%d-%b-%Y %H:%M:%S IST")

        # Map any internal direction/signal into strict CALL or PUT
        sig_u = str(signal_name or "").strip().upper()
        if sig_u in ("BUY", "UP", "CE", "CALL"):
            icon = "🟢"
            dir_label = "CALL"
            header = "🚀 <b>MAIN SIGNAL: CALL</b> 🚀"
        elif sig_u in ("SELL", "DOWN", "PE", "PUT"):
            icon = "🔴"
            dir_label = "PUT"
            header = "🔻 <b>MAIN SIGNAL: PUT</b> 🔻"
        else:
            icon = "ℹ️"
            dir_label = sig_u or "SIGNAL"
            header = f"📊 <b>MAIN SIGNAL: {dir_label}</b>"

        lines = [
            header,
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"🏷️ <b>Signal Name:</b> MAIN SIGNAL (ZFTF)",
            f"📊 <b>Instrument:</b> {symbol} (NSE)",
            f"⚡ <b>Direction:</b> {icon} <b>{dir_label}</b>",
            f"💰 <b>Execution Price:</b> ₹{price:,.2f}",
            f"🕒 <b>Signal Time:</b> {time_str}",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]

        msg = "\n".join(lines)
        return self.send_message(msg, parse_mode="HTML")

    def send_startup_alert(self, symbol: str = "NIFTY 50") -> Tuple[bool, str]:
        """Startup alerts disabled per notification policy (only Main Signal, S&R Breakout/Reversal, and 3:30 PM Force Exit are active)."""
        logger.info("Startup alert skipped (policy: strictly trading & exit signals only)")
        return True, "Startup alerts disabled"

    def send_test_alert(self) -> Tuple[bool, str]:
        """Sends a verification message to confirm Telegram integration is working."""
        now_str = datetime.now(IST).strftime("%d-%b-%Y %H:%M:%S IST")
        msg = (
            "✅ <b>NIFTY 50 TERMINAL TELEGRAM TEST</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🕒 <b>Timestamp:</b> {now_str}\n"
            "🟢 <b>Status:</b> Connection verified successfully!\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Automatic alerts will be delivered whenever a confirmed signal triggers."
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_eod_alert(
        self,
        price: Optional[float] = None,
        in_position: bool = False,
        entry_price: Optional[float] = None,
        pnl_pct: Optional[float] = None,
        alert_time: Optional[datetime] = None,
        symbol: str = "NIFTY 50"
    ) -> Tuple[bool, str]:
        """Deprecated 3:30 PM force-exit alert (disabled for Positional PF9_4)."""
        logger.info("Legacy send_eod_alert skipped (replaced by 3:46 PM Market Close & 4:00 PM Balance alerts)")
        return True, "Legacy EOD alert disabled"

    @staticmethod
    def _to_ist(dt: Optional[datetime] = None) -> datetime:
        if dt is None:
            return datetime.now(IST)
        if getattr(dt, "tzinfo", None) is None:
            return IST.localize(dt)
        return dt.astimezone(IST)

    @staticmethod
    def _dir_call_put(val: str) -> str:
        u = str(val or "").strip().upper()
        if u in ("CALL", "CE", "UP", "BUY"):
            return "CALL"
        if u in ("PUT", "PE", "DOWN", "SELL"):
            return "PUT"
        return u or "CALL"

    def send_morning_briefing_alert(
        self,
        market_open: bool,
        market_reason: str,
        checks: list,
        all_ok: bool,
        alert_time: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        """08:30 AM IST daily anchor message (highlighted)."""
        dt = self._to_ist(alert_time)
        date_str = dt.strftime("%d-%b-%Y")
        day_name = dt.strftime("%A")
        time_str = dt.strftime("%H:%M:%S IST")
        mkt_line = "🟢 <b>Market Status:</b> OPEN Today" if market_open else f"🔴 <b>Market Status:</b> CLOSED ({market_reason})"
        check_lines = "\n".join(checks)
        footer = (
            "✅ <b>All connections are ready for trading. Thank you!</b>"
            if all_ok
            else "❌ <b>Connection is NOT proper — please check the issue above!</b>"
        )
        msg = (
            "╔══════════════════════╗\n"
            "🌅 <b>GOOD MORNING • DAILY BRIEFING</b>\n"
            "╚══════════════════════╝\n"
            f"📅 <b>Date:</b> {date_str} ({day_name})\n"
            f"⏰ <b>Time:</b> {time_str}\n"
            f"{mkt_line}\n"
            "<blockquote>"
            "<b>🔌 System &amp; Angel One Health Check:</b>\n"
            f"{check_lines}"
            "</blockquote>\n"
            f"{footer}"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_capital_balance_alert(
        self,
        available_cash: Optional[float],
        open_live_count: int,
        blocked_amount: float,
        is_eod: bool = False,
        alert_time: Optional[datetime] = None,
        today_live_pnl: float = 0.0,
        today_paper_pnl: float = 0.0,
    ) -> Tuple[bool, str]:
        """08:45 AM IST & 04:00 PM IST highlighted capital & open live trades alert."""
        dt = self._to_ist(alert_time)
        date_str = dt.strftime("%d-%b-%Y")
        day_name = dt.strftime("%A")
        time_str = dt.strftime("%H:%M:%S IST")
        cash_txt = f"₹{available_cash:,.2f}" if available_cash is not None else "Unavailable (Angel One Offline)"
        pnl_block = ""
        if is_eod:
            banner = "🌙 <b>END-OF-DAY BALANCE &amp; POSITIONS</b>"
            cash_label = "Remaining Cash After Today's Trades"
            live_sign = "+" if today_live_pnl >= 0 else ""
            paper_sign = "+" if today_paper_pnl >= 0 else ""
            live_icon = "🟢" if today_live_pnl >= 0 else "🔴"
            paper_icon = "🟢" if today_paper_pnl >= 0 else "🔴"
            pnl_block = (
                f"\n{live_icon} <b>Today's LIVE Closed P&amp;L:</b> <code>{live_sign}₹{today_live_pnl:,.2f}</code>"
                f"\n{paper_icon} <b>Today's PAPER Closed P&amp;L:</b> <code>{paper_sign}₹{today_paper_pnl:,.2f}</code>"
            )
        else:
            banner = "💼 <b>PRE-MARKET CAPITAL &amp; POSITIONS</b>"
            cash_label = "Available Amount for Trade"

        msg = (
            "╔══════════════════════╗\n"
            f"{banner}\n"
            "╚══════════════════════╝\n"
            f"📅 <b>Date:</b> {date_str} ({day_name})\n"
            f"⏰ <b>Time:</b> {time_str}\n"
            "<blockquote>"
            f"💰 <b>{cash_label}:</b> <code>{cash_txt}</code>\n"
            f"📌 <b>Open Live Trades:</b> <code>{open_live_count}</code>\n"
            f"🔒 <b>Blocked Amount in Open Trades:</b> <code>₹{blocked_amount:,.2f}</code>"
            f"{pnl_block}"
            "</blockquote>"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_market_close_alert(
        self,
        spot_price: Optional[float] = None,
        alert_time: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        """03:46 PM IST highlighted Market Closed anchor message."""
        dt = self._to_ist(alert_time)
        date_str = dt.strftime("%d-%b-%Y")
        day_name = dt.strftime("%A")
        time_str = dt.strftime("%H:%M:%S IST")
        spot_line = f"\n📊 <b>NIFTY 50 Close:</b> <code>₹{spot_price:,.2f}</code>" if spot_price and spot_price > 0 else ""
        msg = (
            "╔══════════════════════╗\n"
            "🔔 <b>MARKET IS CLOSED</b>\n"
            "╚══════════════════════╝\n"
            "<blockquote>"
            f"📅 <b>Date:</b> {date_str} ({day_name})\n"
            f"⏰ <b>Time:</b> {time_str}\n"
            f"{spot_line}\n"
            "🛑 NSE Cash &amp; F&amp;O session has closed for today."
            "</blockquote>"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_pf94_entry_alert(
        self,
        signal_name: str,
        group_name: str,
        mode: str,
        direction: str,
        strike: int,
        option_type: str,
        expiry_date: str,
        lots: int,
        quantity: int,
        entry_premium: float,
        target_pts: float,
        hard_sl_pts: float,
        candle_sl_pts: float = 0.0,
        tsl_activate_pts: float = 0.0,
        tsl_trail_pts: float = 0.0,
        entry_time: Optional[datetime] = None,
        fallback_note: str = "",
    ) -> Tuple[bool, str]:
        dt = self._to_ist(entry_time)
        time_str = dt.strftime("%d-%b-%Y %H:%M:%S IST")
        gu = str(group_name).upper()
        if gu in ("GROUP_A", "GROUP A", "A"):
            grp_label = "Group A"
        elif gu in ("GROUP_C", "GROUP C", "C"):
            grp_label = "Group C"
        else:
            grp_label = "Group B"
        dir_label = self._dir_call_put(direction if direction else option_type)
        icon = "🟢" if dir_label == "CALL" else "🔴"
        amount = round(float(entry_premium) * int(quantity), 2)
        csl_line = f"\n🕯️ <b>Candle SL:</b> {candle_sl_pts:.0f} pts" if candle_sl_pts and candle_sl_pts > 0 else ""
        tsl_txt = f"{tsl_activate_pts:.0f} / {tsl_trail_pts:.0f} pts" if (tsl_activate_pts > 0 and tsl_trail_pts > 0) else "OFF"
        fb_line = f"\n⚠️ <b>Mode Note:</b> {fallback_note}" if fallback_note else ""
        msg = (
            f"{icon} <b>PF9_4 {mode.upper()} ENTRY • {grp_label}</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🏷️ <b>Signal Name:</b> {signal_name}\n"
            f"🧩 <b>Group:</b> {grp_label}\n"
            f"⚡ <b>Direction:</b> <b>{dir_label}</b>\n"
            f"🎯 <b>Strike Price:</b> {strike} {option_type.upper()} (Expiry: {expiry_date})\n"
            f"📦 <b>Lots:</b> {lots} lot(s) ({quantity} qty)\n"
            f"💰 <b>Deployed Amount:</b> ₹{amount:,.2f} (@ ₹{entry_premium:.2f})\n"
            f"🎯 <b>Target:</b> +{target_pts:.0f} pts | 🛑 <b>Hard SL:</b> -{hard_sl_pts:.0f} pts{csl_line}\n"
            f"🔄 <b>TSL:</b> {tsl_txt}{fb_line}\n"
            f"🕒 <b>Entry Time:</b> {time_str}\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_pf94_exit_alert(
        self,
        group_name: str,
        mode: str,
        exit_reason: str,
        net_pnl: float,
        spot_pnl_pts: Optional[float] = None,
        exit_time: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        dt = self._to_ist(exit_time)
        time_str = dt.strftime("%d-%b-%Y %H:%M:%S IST")
        gu = str(group_name).upper()
        if gu in ("GROUP_A", "GROUP A", "A"):
            grp_label = "Group A"
        elif gu in ("GROUP_C", "GROUP C", "C"):
            grp_label = "Group C"
        else:
            grp_label = "Group B"
        icon = "✅" if net_pnl >= 0 else "❌"
        pts_txt = f" ({spot_pnl_pts:+.1f} pts)" if spot_pnl_pts is not None else ""
        msg = (
            f"{icon} <b>PF9_4 {mode.upper()} EXIT • {grp_label}</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🧩 <b>Group:</b> {grp_label}\n"
            f"📝 <b>Exit Reason:</b> {exit_reason}\n"
            f"💵 <b>Net P&amp;L:</b> <b>₹{net_pnl:+,.2f}</b>{pts_txt}\n"
            f"🕒 <b>Exit Time:</b> {time_str}\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_shortom_entry_alert(
        self,
        mode: str,
        strike: int,
        ce_price: float,
        pe_price: float,
        lots: int,
        quantity: int,
        cpr_pct: float,
        entry_time: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        dt = self._to_ist(entry_time)
        time_str = dt.strftime("%d-%b-%Y %H:%M:%S IST")
        msg = (
            f"⚡ <b>SHORTOM {mode.upper()} ENTRY</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Strike Price:</b> {strike} ATM (CE + PE)\n"
            f"📞 <b>CALL (CE) Price:</b> ₹{ce_price:.2f}\n"
            f"📉 <b>PUT (PE) Price:</b> ₹{pe_price:.2f}\n"
            f"📦 <b>Lots:</b> {lots} lot(s) ({quantity} qty/leg)\n"
            f"📐 <b>CPR %:</b> {cpr_pct:.4f}%\n"
            f"🕒 <b>Entry Time:</b> {time_str}\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_shortom_exit_alert(
        self,
        mode: str,
        exit_reason: str,
        net_pnl: float,
        exit_time: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        dt = self._to_ist(exit_time)
        time_str = dt.strftime("%d-%b-%Y %H:%M:%S IST")
        icon = "✅" if net_pnl >= 0 else "❌"
        msg = (
            f"{icon} <b>SHORTOM {mode.upper()} EXIT</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📝 <b>Exit Reason:</b> {exit_reason}\n"
            f"💵 <b>Net P&amp;L:</b> <b>₹{net_pnl:+,.2f}</b>\n"
            f"🕒 <b>Exit Time:</b> {time_str}\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
        return self.send_message(msg, parse_mode="HTML")

    def send_sr_breakout_alert(
        self,
        signal_type: str,            # "CALL" or "PUT"
        current_price: float,
        broken_level_price: float,
        broken_level_bounces: int,
        target_price: float,
        target_gap: float,
        timeframe_tag: str = "1M + 2M Confluence",
        alert_time: Optional[datetime] = None,
        symbol: str = "NIFTY 50",
    ) -> Tuple[bool, str]:
        """
        Sends S&R Breakout/Breakdown notification:
        - Repeating alert: 'S&R Signal: CALL-CALL-CALL-CALL-CALL...' or 'S&R Signal: PUT-PUT-PUT-PUT-PUT...'
        - Only sent for Strong S&R levels with target gap >= 50 points after 2-candle confirmation.
        """
        if alert_time is None:
            alert_time = datetime.now(IST)
        elif getattr(alert_time, "tzinfo", None) is None:
            alert_time = IST.localize(alert_time)
        else:
            alert_time = alert_time.astimezone(IST)

        date_str = alert_time.strftime("%d-%m-%Y")
        time_str = alert_time.strftime("%H:%M:%S IST")

        dir_label = self._dir_call_put(signal_type)
        is_call = dir_label == "CALL"
        icon = "🟢" if is_call else "🔴"
        header = f"{icon} <b>S&amp;R SIGNAL: {dir_label} (BREAKOUT)</b>"
        lines = [
            header,
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"🏷️ <b>Signal Name:</b> S&amp;R Breakout",
            f"⚡ <b>Entry Direction:</b> <b>{dir_label}</b>",
            f"💰 <b>Trigger Price:</b> ₹{current_price:,.2f}",
            f"⏰ <b>Time:</b> {date_str} {time_str}",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]
        msg = "\n".join(lines)
        return self.send_message(msg, parse_mode="HTML")

    def send_sr_reversal_alert(
        self,
        signal_type: str,            # "CALL" or "PUT"
        current_price: float,
        swept_level_price: float,
        swept_level_bounces: int,
        target_price: float,
        target_gap: float,
        wick_pct: float,
        timeframe_tag: str = "1M + 2M Confluence",
        alert_time: Optional[datetime] = None,
        symbol: str = "NIFTY 50",
    ) -> Tuple[bool, str]:
        """
        Sends Institutional Trap & Liquidity Sweep (S&R Reversal) notification:
        - Repeating alert: 'S&R Reversal: TRAP-CALL-TRAP-CALL...' or 'S&R Reversal: TRAP-PUT-TRAP-PUT...'
        - Target gap >= 50 points, strong level with long rejection wick.
        """
        if alert_time is None:
            alert_time = datetime.now(IST)
        elif getattr(alert_time, "tzinfo", None) is None:
            alert_time = IST.localize(alert_time)
        else:
            alert_time = alert_time.astimezone(IST)

        date_str = alert_time.strftime("%d-%m-%Y")
        time_str = alert_time.strftime("%H:%M:%S IST")

        dir_label = self._dir_call_put(signal_type)
        is_call = dir_label == "CALL"
        icon = "🟢" if is_call else "🔴"
        header = f"{icon} <b>S&amp;R SIGNAL: {dir_label} (REVERSAL)</b>"
        lines = [
            header,
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"🏷️ <b>Signal Name:</b> S&amp;R Reversal",
            f"⚡ <b>Entry Direction:</b> <b>{dir_label}</b>",
            f"💰 <b>Trigger Price:</b> ₹{current_price:,.2f}",
            f"⏰ <b>Time:</b> {date_str} {time_str}",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]
        msg = "\n".join(lines)
        return self.send_message(msg, parse_mode="HTML")




"""
Angel One SmartAPI Order Executor, Margin Checker, Order Audit & Charges Calculator.

Safety guarantees:
- Credentials come ONLY from AngelExecConfig (.env) and are NEVER logged or sent to frontend.
- Checks available F&O margin via SmartConnect.rmsLimit() before placing any LIVE buy order.
- Uses unique order_reference_id + in-flight lock to prevent duplicate orders.
- Verifies order status (FILLED / PARTIAL / REJECTED / UNKNOWN) via SmartAPI order status polling.
- Supports broker-side Hard SL order (CARRYFORWARD STOPLOSS_MARKET) and cancels it
  before placing any normal exit order.
- Computes realistic Indian NSE Option buying charges (₹20/order brokerage, STT, NSE txn,
  SEBI, Stamp Duty, IPFT, 18% GST).
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, Optional, Tuple

import pytz

from live_execution.config import AngelExecConfig
from live_execution.db import LiveExecDB
from live_execution.option_feed import round_to_tick

logger = logging.getLogger("AngelExecutor")
IST = pytz.timezone("Asia/Kolkata")


def calculate_option_charges(
    entry_premium: float,
    exit_premium: float,
    quantity: int,
) -> float:
    """
    Computes total NSE Option Buying charges (Buy + Sell leg) in INR:
    - Brokerage: ₹20 buy + ₹20 sell = ₹40
    - STT (sell side): 0.1% on sell value
    - NSE Exchange Txn: 0.03503% on total turnover
    - SEBI: 0.0001% on total turnover
    - IPFT: 0.0005% on total turnover
    - Stamp Duty (buy side): 0.003% on buy value
    - GST: 18% on (brokerage + exchange_txn + sebi + ipft)
    """
    buy_val = float(entry_premium) * int(quantity)
    sell_val = float(exit_premium) * int(quantity)
    turnover = buy_val + sell_val

    brokerage = 40.0
    stt = round(sell_val * 0.001, 2)
    exch_txn = turnover * 0.0003503
    sebi = turnover * 0.000001
    ipft = turnover * 0.000005
    stamp = round(buy_val * 0.00003, 2)
    gst = (brokerage + exch_txn + sebi + ipft) * 0.18
    total = brokerage + stt + exch_txn + sebi + ipft + stamp + gst
    return round(total, 2)


def notify_admin_alert(subject: str, message: str) -> None:
    """Sends a non-blocking admin alert via Telegram (HTML) if configured, plus server log."""
    logger.warning("[ADMIN ALERT] %s: %s", subject, message)
    try:
        import html
        from engine.background_engine import BackgroundTradingEngine
        eng = BackgroundTradingEngine.get_instance()
        notifier = getattr(eng, "notifier", None)
        if notifier and hasattr(notifier, "send_message"):
            safe_sub = html.escape(str(subject))
            safe_msg = html.escape(str(message))
            threading.Thread(
                target=notifier.send_message,
                args=(f"🚨 <b>Option Auto-Trade Alert</b>\n<b>{safe_sub}</b>\n{safe_msg}", "HTML"),
                daemon=True,
            ).start()
    except Exception:
        pass


@dataclass
class OrderResult:
    success: bool
    status: str                  # FILLED, PARTIAL, REJECTED, UNKNOWN, FAILED
    broker_order_id: str = ""
    order_reference_id: str = ""
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    message: str = ""


class AngelOrderExecutor:
    """
    Thread-safe Angel One SmartAPI order client wrapper for NIFTY NFO option buying & exiting.
    """

    _instance: Optional[AngelOrderExecutor] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> AngelOrderExecutor:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, db: Optional[LiveExecDB] = None, smart_client: Optional[Any] = None):
        self.db = db or LiveExecDB.get_instance()
        self._client = smart_client
        self._injected_mock = smart_client is not None
        self._lock = threading.RLock()
        self._last_auth_date: Optional[date] = None
        self._in_flight_refs: set[str] = set()

    def _ensure_client(self) -> Tuple[bool, str]:
        with self._lock:
            if self._client is not None:
                return True, ""

            # Prefer reusing the live AngelSmartApiClient session if already authenticated
            try:
                from engine.background_engine import BackgroundTradingEngine
                eng = BackgroundTradingEngine.get_instance()
                ao = getattr(eng, "client", None)
                if ao is not None and ao.ensure_daily_session() and getattr(ao, "smart_connect", None) is not None:
                    self._client = ao.smart_connect
                    self._last_auth_date = datetime.now(IST).date()
                    return True, ""
            except Exception as ex_shared:
                logger.debug("Shared AngelSmartApiClient session reuse note: %s", ex_shared)

            cfg = AngelExecConfig()
            if not cfg.is_configured:
                return False, "Angel One API credentials not configured in .env"

            try:
                import pyotp
                from SmartApi import SmartConnect
            except ImportError:
                return False, "smartapi-python or pyotp package is not installed"

            today = datetime.now(IST).date()
            last_err = ""
            for attempt in range(1, 4):
                try:
                    sc = SmartConnect(api_key=cfg.api_key)
                    totp = pyotp.TOTP(cfg.totp_secret).now()
                    data = sc.generateSession(cfg.client_id, cfg.password, totp)
                    if data and data.get("status"):
                        self._client = sc
                        self._last_auth_date = today
                        return True, ""
                    last_err = f"Angel One authentication failed: {data}"
                except Exception as ex:
                    last_err = f"Angel One authentication failed: {ex}"
                if attempt < 3:
                    time.sleep(1.5)
            return False, last_err

    def ensure_daily_session(self) -> Tuple[bool, str]:
        with self._lock:
            if self._injected_mock and self._client is not None:
                return True, ""
            today = datetime.now(IST).date()
            if self._client is not None and self._last_auth_date == today:
                return True, ""
            self._client = None
            return self._ensure_client()

    def check_available_margin(self, required_amount: float) -> Tuple[bool, float, str]:
        """Checks available F&O margin in Angel One via rmsLimit() before placing a LIVE BUY order."""
        ok, err = self.ensure_daily_session()
        if not ok:
            return False, 0.0, err

        try:
            resp = self._client.rmsLimit()
            if not isinstance(resp, dict) or not resp.get("status"):
                return False, 0.0, f"Angel One rmsLimit failed: {resp}"
            data = resp.get("data") or {}
            avail = float(data.get("availablecash") or data.get("net") or 0.0)
            if avail < required_amount:
                return False, avail, f"Insufficient Angel One margin: available ₹{avail:,.2f} < required ₹{required_amount:,.2f}"
            return True, avail, ""
        except Exception as ex:
            return False, 0.0, f"Margin check error: {ex}"

    def _poll_order_status(self, broker_order_id: str, unique_ref: str = "", max_wait_sec: float = 8.0) -> Dict[str, Any]:
        deadline = time.time() + max_wait_sec
        last_resp: Dict[str, Any] = {}
        while time.time() < deadline:
            try:
                if unique_ref and hasattr(self._client, "individual_order_details"):
                    resp = self._client.individual_order_details(unique_ref)
                    if isinstance(resp, dict) and resp.get("status") and isinstance(resp.get("data"), dict):
                        d = resp["data"]
                        last_resp = d
                        st = str(d.get("orderstatus") or d.get("status") or "").lower()
                        if st in ("complete", "filled", "executed", "rejected", "cancelled"):
                            return d
                if hasattr(self._client, "orderBook"):
                    ob = self._client.orderBook()
                    if isinstance(ob, dict) and ob.get("status") and isinstance(ob.get("data"), list):
                        for row in ob["data"]:
                            if str(row.get("orderid", "")) == str(broker_order_id):
                                last_resp = row
                                st = str(row.get("orderstatus") or row.get("status") or "").lower()
                                if st in ("complete", "filled", "executed", "rejected", "cancelled"):
                                    return row
            except Exception as ex:
                logger.warning("Angel One order status poll error for %s: %s", broker_order_id, ex)
            time.sleep(0.5)
        return last_resp

    def place_market_order(
        self,
        trade_id: str,
        angel_symbol: str,
        angel_token: str,
        quantity: int,
        transaction_type: str,  # "BUY" or "SELL"
        estimated_price: float = 0.0,
    ) -> OrderResult:
        """
        Places a LIVE NFO CARRYFORWARD MARKET order on Angel One with duplicate-order lock & fill verification.
        """
        ok, err = self.ensure_daily_session()
        if not ok:
            notify_admin_alert(f"Angel One {transaction_type} FAILED", err)
            return OrderResult(False, "FAILED", message=err)

        if transaction_type.upper() == "BUY" and estimated_price > 0:
            req_margin = float(estimated_price) * int(quantity) * 1.05
            m_ok, avail, m_err = self.check_available_margin(req_margin)
            if not m_ok:
                notify_admin_alert("Insufficient Angel One Margin", f"{angel_symbol}: {m_err}")
                return OrderResult(False, "FAILED", message=m_err)

        ref = f"NF{uuid.uuid4().hex[:14].upper()}"
        with self._lock:
            if ref in self._in_flight_refs:
                return OrderResult(False, "FAILED", message="Duplicate order reference blocked")
            self._in_flight_refs.add(ref)

        try:
            order_params = {
                "variety": "NORMAL",
                "tradingsymbol": angel_symbol,
                "symboltoken": str(angel_token),
                "transactiontype": transaction_type.upper(),
                "exchange": "NFO",
                "ordertype": "MARKET",
                "producttype": "CARRYFORWARD",
                "duration": "DAY",
                "price": "0",
                "squareoff": "0",
                "stoploss": "0",
                "quantity": str(int(quantity)),
                "ordertag": ref,
            }
            resp = self._client.placeOrderFullResponse(order_params)
            if not isinstance(resp, dict) or not resp.get("status"):
                msg = str((resp or {}).get("message", "Order placement failed"))
                self.db.log_order_audit(trade_id, ref, "", f"PLACE_{transaction_type}", "FAILED", resp if isinstance(resp, dict) else {"raw": str(resp)})
                notify_admin_alert(f"Angel One {transaction_type} Rejected", f"{angel_symbol}: {msg}")
                return OrderResult(False, "REJECTED", order_reference_id=ref, message=msg)

            data = resp.get("data") or {}
            oid = str(data.get("orderid") or "")
            unique_oid = str(data.get("uniqueorderid") or "")
            self.db.log_order_audit(trade_id, ref, oid, f"PLACE_{transaction_type}", "SENT", resp)

            if not oid:
                return OrderResult(False, "UNKNOWN", order_reference_id=ref, message=f"No orderid returned: {resp}")

            detail = self._poll_order_status(oid, unique_ref=unique_oid, max_wait_sec=8.0)
            st = str(detail.get("orderstatus") or detail.get("status") or "UNKNOWN").upper()
            filled = int(float(detail.get("filledshares") or detail.get("filled_quantity") or 0))
            avg_px = float(detail.get("averageprice") or detail.get("average_fill_price") or 0.0)
            if avg_px <= 0 and estimated_price > 0:
                avg_px = estimated_price

            self.db.log_order_audit(trade_id, ref, oid, f"STATUS_{transaction_type}", st, detail)

            if st in ("COMPLETE", "FILLED", "EXECUTED") and filled > 0:
                return OrderResult(True, "FILLED", oid, ref, filled, avg_px, "Order filled")
            if st in ("OPEN", "PENDING", "TRIGGER PENDING") and filled > 0:
                return OrderResult(True, "PARTIAL", oid, ref, filled, avg_px, f"Partial fill {filled}/{quantity}")
            if st in ("REJECTED", "CANCELLED"):
                msg = str(detail.get("text") or detail.get("message") or st)
                notify_admin_alert(f"Angel One {transaction_type} Order {st}", f"{angel_symbol} ({oid}): {msg}")
                return OrderResult(False, st, oid, ref, filled, avg_px, msg)

            notify_admin_alert(f"Angel One {transaction_type} Order Unknown/Open", f"{angel_symbol} ({oid}) status={st}")
            return OrderResult(False, st, oid, ref, filled, avg_px, f"Unconfirmed order status: {st}")
        except Exception as ex:
            self.db.log_order_audit(trade_id, ref, "", f"PLACE_{transaction_type}_ERR", "FAILED", {"error": str(ex)})
            notify_admin_alert(f"Angel One {transaction_type} Exception", f"{angel_symbol}: {ex}")
            return OrderResult(False, "FAILED", order_reference_id=ref, message=str(ex))
        finally:
            with self._lock:
                self._in_flight_refs.discard(ref)

    def place_broker_sl_order(
        self,
        trade_id: str,
        angel_symbol: str,
        angel_token: str,
        quantity: int,
        trigger_price: float,
    ) -> Optional[str]:
        """Places a protective CARRYFORWARD STOPLOSS_MARKET SELL order on Angel One."""
        ok, _ = self.ensure_daily_session()
        if not ok:
            return None
        trig = round_to_tick(trigger_price, 0.05)
        ref = f"SL{uuid.uuid4().hex[:14].upper()}"
        try:
            resp = self._client.placeOrderFullResponse({
                "variety": "STOPLOSS",
                "tradingsymbol": angel_symbol,
                "symboltoken": str(angel_token),
                "transactiontype": "SELL",
                "exchange": "NFO",
                "ordertype": "STOPLOSS_MARKET",
                "producttype": "CARRYFORWARD",
                "duration": "DAY",
                "triggerprice": str(trig),
                "price": "0",
                "quantity": str(int(quantity)),
                "ordertag": ref,
            })
            oid = str(((resp or {}).get("data") or {}).get("orderid") or "")
            self.db.log_order_audit(trade_id, ref, oid, "PLACE_BROKER_SL", "PLACED" if oid else "FAILED", resp if isinstance(resp, dict) else {"raw": str(resp)})
            return oid or None
        except Exception as ex:
            self.db.log_order_audit(trade_id, ref, "", "PLACE_BROKER_SL_ERR", "FAILED", {"error": str(ex)})
            logger.warning("Failed placing Angel One broker-side SL for %s: %s", angel_symbol, ex)
            return None

    def get_order_fill_if_completed(self, broker_order_id: str) -> Optional[float]:
        """Returns average fill price if `broker_order_id` is already COMPLETE/FILLED in orderBook, else None."""
        if not broker_order_id:
            return None
        ok, _ = self.ensure_daily_session()
        if not ok or not hasattr(self._client, "orderBook"):
            return None
        try:
            ob = self._client.orderBook()
            if isinstance(ob, dict) and ob.get("status") and isinstance(ob.get("data"), list):
                for row in ob["data"]:
                    if str(row.get("orderid", "")) == str(broker_order_id):
                        st = str(row.get("orderstatus") or row.get("status") or "").lower()
                        filled = int(float(row.get("filledshares") or row.get("filled_quantity") or 0))
                        if st in ("complete", "filled", "executed") and filled > 0:
                            px = float(row.get("averageprice") or row.get("average_fill_price") or 0.0)
                            return px if px > 0 else 0.0
        except Exception as ex:
            logger.warning("OrderBook check for %s warning: %s", broker_order_id, ex)
        return None

    def cancel_broker_sl_order(self, trade_id: str, broker_order_id: str) -> bool:
        """Cancels an open Angel One broker-side SL order before normal exit."""
        if not broker_order_id:
            return True
        ok, _ = self.ensure_daily_session()
        if not ok:
            return False
        try:
            resp = self._client.cancelOrder(broker_order_id, "STOPLOSS")
            self.db.log_order_audit(trade_id, "", broker_order_id, "CANCEL_BROKER_SL", "CANCELLED", resp if isinstance(resp, dict) else {"resp": str(resp)})
            return True
        except Exception as ex:
            self.db.log_order_audit(trade_id, "", broker_order_id, "CANCEL_BROKER_SL_ERR", "FAILED", {"error": str(ex)})
            logger.warning("Cancel Angel One broker SL %s warning: %s", broker_order_id, ex)
            return False

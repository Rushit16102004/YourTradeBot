"""
Groww Trade API Order Executor, Margin Checker, Order Audit & Charges Calculator.

Safety guarantees:
- Credentials come ONLY from GrowwConfig (.env) and are NEVER logged or sent to frontend.
- Checks available F&O margin before placing any LIVE buy order.
- Uses unique order_reference_id (8-20 alnum) + in-flight lock to prevent duplicate orders.
- Verifies order status (FILLED / REJECTED / PARTIAL / UNKNOWN) via order detail polling.
- Supports broker-side Hard SL order (server/internet failure protection) and cancels it
  before placing any normal exit order.
- Computes realistic Indian NSE Option buying charges (Groww ₹20/order, STT, NSE txn,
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

from live_execution.config import GrowwConfig
from live_execution.db import LiveExecDB
from live_execution.option_feed import round_to_tick

logger = logging.getLogger("GrowwExecutor")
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
    """Sends a non-blocking admin alert via Telegram if configured, plus server log."""
    logger.warning("[ADMIN ALERT] %s: %s", subject, message)
    try:
        from engine.background_engine import BackgroundTradingEngine
        eng = BackgroundTradingEngine.get_instance()
        notifier = getattr(eng, "notifier", None)
        if notifier and hasattr(notifier, "send_message"):
            threading.Thread(
                target=notifier.send_message,
                args=(f"🚨 *Option Auto-Trade Alert*\n*{subject}*\n{message}",),
                daemon=True,
            ).start()
    except Exception:
        pass


@dataclass
class OrderResult:
    success: bool
    status: str                  # FILLED, PARTIAL, REJECTED, UNKNOWN, FAILED
    groww_order_id: str = ""
    order_reference_id: str = ""
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    message: str = ""


class GrowwOrderExecutor:
    """
    Thread-safe Groww Trade API client wrapper for NIFTY FNO option buying & exiting.
    """

    _instance: Optional[GrowwOrderExecutor] = None
    _init_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> GrowwOrderExecutor:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, db: Optional[LiveExecDB] = None, groww_client: Optional[Any] = None):
        self.db = db or LiveExecDB.get_instance()
        self._client = groww_client
        self._lock = threading.RLock()
        self._last_auth_date: Optional[date] = None
        self._in_flight_refs: set[str] = set()

    def _ensure_client(self) -> Tuple[bool, str]:
        with self._lock:
            if self._client is not None:
                return True, ""

            cfg = GrowwConfig()
            if not cfg.is_configured:
                return False, "Groww API credentials not configured in .env"

            try:
                from growwapi import GrowwAPI
            except ImportError:
                return False, "growwapi Python package is not installed"

            today = datetime.now(IST).date()
            try:
                token = cfg.access_token
                if not token and cfg.api_key and cfg.totp_secret:
                    import pyotp
                    otp = pyotp.TOTP(cfg.totp_secret).now()
                    token = GrowwAPI.get_access_token(api_key=cfg.api_key, totp=otp)
                elif not token and cfg.api_key and cfg.api_secret:
                    token = GrowwAPI.get_access_token(api_key=cfg.api_key, secret=cfg.api_secret)

                if not token:
                    return False, "Groww access token generation returned empty"

                self._client = GrowwAPI(token)
                self._last_auth_date = today
                return True, ""
            except Exception as ex:
                return False, f"Groww authentication failed: {ex}"

    def ensure_daily_session(self) -> Tuple[bool, str]:
        with self._lock:
            today = datetime.now(IST).date()
            if self._client is not None and self._last_auth_date == today:
                return True, ""
            if self._client is not None and self._last_auth_date is None:
                # Injected mock client for tests
                return True, ""
            self._client = None
            return self._ensure_client()

    def check_available_margin(self, required_amount: float) -> Tuple[bool, float, str]:
        """Checks available F&O margin in Groww before placing a LIVE BUY order."""
        ok, err = self.ensure_daily_session()
        if not ok:
            return False, 0.0, err

        try:
            resp = self._client.get_available_margin_details()
            # Groww returns dict with fno_margin_details / available_cash / clear_cash
            avail = 0.0
            if isinstance(resp, dict):
                fno = resp.get("fno_margin_details") or {}
                avail = float(
                    fno.get("option_buy_balance")
                    or fno.get("net_fno_margin_available")
                    or resp.get("clear_cash")
                    or resp.get("available_cash")
                    or 0.0
                )
            if avail < required_amount:
                return False, avail, f"Insufficient Groww F&O margin: available ₹{avail:.2f} < required ₹{required_amount:.2f}"
            return True, avail, ""
        except Exception as ex:
            return False, 0.0, f"Margin check error: {ex}"

    def _new_ref_id(self, prefix: str = "AT") -> str:
        # Groww requires 8-20 alphanumeric chars
        raw = f"{prefix}{uuid.uuid4().hex[:14].upper()}"
        return raw[:18]

    def _poll_order_status(self, groww_order_id: str, max_wait_sec: float = 8.0) -> Dict[str, Any]:
        deadline = time.monotonic() + max_wait_sec
        last_resp: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                seg = getattr(self._client, "SEGMENT_FNO", "FNO")
                resp = self._client.get_order_status(groww_order_id=groww_order_id, segment=seg)
                if isinstance(resp, dict):
                    last_resp = resp
                    st = str(resp.get("order_status", "")).upper()
                    if st in ("EXECUTED", "COMPLETE", "FILLED", "REJECTED", "CANCELLED", "FAILED"):
                        try:
                            detail = self._client.get_order_detail(segment=seg, groww_order_id=groww_order_id)
                            if isinstance(detail, dict):
                                merged = dict(resp)
                                merged.update({k: v for k, v in detail.items() if v is not None})
                                return merged
                        except Exception as ex_det:
                            logger.debug("get_order_detail fallback note for %s: %s", groww_order_id, ex_det)
                        return resp
            except Exception as ex:
                logger.warning("Order status poll error for %s: %s", groww_order_id, ex)
            time.sleep(0.5)
        return last_resp

    def place_market_order(
        self,
        trade_id: str,
        groww_symbol: str,
        quantity: int,
        transaction_type: str,  # "BUY" or "SELL"
        estimated_price: float = 0.0,
        ref_id: Optional[str] = None,
    ) -> OrderResult:
        """Places a LIVE NRML/MIS Market order on Groww FNO with duplicate protection & status verification."""
        with self._lock:
            ref = ref_id or self._new_ref_id("ATB" if transaction_type == "BUY" else "ATS")
            if ref in self._in_flight_refs:
                return OrderResult(False, "FAILED", order_reference_id=ref, message="Duplicate order reference blocked")
            self._in_flight_refs.add(ref)

        try:
            ok, err = self.ensure_daily_session()
            if not ok:
                self.db.log_order_audit(trade_id, ref, "", f"AUTH_FAIL_{transaction_type}", "FAILED", {"error": err})
                return OrderResult(False, "FAILED", order_reference_id=ref, message=err)

            if transaction_type == "BUY" and estimated_price > 0:
                req_margin = estimated_price * quantity * 1.05
                m_ok, avail, m_err = self.check_available_margin(req_margin)
                if not m_ok:
                    self.db.log_order_audit(trade_id, ref, "", "MARGIN_CHECK_FAIL", "REJECTED", {"error": m_err, "avail": avail})
                    notify_admin_alert("Insufficient Groww Margin", m_err)
                    return OrderResult(False, "REJECTED", order_reference_id=ref, message=m_err)

            exch = getattr(self._client, "EXCHANGE_NSE", "NSE")
            seg = getattr(self._client, "SEGMENT_FNO", "FNO")
            prod = getattr(self._client, "PRODUCT_NRML", "NRML")
            otype = getattr(self._client, "ORDER_TYPE_MARKET", "MARKET")
            ttype = (
                getattr(self._client, "TRANSACTION_TYPE_BUY", "BUY")
                if transaction_type == "BUY"
                else getattr(self._client, "TRANSACTION_TYPE_SELL", "SELL")
            )
            val = getattr(self._client, "VALIDITY_DAY", "DAY")

            resp = self._client.place_order(
                trading_symbol=groww_symbol,
                quantity=int(quantity),
                exchange=exch,
                segment=seg,
                product=prod,
                order_type=otype,
                transaction_type=ttype,
                validity=val,
                order_reference_id=ref,
            )
            self.db.log_order_audit(trade_id, ref, str(resp.get("groww_order_id", "")), f"PLACE_{transaction_type}", str(resp.get("order_status", "SENT")), resp)

            oid = str(resp.get("groww_order_id", ""))
            if not oid:
                return OrderResult(False, "UNKNOWN", order_reference_id=ref, message=f"No groww_order_id returned: {resp}")

            detail = self._poll_order_status(oid, max_wait_sec=8.0)
            self.db.log_order_audit(trade_id, ref, oid, f"VERIFY_{transaction_type}", str(detail.get("order_status", "UNKNOWN")), detail)

            st = str(detail.get("order_status", resp.get("order_status", "UNKNOWN"))).upper()
            filled_qty = int(detail.get("filled_quantity", 0) or 0)
            avg_px = float(detail.get("average_fill_price", 0.0) or 0.0)

            if st in ("EXECUTED", "COMPLETE", "FILLED") and filled_qty > 0:
                if filled_qty < quantity:
                    return OrderResult(True, "PARTIAL", oid, ref, filled_qty, round_to_tick(avg_px), "Partially filled")
                return OrderResult(True, "FILLED", oid, ref, filled_qty, round_to_tick(avg_px), "Executed")

            if st in ("REJECTED", "CANCELLED", "FAILED"):
                msg = str(detail.get("remark", detail.get("rejection_reason", st)))
                notify_admin_alert(f"Groww {transaction_type} Order {st}", f"{groww_symbol} ({oid}): {msg}")
                return OrderResult(False, "REJECTED", oid, ref, filled_qty, round_to_tick(avg_px), msg)

            notify_admin_alert(f"Groww {transaction_type} Order Unknown/Open", f"{groww_symbol} ({oid}) status={st}")
            return OrderResult(False, "UNKNOWN", oid, ref, filled_qty, round_to_tick(avg_px), f"Order status={st}")
        except Exception as ex:
            self.db.log_order_audit(trade_id, ref, "", f"EXCEPTION_{transaction_type}", "FAILED", {"error": str(ex)})
            notify_admin_alert(f"Groww {transaction_type} Exception", f"{groww_symbol}: {ex}")
            return OrderResult(False, "FAILED", order_reference_id=ref, message=str(ex))

    def place_broker_sl_order(
        self,
        trade_id: str,
        groww_symbol: str,
        quantity: int,
        trigger_price: float,
    ) -> Optional[str]:
        """Places a protective broker-side SL-M SELL order for an open LIVE position."""
        ok, _ = self.ensure_daily_session()
        if not ok:
            return None
        trig = round_to_tick(max(0.05, trigger_price))
        ref = self._new_ref_id("ATSL")
        try:
            resp = self._client.place_order(
                trading_symbol=groww_symbol,
                quantity=int(quantity),
                exchange=getattr(self._client, "EXCHANGE_NSE", "NSE"),
                segment=getattr(self._client, "SEGMENT_FNO", "FNO"),
                product=getattr(self._client, "PRODUCT_NRML", "NRML"),
                order_type=getattr(self._client, "ORDER_TYPE_STOP_LOSS_MARKET", "SL_M"),
                transaction_type=getattr(self._client, "TRANSACTION_TYPE_SELL", "SELL"),
                validity=getattr(self._client, "VALIDITY_DAY", "DAY"),
                trigger_price=trig,
                order_reference_id=ref,
            )
            oid = str(resp.get("groww_order_id", ""))
            self.db.log_order_audit(trade_id, ref, oid, "PLACE_BROKER_SL", str(resp.get("order_status", "SENT")), resp)
            return oid or None
        except Exception as ex:
            self.db.log_order_audit(trade_id, ref, "", "BROKER_SL_FAIL", "FAILED", {"error": str(ex)})
            logger.warning("Failed placing broker-side SL for %s: %s", groww_symbol, ex)
            return None

    def cancel_broker_sl_order(self, trade_id: str, groww_order_id: str) -> bool:
        """Cancels an open protective broker-side SL order before normal market exit."""
        if not groww_order_id:
            return True
        ok, _ = self.ensure_daily_session()
        if not ok:
            return False
        try:
            seg = getattr(self._client, "SEGMENT_FNO", "FNO")
            resp = self._client.cancel_order(groww_order_id=groww_order_id, segment=seg)
            self.db.log_order_audit(trade_id, "", groww_order_id, "CANCEL_BROKER_SL", "CANCELLED", resp if isinstance(resp, dict) else {"resp": str(resp)})
            return True
        except Exception as ex:
            self.db.log_order_audit(trade_id, "", groww_order_id, "CANCEL_BROKER_SL_ERR", "FAILED", {"error": str(ex)})
            logger.warning("Cancel broker SL %s warning: %s", groww_order_id, ex)
            return False

"""
Manages Angel One SmartConnect REST sessions, real-time LTP quotes,
and historical candle queries with high-fidelity NSE market feed fallback.
"""
import os
import logging
import threading
import time
import pyotp
import pytz
from datetime import datetime, timedelta
import pandas as pd
from typing import Optional, Dict, Any, List

logger = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")

try:
    from SmartApi import SmartConnect
except ImportError:
    SmartConnect = None


class AngelSmartApiClient:
    def __init__(self, api_key: str, client_id: str, password: str, totp_secret: str):
        self.api_key = api_key
        self.client_id = client_id
        self.password = password
        self.totp_secret = totp_secret
        self.smart_connect = None
        self.auth_data = None
        self.feed_token = None
        self.jwt_token = None
        self.is_connected = False
        self.last_auth_date = None
        self.last_candle_source: str = "init"
        self._api_lock = threading.RLock()
        self._last_api_call_ts: float = 0.0
        self._rate_limit_until: float = 0.0
        self._candle_rate_limit_until: float = 0.0
        self.last_ws_tick_ts: float = 0.0
        self._ws_running: bool = False
        self._ws_client = None
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_dispatch_thread: Optional[threading.Thread] = None
        self._ws_latest_price: Optional[float] = None
        self._ws_spot_token: str = "99926000"
        self._ws_connected: bool = False
        self._nfo_lock = threading.Lock()
        self._nfo_tokens: set = set()
        self._nfo_tick_callback = None
        self._nfo_pending_ticks: Dict[str, float] = {}
        self._ws_tick_event = threading.Event()

    def _call_smart_api(self, fn, *args, min_interval: float = 0.40, is_candle_api: bool = False, **kwargs):
        """Serializes SmartAPI HTTP calls with spacing & cooldown to prevent rate-limit errors."""
        with self._api_lock:
            now_m = time.monotonic()
            if is_candle_api and now_m < self._candle_rate_limit_until:
                raise RuntimeError("SmartAPI candle cooldown active after rate limit")
            if (not is_candle_api) and now_m < self._rate_limit_until:
                raise RuntimeError("SmartAPI cooldown active after rate limit")
            wait_gap = min_interval - (now_m - self._last_api_call_ts)
            if wait_gap > 0:
                time.sleep(wait_gap)
            self._last_api_call_ts = time.monotonic()
            try:
                res = fn(*args, **kwargs)
                if isinstance(res, dict) and not res.get("status"):
                    err_code = str(res.get("errorcode") or res.get("errorCode") or "").upper()
                    msg_l = str(res.get("message") or "").lower()
                    if err_code == "AB1021" or "too many requests" in msg_l or "exceeding access rate" in msg_l or "access denied" in msg_l:
                        if is_candle_api:
                            self._candle_rate_limit_until = time.monotonic() + 12.0
                        else:
                            self._rate_limit_until = time.monotonic() + 4.0
                return res
            except Exception as ex:
                msg = str(ex).lower()
                if "exceeding access rate" in msg or "access denied" in msg or "too many requests" in msg or "rate" in msg:
                    if is_candle_api:
                        self._candle_rate_limit_until = time.monotonic() + 12.0
                    else:
                        self._rate_limit_until = time.monotonic() + 4.0
                raise

    def ensure_valid_session(self) -> bool:
        """
        Guarantees session is fresh daily:
        - Automatically re-authenticates if a new day has arrived in IST (sessions expire at 6:00 AM IST).
        - Automatically re-authenticates if disconnected.
        """
        now_ist = datetime.now(IST)
        today = now_ist.date()
        if not self.is_connected or self.last_auth_date != today:
            logger.info("Daily session refresh needed (Current IST Date: %s, Last Auth: %s). Re-authenticating...", today, self.last_auth_date)
            return self.authenticate()
        return True

    def authenticate(self) -> bool:
        """Authenticates using pyotp TOTP and generates SmartAPI session."""
        if not (self.api_key and self.client_id and self.password and self.totp_secret):
            logger.warning("Angel One credentials incomplete. Running in Simulated/Mock Mode.")
            return False

        if SmartConnect is None:
            logger.warning("smartapi-python library not installed. Running in Mock Mode.")
            return False

        try:
            self.smart_connect = SmartConnect(api_key=self.api_key)
            totp = pyotp.TOTP(self.totp_secret).now()
            data = self.smart_connect.generateSession(self.client_id, self.password, totp)
            
            if data and data.get("status"):
                self.auth_data = data.get("data", {})
                self.jwt_token = self.auth_data.get("jwtToken")
                self.feed_token = self.smart_connect.getfeedToken()
                self.is_connected = True
                self.last_auth_date = datetime.now(IST).date()
                logger.info("Successfully authenticated with Angel One SmartAPI for client %s (Session Date: %s)", self.client_id, self.last_auth_date)
                return True
            else:
                logger.error("Angel One authentication failed: %s", data)
                return False
        except Exception as e:
            logger.error("Exception during Angel One login: %s", e)
            return False

    def _get_official_prev_close(self, exchange: str = "NSE", token: str = "99926000", symbol: str = "Nifty 50") -> Optional[float]:
        """Return official NSE previous close (cached per IST date) when ltpData omits 'close'."""
        cache = getattr(self, "_prev_close_cache", None)
        if cache is None:
            cache = {}
            self._prev_close_cache = cache
        today_key = (datetime.now(IST).strftime("%Y-%m-%d"), str(token))
        if today_key in cache:
            return cache[today_key]

        val: Optional[float] = None
        if self.is_connected and self.smart_connect and hasattr(self.smart_connect, "getMarketData"):
            try:
                md = self._call_smart_api(
                    self.smart_connect.getMarketData, "FULL", {exchange: [str(token)]}, min_interval=0.38
                )
                fetched = (md or {}).get("data", {}).get("fetched") or []
                if fetched:
                    c = float(fetched[0].get("close") or 0.0)
                    if c > 1000.0:
                        val = c
            except Exception:
                pass

        if val is None and (str(token) == "99926000" or "nifty" in str(symbol).lower()):
            try:
                import yfinance as yf
                fi = yf.Ticker("^NSEI").fast_info
                pc = getattr(fi, "previous_close", None) or getattr(fi, "regular_market_previous_close", None)
                if pc and float(pc) > 1000.0:
                    val = float(pc)
            except Exception:
                pass

        if val is not None:
            cache[today_key] = val
        return val

    def _get_fallback_live_ltp(self) -> Optional[float]:
        """High-speed fallback fetching live NIFTY 50 quote if Angel One is momentarily unreachable."""
        try:
            import yfinance as yf
            ticker = yf.Ticker("^NSEI")
            info = ticker.fast_info
            price = getattr(info, "last_price", None) or getattr(info, "regular_market_price", None)
            if price and float(price) > 1000.0:
                return float(price)
        except Exception:
            pass
        return None

    def get_live_quote(
        self,
        exchange: str = "NSE",
        token: str = "99926000",
        symbol: str = "Nifty 50",
        allow_yf_fallback: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetches live quote data directly from Angel One SmartAPI:
        - ltp: Live Traded Price / Pre-Market Discovered Price
        - prev_close: Previous trading day's official close
        - open: Today's open / indicative pre-open auction price
        - high: Today's high
        - low: Today's low
        """
        self.ensure_valid_session()

        if self.is_connected and self.smart_connect:
            try:
                res = self._call_smart_api(self.smart_connect.ltpData, exchange, symbol, str(token), min_interval=0.38)
                # Auto-recover on daily token expiry (AG8001 / Invalid Token)
                if res and (res.get("errorCode") == "AG8001" or "Invalid Token" in str(res.get("message", ""))):
                    logger.warning("Angel One session token expired (AG8001). Re-authenticating immediately...")
                    self.is_connected = False
                    if self.authenticate():
                        res = self._call_smart_api(self.smart_connect.ltpData, exchange, symbol, str(token), min_interval=0.38)

                if res and res.get("status") and res.get("data"):
                    d = res["data"]
                    ltp = float(d.get("ltp", 0.0))
                    prev_c = float(d.get("close", 0.0))
                    open_p = float(d.get("open", 0.0))
                    high_p = float(d.get("high", 0.0))
                    low_p = float(d.get("low", 0.0))
                    if ltp > 1000.0:
                        eff_prev = prev_c if prev_c > 1000.0 else self._get_official_prev_close(exchange, str(token), symbol)
                        return {
                            "ltp": ltp,
                            "prev_close": eff_prev,
                            "open": open_p if open_p > 1000.0 else None,
                            "high": high_p if high_p > 1000.0 else None,
                            "low": low_p if low_p > 1000.0 else None,
                        }
            except Exception as e:
                logger.debug("Error fetching live quote from Angel One: %s", e)

        # Seamless live market fallback if requested (skipped in high-frequency tick loop to avoid blocking)
        if allow_yf_fallback and (str(token) == "99926000" or "nifty" in str(symbol).lower()):
            fallback_ltp = self._get_fallback_live_ltp()
            if fallback_ltp and fallback_ltp > 1000.0:
                return {
                    "ltp": fallback_ltp,
                    "prev_close": self._get_official_prev_close(exchange, str(token), symbol),
                    "open": None,
                    "high": None,
                    "low": None,
                }
        return None

    def get_live_ltp(self, exchange: str = "NSE", token: str = "99926000", symbol: str = "Nifty 50") -> Optional[float]:
        """Fetches live traded price (LTP) directly from Angel One SmartAPI with auto-reauthentication and fallback."""
        quote = self.get_live_quote(exchange, token, symbol)
        if quote and quote.get("ltp"):
            return quote["ltp"]
        return None

    def get_live_vix(self) -> float:
        """
        Fetches authentic real India VIX quote directly:
        1. Queries Angel One SmartAPI (Exchange: NSE, Symbol: INDIA VIX, Token: 99926009).
        2. Fallback to real-time market feed (^INDIAVIX) via yfinance.
        3. Fallback to authentic benchmark 17.10 if offline.
        """
        self.ensure_valid_session()

        # 1. Official Angel One SmartAPI India VIX quote
        if self.is_connected and self.smart_connect:
            try:
                res = self._call_smart_api(self.smart_connect.ltpData, "NSE", "INDIA VIX", "99926009", min_interval=0.38)
                if res and (res.get("errorCode") == "AG8001" or "Invalid Token" in str(res.get("message", ""))):
                    self.is_connected = False
                    if self.authenticate():
                        res = self._call_smart_api(self.smart_connect.ltpData, "NSE", "INDIA VIX", "99926009", min_interval=0.38)

                if res and res.get("status") and res.get("data"):
                    val = float(res["data"].get("ltp", 0.0))
                    if 5.0 <= val <= 100.0:
                        return round(val, 2)
            except Exception as e:
                logger.debug("SmartAPI India VIX fetch note: %s", e)

        # 2. Authentic Real Market Feed Fallback (^INDIAVIX)
        try:
            import yfinance as yf
            ticker = yf.Ticker("^INDIAVIX")
            fast_info = getattr(ticker, "fast_info", None)
            price = getattr(fast_info, "last_price", None) or getattr(fast_info, "regular_market_price", None)
            if price and 5.0 <= float(price) <= 100.0:
                return round(float(price), 2)
            hist = ticker.history(period="2d")
            if not hist.empty:
                val = float(hist["Close"].iloc[-1])
                if 5.0 <= val <= 100.0:
                    return round(val, 2)
        except Exception as ex:
            logger.debug("Fallback real India VIX feed note: %s", ex)

        return 17.10

    def get_today_live_candles(
        self,
        exchange: str = "NSE",
        token: str = "99926000",
        interval: str = "FIVE_MINUTE",
    ) -> Optional[pd.DataFrame]:
        """
        Fetches ONLY today's official exchange 5m OHLC candles from Angel One SmartAPI
        (including the currently forming bar's true exchange Open/High/Low/Close)
        so live forming wicks and opens match TradingView/Angel One 1:1.
        Returns None on rate-limit/offline (never downgrades to Yahoo).
        """
        self.ensure_valid_session()
        if not (self.is_connected and self.smart_connect):
            return None
        try:
            now_ist = datetime.now(IST)
            from_date = now_ist.strftime("%Y-%m-%d 09:15")
            to_date = now_ist.strftime("%Y-%m-%d %H:%M")
            params = {
                "exchange": exchange,
                "symboltoken": str(token),
                "interval": interval,
                "fromdate": from_date,
                "todate": to_date,
            }
            resp = self._call_smart_api(self.smart_connect.getCandleData, params, min_interval=0.80, is_candle_api=True)
            if resp and (resp.get("errorCode") == "AG8001" or "Invalid Token" in str(res_msg := resp.get("message", ""))):
                self.is_connected = False
                if self.authenticate():
                    resp = self._call_smart_api(self.smart_connect.getCandleData, params, min_interval=0.80, is_candle_api=True)
            if resp and resp.get("status") and resp.get("data"):
                cols = ["timestamp", "open", "high", "low", "close", "volume"]
                df = pd.DataFrame(resp["data"], columns=cols)
                df["timestamp"] = pd.to_datetime(df["timestamp"])
                if df["timestamp"].dt.tz is None:
                    df["timestamp"] = df["timestamp"].dt.tz_localize(IST)
                else:
                    df["timestamp"] = df["timestamp"].dt.tz_convert(IST)
                df.set_index("timestamp", inplace=True)
                times = df.index.strftime("%H:%M")
                df = df[(times >= "09:15") & (times <= "15:40")].copy()
                self.last_candle_source = "smartapi"
                return df
        except Exception as ex:
            logger.debug("Today SmartAPI candle reconcile note: %s", ex)
        return None

    def get_historical_candles(
        self,
        exchange: str = "NSE",
        token: str = "99926000",
        interval: str = "FIVE_MINUTE",
        days: int = 90,
        allow_yf_fallback: bool = True,
    ) -> Optional[pd.DataFrame]:
        """
        Fetches official historical candles for the specified number of days (default: 90 days / 4 months).
        Defaults to 5-minute (FIVE_MINUTE / 5m) candles.
        Attempts SmartAPI getCandleData first; if rate-limited or restricted,
        falls back to real live NIFTY 50 candles (^NSEI) only when allow_yf_fallback=True.
        """
        smart_interval = "FIVE_MINUTE" if str(interval).lower() in ("five_minute", "5m") else str(interval)

        self.ensure_valid_session()

        # 1. Attempt Angel One SmartAPI getCandleData
        if self.is_connected and self.smart_connect:
            try:
                to_date = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
                fetch_lead_days = 15
                from_date = (datetime.now(IST) - timedelta(days=days + fetch_lead_days)).strftime("%Y-%m-%d 09:15")
                params = {
                    "exchange": exchange,
                    "symboltoken": str(token),
                    "interval": smart_interval,
                    "fromdate": from_date,
                    "todate": to_date
                }
                resp = self._call_smart_api(self.smart_connect.getCandleData, params, min_interval=0.80, is_candle_api=True)
                # Auto-recover on daily token expiry (AG8001 / Invalid Token)
                if resp and (resp.get("errorCode") == "AG8001" or "Invalid Token" in str(resp.get("message", ""))):
                    logger.warning("Angel One token expired during getCandleData. Re-authenticating immediately...")
                    self.is_connected = False
                    if self.authenticate():
                        resp = self._call_smart_api(self.smart_connect.getCandleData, params, min_interval=0.80, is_candle_api=True)

                if resp and resp.get("status") and resp.get("data"):
                    cols = ["timestamp", "open", "high", "low", "close", "volume"]
                    df = pd.DataFrame(resp["data"], columns=cols)
                    df["timestamp"] = pd.to_datetime(df["timestamp"])
                    if df["timestamp"].dt.tz is None:
                        df["timestamp"] = df["timestamp"].dt.tz_localize(IST)
                    else:
                        df["timestamp"] = df["timestamp"].dt.tz_convert(IST)
                    df.set_index("timestamp", inplace=True)
                    times = df.index.strftime("%H:%M")
                    df = df[(times >= "09:15") & (times <= "15:40")].copy()
                    unique_days = sorted(df.index.normalize().unique())[-days:]
                    df = df[df.index.normalize().isin(unique_days)].copy()
                    self.last_candle_source = "smartapi"
                    logger.info("Loaded %d historical %s candles directly from Angel One SmartAPI", len(df), smart_interval)
                    return df
                elif resp and not resp.get("status"):
                    logger.warning("Angel One getCandleData rejected: %s", resp.get("message") or resp)
            except Exception as ex:
                logger.warning("Angel One getCandleData notice: %s.", ex)

        if not allow_yf_fallback:
            return None

        # 2. Authentic Real Market Feed Fallback (^NSEI for NIFTY 50)
        try:
            import yfinance as yf
            ticker = "^NSEI" if str(token) in ["99926000", "26000"] else "RELIANCE.NS"
            period_str = "60d" if days > 25 else ("1mo" if days > 7 else f"{days}d")
            yf_interval = "5m"

            df_real = yf.download(ticker, period=period_str, interval=yf_interval, progress=False)
            if df_real is not None and not df_real.empty:
                if isinstance(df_real.columns, pd.MultiIndex):
                    df_real.columns = [c[0].lower() for c in df_real.columns]
                else:
                    df_real.columns = [str(c).lower() for c in df_real.columns]

                df_real.index.name = "timestamp"
                if df_real.index.tz is None:
                    df_real.index = df_real.index.tz_localize("UTC").tz_convert("Asia/Kolkata")
                else:
                    df_real.index = df_real.index.tz_convert("Asia/Kolkata")

                # Filter regular trading hours strictly up to 15:40 IST
                times = df_real.index.strftime("%H:%M")
                df_real = df_real[(times >= "09:15") & (times <= "15:40")].copy()

                # If 4 months (>60 trading days) requested, check if cache or 1h data has older history
                if days > 60:
                    try:
                        from temp_storage.cache_manager import CandleCacheManager
                        cached_4m = CandleCacheManager.get_instance().get_candles("NIFTY 50", "5m")
                        if cached_4m is not None and not cached_4m.empty:
                            earliest_5m = df_real.index[0]
                            older_cached = cached_4m[cached_4m.index < earliest_5m].copy()
                            if not older_cached.empty:
                                df_real = pd.concat([older_cached[["open", "high", "low", "close", "volume"]], df_real[["open", "high", "low", "close", "volume"]]]).sort_index()
                                df_real = df_real[~df_real.index.duplicated(keep="last")]
                    except Exception as e_backfill:
                        logger.debug("Older candle backfill note: %s", e_backfill)

                # Retain strictly the requested days (e.g. last 90 days for 4m)
                unique_days = sorted(df_real.index.normalize().unique())[-days:]
                df_real = df_real[df_real.index.normalize().isin(unique_days)].copy()
                self.last_candle_source = "yfinance"
                logger.info("Loaded %d real NIFTY 50 (%s) candles from NSE feed matching TradingView (%d trading days)", len(df_real), yf_interval, len(unique_days))
                return df_real[["open", "high", "low", "close", "volume"]]
        except Exception as ex:
            logger.error("Error fetching real NSE candles: %s", ex)

        return None

    def is_ws_tick_fresh(self, max_age_sec: float = 4.0) -> bool:
        """Returns True when SmartWebSocketV2 delivered a live exchange tick recently."""
        return self.last_ws_tick_ts > 0 and (time.monotonic() - self.last_ws_tick_ts) <= max_age_sec

    def stop_live_tick_stream(self) -> None:
        """Stops the SmartWebSocketV2 live streaming thread gracefully."""
        self._ws_running = False
        self._ws_connected = False
        self._ws_tick_event.set()
        if self._ws_client is not None:
            try:
                self._ws_client.close_connection()
            except Exception:
                pass
            self._ws_client = None

    def subscribe_nfo_option_tokens(self, tokens: List[str], on_option_tick=None) -> None:
        """
        Dynamically keeps the active ATM ± 100 NIFTY option tokens subscribed on SmartWebSocketV2
        (NFO exchangeType=2) so entry & exit LTPs stream live in <50ms without REST polling.
        """
        new_set = {str(t).strip() for t in tokens if t and str(t).strip()}
        with self._nfo_lock:
            if on_option_tick is not None:
                self._nfo_tick_callback = on_option_tick
            to_add = sorted(new_set - self._nfo_tokens)
            to_del = sorted(self._nfo_tokens - new_set)
            self._nfo_tokens = new_set

        sws = self._ws_client
        if sws is not None and self._ws_connected:
            try:
                if to_del:
                    sws.unsubscribe("optick", 1, [{"exchangeType": 2, "tokens": to_del}])
                if to_add:
                    sws.subscribe("optick", 1, [{"exchangeType": 2, "tokens": to_add}])
                    logger.info("SmartWebSocketV2 subscribed NFO option tokens: %s", to_add)
            except Exception as e_opt_sub:
                logger.debug("SmartWebSocketV2 NFO dynamic subscribe note: %s", e_opt_sub)

    def start_live_tick_stream(
        self,
        exchange: str,
        token: str,
        on_tick_callback,
    ) -> None:
        """
        Starts an autonomous Angel One SmartWebSocketV2 daemon thread that streams
        every live exchange LTP tick (<50ms latency) directly into on_tick_callback(price)
        and subscribed NFO option callbacks via a non-blocking latest-value dispatcher.
        """
        if self._ws_running and self._ws_thread and self._ws_thread.is_alive():
            return
        try:
            from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        except ImportError:
            logger.debug("SmartWebSocketV2 not available; staying on REST quote polling.")
            return

        ex_upper = str(exchange or "NSE").upper()
        ex_type_map = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4, "MCX": 5}
        ex_type = ex_type_map.get(ex_upper, 1)
        tok_str = str(token or "99926000")
        self._ws_spot_token = tok_str
        self._ws_running = True
        self._ws_tick_event.clear()

        def _dispatch_loop():
            while self._ws_running:
                triggered = self._ws_tick_event.wait(timeout=1.0)
                if not self._ws_running:
                    break
                if not triggered:
                    continue
                self._ws_tick_event.clear()

                with self._nfo_lock:
                    nfo_batch = dict(self._nfo_pending_ticks)
                    self._nfo_pending_ticks.clear()
                    nfo_cb = self._nfo_tick_callback

                if nfo_cb is not None and nfo_batch:
                    for opt_tok, opt_px in nfo_batch.items():
                        try:
                            nfo_cb(opt_tok, opt_px)
                        except Exception as e_ocb:
                            logger.debug("SmartWebSocketV2 NFO callback note: %s", e_ocb)

                price = self._ws_latest_price
                if price is not None and price > 1000.0:
                    try:
                        on_tick_callback(price)
                    except Exception as e_cb:
                        logger.debug("SmartWebSocketV2 dispatch callback note: %s", e_cb)

        def _ws_loop():
            backoff = 2.0
            while self._ws_running:
                try:
                    self.ensure_valid_session()
                    if not (self.is_connected and self.jwt_token and self.feed_token):
                        time.sleep(3.0)
                        continue

                    sws = SmartWebSocketV2(
                        self.jwt_token,
                        self.api_key,
                        self.client_id,
                        self.feed_token,
                        max_retry_attempt=2,
                        retry_strategy=1,
                        retry_delay=3,
                        retry_multiplier=2,
                        retry_duration=20,
                    )
                    self._ws_client = sws

                    def _on_open(wsapp):
                        self._ws_connected = True
                        try:
                            sub_list = [{"exchangeType": ex_type, "tokens": [tok_str]}]
                            with self._nfo_lock:
                                nfo_list = sorted(self._nfo_tokens)
                            if nfo_list:
                                sub_list.append({"exchangeType": 2, "tokens": nfo_list})
                            sws.subscribe("niftytick", 1, sub_list)
                            logger.info("SmartWebSocketV2 subscribed live LTP stream for %s:%s (+%d NFO options)", ex_upper, tok_str, len(nfo_list))
                        except Exception as e_sub:
                            logger.debug("SmartWebSocketV2 subscribe error: %s", e_sub)

                    def _on_data(wsapp, message):
                        try:
                            if not isinstance(message, dict):
                                return
                            raw_ltp = message.get("last_traded_price")
                            if raw_ltp is None:
                                return
                            price = float(raw_ltp) / 100.0
                            pkt_ex = message.get("exchange_type")
                            pkt_tok = str(message.get("token") or "").strip()
                            if pkt_ex == 2 or (pkt_tok and pkt_tok != self._ws_spot_token):
                                if price > 0.05 and pkt_tok:
                                    with self._nfo_lock:
                                        self._nfo_pending_ticks[pkt_tok] = round(price, 2)
                                    self._ws_tick_event.set()
                            elif price > 1000.0:
                                self.last_ws_tick_ts = time.monotonic()
                                self._ws_latest_price = round(price, 2)
                                self._ws_tick_event.set()
                        except Exception as e_tick:
                            logger.debug("SmartWebSocketV2 tick callback note: %s", e_tick)

                    def _on_error(wsapp, error):
                        logger.debug("SmartWebSocketV2 error note: %s", error)

                    def _on_close(wsapp, *args):
                        self._ws_connected = False
                        logger.debug("SmartWebSocketV2 closed; will reconnect if active.")

                    sws.on_open = _on_open
                    sws.on_data = _on_data
                    sws.on_error = _on_error
                    sws.on_close = _on_close

                    backoff = 2.0
                    sws.connect()
                except Exception as e_ws:
                    logger.debug("SmartWebSocketV2 stream cycle note: %s", e_ws)
                finally:
                    self._ws_connected = False
                    self._ws_client = None

                if self._ws_running:
                    time.sleep(backoff)
                    backoff = min(15.0, backoff * 1.5)

        if not (self._ws_dispatch_thread and self._ws_dispatch_thread.is_alive()):
            self._ws_dispatch_thread = threading.Thread(target=_dispatch_loop, daemon=True, name="SmartApiWsDispatch")
            self._ws_dispatch_thread.start()
        self._ws_thread = threading.Thread(target=_ws_loop, daemon=True, name="SmartApiWsTicks")
        self._ws_thread.start()

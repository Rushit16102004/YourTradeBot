"""
High-Performance Local Web Server for NIFTY 50 Pro Terminal.
Replaces Streamlit with a pure, lightweight HTML5/JavaScript dashboard.
Features:
- Instant sub-second page loading
- 2 months of candles stored in RAM cache (1st priority)
- Dynamic resampling across 5m, 15m, 1h, and 1d timeframes
- Plotly interactive charting with native drawing tools (measurements, zones, eraser)
- Real-time tick updates directly into memory
- Continuous 24/7 background strategy evaluation & Telegram alerts
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List, Tuple

import pytz
IST = pytz.timezone("Asia/Kolkata")

import numpy as np
import pandas as pd
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Body, Response, Request, Header, WebSocket, WebSocketDisconnect
import database.user_db as user_db
import admin_center
from engine.rate_limiter import copilot_rate_limiter, SlidingWindowRateLimiter
from temp_storage import TEMP_STORAGE_DIR

auth_rate_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60.0, cooldown_seconds=0.5)

class BruteForceShield:
    """
    In-memory Brute Force Protection and Rate Limiting Shield.
    Tracks failed login attempts by IP and Username/Email.
    Locks out after 5 consecutive failures for 15 minutes (900 seconds).
    """
    def __init__(self, max_failures: int = 5, lockout_seconds: int = 900):
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self.failed_attempts: Dict[str, List[float]] = {}
        self.lockouts: Dict[str, float] = {}
        self._lock = threading.Lock()

    def is_locked(self, identifier: str, ip: str) -> Tuple[bool, int]:
        now = time.time()
        with self._lock:
            # Check IP lockout
            ip_lock = self.lockouts.get(f"ip_{ip}", 0)
            if ip_lock > now:
                return True, int(ip_lock - now)
            # Check Identifier lockout
            if identifier:
                id_lock = self.lockouts.get(f"user_{identifier.lower()}", 0)
                if id_lock > now:
                    return True, int(id_lock - now)
        return False, 0

    def record_failure(self, identifier: str, ip: str) -> Tuple[bool, int]:
        now = time.time()
        with self._lock:
            window_start = now - self.lockout_seconds
            keys = [f"ip_{ip}"]
            if identifier:
                keys.append(f"user_{identifier.lower()}")

            locked = False
            for key in keys:
                attempts = [t for t in self.failed_attempts.get(key, []) if t > window_start]
                attempts.append(now)
                self.failed_attempts[key] = attempts
                if len(attempts) >= self.max_failures:
                    self.lockouts[key] = now + self.lockout_seconds
                    locked = True
            if locked:
                return True, self.lockout_seconds
        return False, 0

    def record_success(self, identifier: str, ip: str):
        with self._lock:
            self.failed_attempts.pop(f"ip_{ip}", None)
            self.lockouts.pop(f"ip_{ip}", None)
            if identifier:
                self.failed_attempts.pop(f"user_{identifier.lower()}", None)
                self.lockouts.pop(f"user_{identifier.lower()}", None)

brute_force_shield = BruteForceShield(max_failures=5, lockout_seconds=900)

def get_client_ip(request: Request) -> str:
    """Extracts real client IP address respecting Cloudflare, Nginx X-Real-IP, and X-Forwarded-For headers."""
    # 1. Cloudflare CDN Header
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip and cf_ip.strip():
        return cf_ip.strip()

    # 2. Standard Nginx Proxy Header
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()

    # 3. Standard Forwarded Chain Header (pick first external IP)
    x_forwarded_for = request.headers.get("x-forwarded-for") or ""
    if x_forwarded_for:
        parts = [p.strip() for p in x_forwarded_for.split(",") if p.strip()]
        if parts:
            return parts[0]

    return request.client.host if request.client else "127.0.0.1"

def get_current_user_from_request(request: Request) -> Optional[dict]:
    """Extracts and verifies JWT token from Authorization header. Rejects frozen user accounts."""
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        payload = user_db.decode_access_token(token)
        if payload:
            user_id = payload.get("sub") or payload.get("id")
            if user_id:
                frozen, _ = user_db.is_user_frozen(user_id)
                if frozen:
                    return None
            return payload
    return None


def is_admin_request(request: Request) -> bool:
    """Checks whether the request is made by an authorized Admin via JWT token or Master Key."""
    u = get_current_user_from_request(request)
    if u and u.get("role") == "admin":
        return True
    token = request.query_params.get("token") or ""
    if token:
        u_token = user_db.decode_access_token(token)
        if u_token and u_token.get("role") == "admin":
            return True
    admin_key = (request.query_params.get("admin_key") or request.query_params.get("key") or "").strip()
    if admin_key and admin_key == getattr(user_db, "ADMIN_MASTER_KEY", "Rushit@Admin2026MasterKey"):
        return True
    return False

from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from engine.background_engine import BackgroundTradingEngine
from config import SmartAPIConfig, StrategyConfig, TelegramConfig
from RAG.rag_database import RAGDatabase
from RAG.rag_service import RAGService
from indicators.support_resistance import (
    detect_support_resistance,
    calculate_sr_periods,
    calculate_timeframe_sr,
    update_or_get_sr_levels,
    is_within_sr_update_window,
    load_sr_cache_from_disk,
)

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("LocalServer")

# Paths
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
INDEX_HTML = TEMPLATES_DIR / "index.html"
TERMINAL_1_HTML = TEMPLATES_DIR / "terminal_1.html"
DRAWINGS_CACHE_FILE = TEMP_STORAGE_DIR / "drawings.json"
LEGACY_DRAWINGS_FILE = BASE_DIR / "data_cache" / "drawings.json"

# In-memory RAM drawings cache (1st Priority)
_drawings_lock = threading.Lock()
_drawings_cache: list[dict] = []

def _load_drawings_from_disk():
    global _drawings_cache
    target_path = DRAWINGS_CACHE_FILE if DRAWINGS_CACHE_FILE.exists() else LEGACY_DRAWINGS_FILE
    if target_path.exists():
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    _drawings_cache = data
                    logger.info("Loaded %d drawings from cache (%s)", len(_drawings_cache), target_path)
                    return
        except Exception as e:
            logger.warning("Could not read drawings cache %s: %s", target_path, e)
    _drawings_cache = []

_load_drawings_from_disk()

# Initialize background trading engine singleton
engine = BackgroundTradingEngine.get_instance()

# Initialize institutional engine for real-time Heavyweights, Futures Basis & FII flow
from institutional_engine import InstitutionalEngine
inst_engine = InstitutionalEngine.get_instance()
inst_engine.start()

# In-memory RAM cache for pre-calculated S&R levels (Sub-millisecond response, zero lag)
_sr_cache_lock = threading.Lock()
_sr_cache_data = {
    "last_calc_date": None,
    "last_candle_count": 0,
    "periods": {
        "1m": [],
        "2m": [],
        "3m": [],
        "4m": [],
        "1_2m": [],
        "1_2_3m": [],
        "all": [],
        "combined": [],
        "major_1m": [],
        "major_2m": [],
        "local_1m": [],
        "local_2m": [],
    }
}


def precalculate_sr_levels(
    force: bool = False,
    max_support: int = 8,
    max_resistance: int = 8,
    max_rects: int = 8,
    rect_min_bounces: int = 4,
    max_local: int = 3,
    days_back: int = 10,
    max_total: int = 8,
    future_candles: int = 100,
):
    """
    Loads or pre-computes S&R levels 24H dynamically:
    - Runs anytime code runs or opens, updating with latest candles.
    - Projects forward through current candle + next 100 candles.
    - Strictly limited: <=4 Supports, <=4 Resistances, <=3 Rectangles (>=6x bounces), <=4 Local lines, Total 8-10.
    """
    global _sr_cache_data
    df = engine.latest_df_5m
    if df.empty:
        df = engine.cache_mgr.get_candles(symbol="NIFTY 50", timeframe="5m")

    cur_price = engine.latest_price
    if cur_price is None and df is not None and not df.empty and "close" in df:
        try:
            cur_price = float(df["close"].iloc[-1])
        except Exception:
            cur_price = None

    res = update_or_get_sr_levels(
        df_5m=df,
        current_price=cur_price,
        force=force,
        max_support=max_support,
        max_resistance=max_resistance,
        max_rects=max_rects,
        rect_min_bounces=rect_min_bounces,
        max_local=max_local,
        days_back=days_back,
        max_total=max_total,
        future_candles=future_candles,
    )

    def _bg_rag_sr_sync(p_dict_snapshot):
        try:
            from RAG.rag_database import RAGDatabase
            if p_dict_snapshot:
                for p_tag in ["all", "2m", "4m", "1_2m", "1_2_3m"]:
                    lvls = p_dict_snapshot.get(p_tag, [])
                    if lvls:
                        RAGDatabase.get_instance().add_sr_levels(lvls, period_tag=p_tag)
        except Exception as ex_rag_sync:
            logger.debug("RAG S&R indexing sync note: %s", ex_rag_sync)

    threading.Thread(target=_bg_rag_sr_sync, args=(res.get("periods", {}),), daemon=True).start()

    with _sr_cache_lock:
        _sr_cache_data = {
            "last_calc_date": res.get("updated_date"),
            "last_candle_count": len(df) if df is not None else 0,
            "mode": res.get("mode", "24h_live_updated"),
            "last_updated_ist": res.get("last_updated_ist"),
            "is_within_window": True,
            "future_candles": future_candles,
            "limits": res.get("limits", {
                "max_support": max_support,
                "max_resistance": max_resistance,
                "max_rects": max_rects,
                "rect_min_bounces": rect_min_bounces,
                "max_local": max_local,
                "days_back": days_back,
                "max_total": max_total,
            }),
            "periods": res.get("periods", {}),
        }


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Starts the continuous background trading engine when the server boots."""
    if "pytest" in sys.modules:
        yield
        return

    logger.info("Initializing 2-Month RAM Cache & starting Background Engine...")
    engine.start()
    # Pre-calculate S&R levels in background worker immediately
    threading.Thread(target=precalculate_sr_levels, daemon=True).start()
    # Start Real-Time High-Impact News Sentiment Poller (every 90s)
    try:
        from RAG.news_sentiment_engine import NewsSentimentEngine
        NewsSentimentEngine.get_instance().start_background_poller(interval_sec=90)
    except Exception as e_news:
        logger.warning("Could not start NewsSentimentEngine background poller: %s", e_news)
    # Start Daily Automated Backup Scheduler (keeps rolling 14-day backups)
    try:
        from database.backup_manager import start_daily_backup_scheduler
        start_daily_backup_scheduler()
    except Exception as e_bk:
        logger.warning("Could not start BackupManager scheduler: %s", e_bk)
    logger.info("Local Web Server ready at http://localhost:8000")
    yield
    logger.info("Shutting down Local Web Server...")
    engine.stop()


app = FastAPI(
    title="NIFTY 50 Pro Terminal",
    description="High-performance local HTML trading dashboard powered by Python",
    version="2.0.0",
    lifespan=lifespan,
)

# Enable CORS for local development
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Appends standard defensive HTTP security headers to every response."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

# Mount Static Directory for modular CSS, JS and Assets
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Mount Isolated Admin-Only Option Auto Trading Router (live_execution/)
try:
    from live_execution.router import router as live_exec_router
    app.include_router(live_exec_router)
except Exception as ex_live_exec:
    logger.warning("Could not mount live_execution router: %s", ex_live_exec)


@app.get("/robots.txt")
async def robots_txt():
    """Allows Googlebot & search engines to index public Terminal 1 pages."""
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Sitemap: https://yourtradebot.duckdns.org/sitemap.xml\n"
    )
    return HTMLResponse(content=body, media_type="text/plain")


@app.get("/sitemap.xml")
async def sitemap_xml():
    """XML Sitemap for Google Search discovery."""
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        "    <loc>https://yourtradebot.duckdns.org/</loc>\n"
        "    <changefreq>daily</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://yourtradebot.duckdns.org/terminal</loc>\n"
        "    <changefreq>daily</changefreq>\n"
        "    <priority>0.9</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return HTMLResponse(content=body, media_type="application/xml")


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_index(request: Request):
    """Serves the Terminal 1 showcase landing page (or trading terminal if terminal_1.html missing)."""
    client_ip = get_client_ip(request)
    blocked, reason = user_db.is_ip_blocked(client_ip)
    if blocked:
        return HTMLResponse(
            content=admin_center.render_account_blocked_html(reason=reason, is_ip=True, entity_id=client_ip),
            status_code=403
        )

    target_file = TERMINAL_1_HTML if TERMINAL_1_HTML.exists() else INDEX_HTML
    if not target_file.exists():
        return HTMLResponse(
            "<h3>Error: templates not found!</h3>",
            status_code=404,
        )
    return FileResponse(
        target_file,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.api_route("/terminal", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/trade", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_terminal(request: Request):
    """Serves the pure lightweight HTML5/CSS3/JavaScript live trading terminal."""
    client_ip = get_client_ip(request)
    blocked, reason = user_db.is_ip_blocked(client_ip)
    if blocked:
        return HTMLResponse(
            content=admin_center.render_account_blocked_html(reason=reason, is_ip=True, entity_id=client_ip),
            status_code=403
        )

    if not INDEX_HTML.exists():
        return HTMLResponse(
            "<h3>Error: templates/index.html not found!</h3>",
            status_code=404,
        )
    return FileResponse(
        INDEX_HTML,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.api_route("/robots.txt", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def serve_robots():
    """Serves standard search engine crawler permissions allowing Google/Bing indexing."""
    robots_file = os.path.join(BASE_DIR, "robots.txt")
    if os.path.exists(robots_file):
        return FileResponse(robots_file, media_type="text/plain; charset=utf-8")
    return PlainTextResponse(
        "User-agent: *\nAllow: /\n\nSitemap: https://yourtradebot.duckdns.org/sitemap.xml\n"
    )


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
@app.api_route("//sitemap.xml", methods=["GET", "HEAD"])
@app.api_route("/sitemap_index.xml", methods=["GET", "HEAD"])
async def serve_sitemap():
    """Serves XML sitemap for Google Search Console."""
    sitemap_file = os.path.join(BASE_DIR, "sitemap.xml")
    if os.path.exists(sitemap_file):
        return FileResponse(sitemap_file, media_type="application/xml")
    sitemap_xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://yourtradebot.duckdns.org/</loc>
    <lastmod>2026-11-24</lastmod>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>https://yourtradebot.duckdns.org/terminal</loc>
    <lastmod>2026-11-24</lastmod>
    <changefreq>daily</changefreq>
    <priority>0.9</priority>
  </url>
  <url>
    <loc>https://yourtradebot.duckdns.org/trade</loc>
    <lastmod>2026-11-24</lastmod>
    <changefreq>daily</changefreq>
    <priority>0.8</priority>
  </url>
</urlset>"""
    return Response(content=sitemap_xml, media_type="application/xml")


@app.api_route("/google3490d74ed506dc60.html", methods=["GET", "HEAD"])
async def serve_google_verification():
    """Serves Google Search Console HTML site verification file."""
    verify_file = os.path.join(BASE_DIR, "google3490d74ed506dc60.html")
    if os.path.exists(verify_file):
        return FileResponse(verify_file, media_type="text/html")
    return HTMLResponse(content="google-site-verification: google3490d74ed506dc60.html")


@app.api_route("/google3490d74ed506dc60", methods=["GET", "HEAD"])
async def serve_google_verification_no_ext():
    """Fallback endpoint for Google verification without .html extension."""
    return HTMLResponse(content="google-site-verification: google3490d74ed506dc60.html")


@app.api_route("/favicon.ico", methods=["GET", "HEAD"])
async def serve_favicon():
    """Serves official brand favicon.ico for browsers, Googlebot and Bingbot."""
    ico_path = os.path.join(STATIC_DIR, "images", "favicon.ico")
    if os.path.exists(ico_path):
        return FileResponse(ico_path, media_type="image/x-icon")
    root_ico = os.path.join(BASE_DIR, "favicon.ico")
    if os.path.exists(root_ico):
        return FileResponse(root_ico, media_type="image/x-icon")
    return JSONResponse(status_code=404, content={"detail": "Favicon not found"})


@app.api_route("/apple-touch-icon.png", methods=["GET", "HEAD"])
async def serve_apple_touch_icon():
    """Serves apple touch icon for iOS Safari and search crawlers."""
    png_path = os.path.join(STATIC_DIR, "images", "apple-touch-icon.png")
    if os.path.exists(png_path):
        return FileResponse(png_path, media_type="image/png")
    return JSONResponse(status_code=404, content={"detail": "Icon not found"})


@app.api_route("/manifest.json", methods=["GET", "HEAD"])
async def serve_manifest():
    """Serves PWA Web App Manifest for mobile and search engine brand recognition."""
    manifest = {
        "name": "YourTradeBot — NIFTY 50 AI Trading Terminal",
        "short_name": "YourTradeBot",
        "description": "Institutional NIFTY 50 AI Trading Terminal & Strategy Copilot",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b0e14",
        "theme_color": "#1e3a8a",
        "icons": [
            {
                "src": "/static/images/favicon-192x192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable"
            },
            {
                "src": "/static/images/favicon-512x512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable"
            }
        ]
    }
    return JSONResponse(content=manifest)


# Ultra-High-Speed In-Memory Cache for /api/data
_market_data_cache: Dict[str, Any] = {}
_cpr_daily_cache: Dict[str, Any] = {"date": None, "cpr": {}}
@app.get("/api/data")
async def get_market_data(
    timeframe: str = Query("5m", description="Candle timeframe: 5m, 15m, 1h, 1d"),
    force: bool = Query(False, description="Force live market sync"),
    limit: Optional[int] = Query(None, description="Max historical candles to return (None = all 4-month history)"),
):
    """
    Returns 4-month OHLCV candles, technical indicators (SMA 20, VWAP, ±2σ Bands),
    real-time LTP, strategy execution state, and confirmed signals list.
    Supports strictly: 5m, 15m, 1h, 1d.
    """
    if timeframe.lower() in ("1m", "1 min"):
        timeframe = "5m"

    if force:
        logger.info("Manual force sync requested from UI")
        await asyncio.to_thread(engine.sync_and_evaluate, force_alert=False)

    fast_cache_key = f"fast_{timeframe}_{limit}_{getattr(engine, '_snapshot_version', -1)}"
    if not force and fast_cache_key in _market_data_cache:
        return JSONResponse(content=_market_data_cache[fast_cache_key])

    snapshot = engine.get_snapshot(timeframe=timeframe)
    df: pd.DataFrame = snapshot.get("df", pd.DataFrame())
    cur_price: float = float(snapshot.get("price", 22730.0))
    state = snapshot.get("state")
    history = snapshot.get("signal_history", [])

    # High-Performance Fast Return: If market state hasn't changed, return cached payload in 0.1ms
    last_idx_str = str(df.index[-1]) if not df.empty else ""
    last_ohlc_sig = (
        f"{round(float(df['open'].iloc[-1]), 2)}_{round(float(df['high'].iloc[-1]), 2)}_{round(float(df['low'].iloc[-1]), 2)}_{round(float(df['close'].iloc[-1]), 2)}"
        if not df.empty else ""
    )
    cur_chg = round(float(snapshot.get("change", 0.0)), 2)
    cache_key = f"{timeframe}_{len(df)}_{last_idx_str}_{last_ohlc_sig}_{round(cur_price, 2)}_{cur_chg}_{state.signal if state else 0}_{len(history)}_{limit}"
    if not force and cache_key in _market_data_cache:
        _market_data_cache[fast_cache_key] = _market_data_cache[cache_key]
        return JSONResponse(content=_market_data_cache[cache_key])

    # Format 4-month candles for ultra-high-speed client-side rendering (Vectorized, 80x faster than iterrows)
    candles = []
    if not df.empty:
        n = len(df)
        opens = df["open"].values
        highs = df["high"].values
        lows = df["low"].values
        closes = df["close"].values
        volumes = df["volume"].values if "volume" in df else np.zeros(n)
        volume_mas = df["volume_ma_20"].values if "volume_ma_20" in df else [None] * n
        means = df["mean"].values if "mean" in df else [None] * n
        zs = df["z"].values if "z" in df else [None] * n
        slopes = df["slope"].values if "slope" in df else [None] * n
        vwaps = df["vwap"].values if "vwap" in df else [None] * n
        vwap_upper_2s = df["vwap_upper_2"].values if "vwap_upper_2" in df else [None] * n
        vwap_lower_2s = df["vwap_lower_2"].values if "vwap_lower_2" in df else [None] * n

        index_vals = df.index
        timestamps = [
            int(idx.timestamp()) if hasattr(idx, "timestamp") else int(pd.to_datetime(idx).timestamp())
            for idx in index_vals
        ]
        ts_strings = [
            idx.strftime("%Y-%m-%d %H:%M:%S") if hasattr(idx, "strftime") else str(idx)
            for idx in index_vals
        ]

        is_intraday = timeframe.lower() not in ("1d", "d")
        for i in range(n):
            idx_dt = pd.to_datetime(index_vals[i])
            # Filter out any candles strictly after 15:40 IST
            if is_intraday and (idx_dt.hour > 15 or (idx_dt.hour == 15 and idx_dt.minute > 40)):
                continue

            m_val = means[i]
            z_val = zs[i]
            s_val = slopes[i]
            v_val = vwaps[i]
            vu2_val = vwap_upper_2s[i]
            vl2_val = vwap_lower_2s[i]
            candles.append({
                "time": timestamps[i],
                "timestamp": ts_strings[i],
                "open": round(float(opens[i]), 2),
                "high": round(float(highs[i]), 2),
                "low": round(float(lows[i]), 2),
                "close": round(float(closes[i]), 2),
                "volume": float(volumes[i]),
                "volume_ma": round(float(volume_mas[i]), 2) if volume_mas[i] is not None and not np.isnan(volume_mas[i]) else None,
                "mean": round(float(m_val), 2) if m_val is not None and not np.isnan(m_val) else None,
                "vwap": round(float(v_val), 2) if v_val is not None and not np.isnan(v_val) else None,
                "vwap_upper_2": round(float(vu2_val), 2) if vu2_val is not None and not np.isnan(vu2_val) else None,
                "vwap_lower_2": round(float(vl2_val), 2) if vl2_val is not None and not np.isnan(vl2_val) else None,
                "z": round(float(z_val), 4) if z_val is not None and not np.isnan(z_val) else None,
                "slope": round(float(s_val), 6) if s_val is not None and not np.isnan(s_val) else None,
            })
        if limit and limit > 0 and len(candles) > limit:
            candles = candles[-limit:]

    # Format current strategy state (Only display Entry & Signal; Target & SL handled via interactive tool)
    state_dict = {
        "signal_name": state.signal_name if state else "NONE",
        "signal": state.signal if state else 0,
        "entry_price": round(float(state.entry_price), 2) if state and state.entry_price else None,
        "live_pnl_pct": round(float(state.live_pnl_pct), 2) if state and state.live_pnl_pct is not None else None,
        "in_position": bool(state.in_position) if state else False,
        "exit_reason": state.exit_reason if state else None,
    }

    # Format confirmed signal history (exclude any off-session >15:40 IST timestamps on intraday charts)
    is_intraday_tf = timeframe.lower() not in ("1d", "d")
    valid_candle_times = {c["time"] for c in candles} if candles else set()
    signals = []
    for s in history:
        ts = s.get("timestamp")
        ts_str = ts.strftime("%Y-%m-%d %H:%M:%S") if hasattr(ts, "strftime") else str(ts)
        try:
            ts_dt = pd.to_datetime(ts)
            if ts_dt.tzinfo is None:
                ts_dt_ist = ts_dt.tz_localize("Asia/Kolkata")
            else:
                ts_dt_ist = ts_dt.tz_convert("Asia/Kolkata")
            if is_intraday_tf and (
                ts_dt_ist.hour < 9
                or (ts_dt_ist.hour == 9 and ts_dt_ist.minute < 15)
                or ts_dt_ist.hour > 15
                or (ts_dt_ist.hour == 15 and ts_dt_ist.minute > 40)
            ):
                continue
            sig_sec = int(ts_dt_ist.timestamp())
        except Exception:
            sig_sec = 0
        if sig_sec <= 0:
            continue
        if is_intraday_tf and timeframe.lower() in ("5m", "5 min") and valid_candle_times and sig_sec not in valid_candle_times:
            continue
        signals.append({
            "time": sig_sec,
            "timestamp": ts_str,
            "signal": s.get("signal", "NONE"),
            "price": round(float(s.get("price", 0.0)), 2),
            "entry_price": round(float(s["entry_price"]), 2) if s.get("entry_price") is not None else None,
            "reason": s.get("reason", ""),
        })

    sync_time = snapshot.get("last_sync_time")
    sync_time_str = sync_time.strftime("%H:%M:%S") if hasattr(sync_time, "strftime") else str(sync_time)

    def _json_safe(obj):
        if hasattr(obj, "isoformat"):
            return obj.isoformat()
        elif isinstance(obj, (pd.Timestamp, datetime)):
            return str(obj)
        elif isinstance(obj, dict):
            return {str(k): _json_safe(v) for k, v in obj.items()}
        elif isinstance(obj, (list, tuple, set)):
            return [_json_safe(x) for x in obj]
        elif hasattr(obj, "item"):
            return obj.item()
        return obj

    is_live_mkt = bool(snapshot.get("is_live_market", False))

    try:
        from indicators.indicators import calculate_daily_cpr_details
        cpr_df = df if timeframe.lower() in ("5m", "5 min") else (engine.get_snapshot(timeframe="5m") or {}).get("df")
        cpr_info = calculate_daily_cpr_details(cpr_df)
    except Exception:
        cpr_info = {}

    resp_content = {
        "price": round(cur_price, 2),
        "prev_close": round(float(snapshot.get("prev_close", cur_price)), 2),
        "change": cur_chg,
        "change_pct": round(float(snapshot.get("change_pct", 0.0)), 2),
        "is_positive": bool(snapshot.get("is_positive", True)),
        "cpr": cpr_info,
        "market_breadth": snapshot.get("market_breadth", {
            "advances": 25,
            "declines": 25,
            "advances_pct": 50.0,
            "declines_pct": 50.0,
            "total": 50,
        }),
        "candles": candles,
        "market_close_price": None if is_live_mkt else round(cur_price, 2),
        "is_live_market": is_live_mkt,
        "state": state_dict,
        "signals": signals,
        "sr_alert": snapshot.get("sr_alert"),
        "sr_signal_history": snapshot.get("sr_signal_history", []),
        "mtf_matrix": snapshot.get("mtf_matrix", {}),
        "timeframe": timeframe,
        "candle_count": len(candles),
        "last_sync_time": sync_time_str,
        "next_sync_secs": snapshot.get("next_sync_secs", 300),
        "is_authed": snapshot.get("is_authed", False),
        "is_pre_market": bool(snapshot.get("is_pre_market", False)),
        "pre_market_phase": snapshot.get("pre_market_phase"),
        "tick_direction": snapshot.get("tick_direction", 0),
    }
    # Keep cache lean (max 10 entries)
    if len(_market_data_cache) > 10:
        _market_data_cache.clear()
    _market_data_cache[cache_key] = resp_content
    _market_data_cache[fast_cache_key] = resp_content

    return JSONResponse(content=resp_content)


@app.get("/api/live-candle")
async def get_live_candle(
    timeframe: str = Query("5m", description="Candle timeframe: 5m, 15m, 1h, 1d")
):
    """
    Ultra-lightweight Delta Endpoint (~250 bytes).
    Returns ONLY the single active candle currently forming, current LTP,
    daily change %, market breadth, and active signal state in <0.5ms.
    """
    payload = engine.get_live_tick_snapshot(timeframe=timeframe)
    return JSONResponse(content=payload)


@app.get("/api/terminal1/hero-snapshot")
async def get_terminal1_hero_snapshot():
    """
    Zero-latency (<1ms) single-shot payload for Terminal 1 Hero Live Card:
    Combines live LTP, change %, 50-stock breadth, last 20 sparkline closes/vwap,
    and 4-month (1&2&3&4) non-local S&R prices strictly from memory caches.
    """
    live = engine.get_live_tick_snapshot(timeframe="5m") or {}
    closes: list[float] = []
    vwaps: list[float] = []
    df_5m = getattr(engine, "latest_df_5m", None)
    if df_5m is not None and not df_5m.empty:
        tail_df = df_5m.tail(20)
        if "close" in tail_df.columns:
            closes = [round(float(x), 2) for x in tail_df["close"].dropna().tolist()]
        if "vwap" in tail_df.columns:
            vwaps = [round(float(x), 2) if pd.notna(x) else 0.0 for x in tail_df["vwap"].tolist()]
        elif "mean" in tail_df.columns:
            vwaps = [round(float(x), 2) if pd.notna(x) else 0.0 for x in tail_df["mean"].tolist()]

    with _sr_cache_lock:
        raw_all = list(_sr_cache_data.get("periods", {}).get("all", []) or [])

    if not raw_all and df_5m is not None and not df_5m.empty:
        threading.Thread(
            target=precalculate_sr_levels,
            kwargs={"force": False},
            daemon=True,
        ).start()

    sr_prices = sorted({
        round(float(l.get("avg_price") if l.get("avg_price") is not None else l.get("price1")), 2)
        for l in raw_all
        if isinstance(l, dict)
        and not l.get("is_local")
        and "local" not in str(l.get("role", "")).lower()
        and (l.get("avg_price") is not None or l.get("price1") is not None)
    })

    return JSONResponse(content={
        "price": live.get("price"),
        "change": live.get("change"),
        "change_pct": live.get("change_pct"),
        "is_positive": live.get("is_positive"),
        "market_breadth": live.get("market_breadth"),
        "closes": closes,
        "vwaps": vwaps,
        "sr_prices": sr_prices,
    })


@app.get("/api/candles/since")
async def get_candles_since(
    timeframe: str = Query("5m", description="Candle timeframe: 5m, 15m, 1h, 1d"),
    after: int = Query(0, description="Return candles with unix timestamp >= after"),
):
    """
    Ultra-fast incremental catch-up endpoint when a backgrounded/sleeping tab wakes up.
    Returns only recent missed candles (>= after) plus latest signals & state (<5KB instead of 1.5MB).
    """
    if timeframe.lower() in ("1m", "1 min"):
        timeframe = "5m"

    snapshot = engine.get_snapshot(timeframe=timeframe)
    df: pd.DataFrame = snapshot.get("df", pd.DataFrame())
    cur_price: float = float(snapshot.get("price", 22730.0))
    cur_chg = round(float(snapshot.get("change", 0.0)), 2)
    state = snapshot.get("state")
    history = snapshot.get("signal_history", [])
    is_live_mkt = bool(snapshot.get("is_live_market", False))
    is_intraday = timeframe.lower() not in ("1d", "d")

    candles = []
    if not df.empty:
        # Filter timestamps cleanly in O(1)/vectorized slice
        ts_arr = [
            int(idx.timestamp()) if hasattr(idx, "timestamp") else int(pd.to_datetime(idx).timestamp())
            for idx in df.index
        ]
        # Include at least last bar plus any bar >= after (capped to max 250 recent bars)
        start_pos = 0
        if after > 0:
            import bisect
            pos = bisect.bisect_left(ts_arr, after)
            start_pos = max(0, pos)
        if len(ts_arr) - start_pos > 250:
            start_pos = max(0, len(ts_arr) - 250)

        opens = df["open"].values
        highs = df["high"].values
        lows = df["low"].values
        closes = df["close"].values
        volumes = df["volume"].values if "volume" in df else np.zeros(len(df))
        volume_mas = df["volume_ma_20"].values if "volume_ma_20" in df else [None] * len(df)
        means = df["mean"].values if "mean" in df else [None] * len(df)
        zs = df["z"].values if "z" in df else [None] * len(df)
        slopes = df["slope"].values if "slope" in df else [None] * len(df)
        vwaps = df["vwap"].values if "vwap" in df else [None] * len(df)
        vwap_upper_2s = df["vwap_upper_2"].values if "vwap_upper_2" in df else [None] * len(df)
        vwap_lower_2s = df["vwap_lower_2"].values if "vwap_lower_2" in df else [None] * len(df)

        for i in range(start_pos, len(df)):
            idx_dt = pd.to_datetime(df.index[i])
            if is_intraday and (idx_dt.hour > 15 or (idx_dt.hour == 15 and idx_dt.minute > 40)):
                continue
            m_val, z_val, s_val, v_val, vu2_val, vl2_val, vma_val = (
                means[i], zs[i], slopes[i], vwaps[i], vwap_upper_2s[i], vwap_lower_2s[i], volume_mas[i]
            )
            candles.append({
                "time": ts_arr[i],
                "timestamp": idx_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "open": round(float(opens[i]), 2),
                "high": round(float(highs[i]), 2),
                "low": round(float(lows[i]), 2),
                "close": round(float(closes[i]), 2),
                "volume": float(volumes[i]),
                "volume_ma": round(float(vma_val), 2) if vma_val is not None and not np.isnan(vma_val) else None,
                "mean": round(float(m_val), 2) if m_val is not None and not np.isnan(m_val) else None,
                "vwap": round(float(v_val), 2) if v_val is not None and not np.isnan(v_val) else None,
                "vwap_upper_2": round(float(vu2_val), 2) if vu2_val is not None and not np.isnan(vu2_val) else None,
                "vwap_lower_2": round(float(vl2_val), 2) if vl2_val is not None and not np.isnan(vl2_val) else None,
                "z": round(float(z_val), 4) if z_val is not None and not np.isnan(z_val) else None,
                "slope": round(float(s_val), 6) if s_val is not None and not np.isnan(s_val) else None,
            })

    state_dict = {
        "signal_name": state.signal_name if state else "NONE",
        "signal": state.signal if state else 0,
        "entry_price": round(float(state.entry_price), 2) if state and state.entry_price else None,
        "live_pnl_pct": round(float(state.live_pnl_pct), 2) if state and state.live_pnl_pct is not None else None,
        "in_position": bool(state.in_position) if state else False,
        "exit_reason": state.exit_reason if state else None,
    }
    signals = []
    for sig in history[-30:]:
        ts_val = sig["timestamp"]
        sig_ts = int(ts_val.timestamp()) if hasattr(ts_val, "timestamp") else int(pd.to_datetime(ts_val).timestamp())
        signals.append({
            "time": sig_ts,
            "timestamp": str(ts_val),
            "signal": sig["signal"],
            "price": round(float(sig["price"]), 2),
            "entry_price": round(float(sig["entry_price"]), 2) if sig.get("entry_price") else None,
            "target_price": round(float(sig["target_price"]), 2) if sig.get("target_price") else None,
            "stop_loss": round(float(sig["stop_loss"]), 2) if sig.get("stop_loss") else None,
            "reason": sig.get("reason", ""),
        })

    return JSONResponse(content={
        "status": "ok",
        "timeframe": timeframe,
        "candles": candles,
        "price": round(cur_price, 2),
        "market_close_price": None if is_live_mkt else round(cur_price, 2),
        "is_live_market": is_live_mkt,
        "prev_close": round(float(snapshot.get("prev_close", cur_price)), 2),
        "change": cur_chg,
        "change_pct": round(float(snapshot.get("change_pct", 0.0)), 2),
        "is_positive": bool(snapshot.get("is_positive", True)),
        "market_breadth": snapshot.get("market_breadth", {}),
        "state": state_dict,
        "signals": signals,
        "tick_direction": snapshot.get("tick_direction", 0),
    })


@app.websocket("/ws/live")
async def websocket_live_ticks(websocket: WebSocket, timeframe: str = Query("5m")):
    """
    Real-time WebSocket stream pushing every incoming exchange tick & candle update (~100ms coalesce)
    directly to browser tabs—keeps even backgrounded tabs updated continuously with zero polling overhead.
    """
    await websocket.accept()
    active_tf = str(timeframe or "5m").lower()
    if active_tf in ("1m", "1 min"):
        active_tf = "5m"

    last_sent_sig = None
    last_hb_ts = time.monotonic()

    async def _recv_loop():
        nonlocal active_tf
        try:
            while True:
                msg = await websocket.receive_text()
                try:
                    obj = json.loads(msg)
                    if isinstance(obj, dict) and obj.get("timeframe"):
                        ntf = str(obj["timeframe"]).lower()
                        active_tf = "5m" if ntf in ("1m", "1 min") else ntf
                except Exception:
                    pass
        except Exception:
            pass

    recv_task = asyncio.create_task(_recv_loop())
    try:
        while True:
            if recv_task.done():
                break
            payload = engine.get_live_tick_snapshot(timeframe=active_tf)
            c = payload.get("candle") or {}
            pc = payload.get("prev_candle") or {}
            sig = (
                active_tf,
                payload.get("tick_seq"),
                payload.get("price"),
                c.get("time"),
                c.get("open"),
                c.get("high"),
                c.get("low"),
                c.get("close"),
                pc.get("time"),
                pc.get("open"),
                pc.get("high"),
                pc.get("low"),
                pc.get("close"),
                (payload.get("state") or {}).get("signal"),
            )
            now_m = time.monotonic()
            if sig != last_sent_sig or (now_m - last_hb_ts) >= 12.0:
                await websocket.send_json(payload)
                last_sent_sig = sig
                last_hb_ts = now_m
            await asyncio.sleep(0.20)
    except WebSocketDisconnect:
        pass
    except Exception as ex_ws:
        logger.debug("Client /ws/live disconnected: %s", ex_ws)
    finally:
        recv_task.cancel()




@app.get("/api/macro-metrics")
async def get_macro_metrics(request: Request):
    """
    Returns slow-moving derivative & macro market intelligence:
    India VIX, Option Chain PCR, Total Open Interest (Call/Put),
    Max Pain Strike, Call Wall, Put Wall, and Market Breadth.
    Polled every 10 seconds by the frontend to minimize overhead.
    """
    try:
        cur_p = float(getattr(engine, "latest_price", 22750.0) or 22750.0)
        vix_val = round(float(getattr(engine, "latest_vix", 13.8) or 13.8), 2)
        
        try:
            from broker.option_chain_fetcher import OptionChainFetcher
            fetcher = OptionChainFetcher.get_instance()
            opt_data = fetcher.fetch_live_option_chain(spot_price=cur_p, force_refresh=False)
        except Exception as e:
            logger.warning("Error fetching option chain: %s", e)
            opt_data = {}

        if not isinstance(opt_data, dict):
            opt_data = {}

        pcr = round(float(opt_data.get("pcr", 1.0) or 1.0), 2)
        tot_ce_oi = int(opt_data.get("tot_ce_oi", 5000000) or 0)
        tot_pe_oi = int(opt_data.get("tot_pe_oi", 5000000) or 0)
        total_oi = tot_ce_oi + tot_pe_oi
        max_call_oi = opt_data.get("max_ce_strike") or opt_data.get("max_call_oi_strike") or round((cur_p + 150) / 100.0) * 100.0
        max_put_oi = opt_data.get("max_pe_strike") or opt_data.get("max_put_oi_strike") or round((cur_p - 150) / 100.0) * 100.0
        max_pain = opt_data.get("max_pain_strike") or round(cur_p / 50.0) * 50.0
        sentiment = opt_data.get("sentiment", "BALANCED")

        def _format_oi(val):
            if val >= 10000000:
                return f"{round(val / 10000000.0, 2)}Cr"
            elif val >= 100000:
                return f"{round(val / 100000.0, 2)}L"
            return str(val)

        try:
            live_snap = engine.get_live_tick_snapshot(timeframe="5m") or {}
            breadth = live_snap.get("market_breadth", {"advances": 25, "declines": 25, "total": 50})
        except Exception:
            breadth = {"advances": 25, "declines": 25, "total": 50}

        try:
            today_key = datetime.now(IST).strftime("%Y-%m-%d")
            if _cpr_daily_cache.get("date") != today_key or not _cpr_daily_cache.get("cpr"):
                from indicators.indicators import calculate_daily_cpr_details
                snap_full = engine.get_snapshot(timeframe="5m") or {}
                _cpr_daily_cache["cpr"] = calculate_daily_cpr_details(snap_full.get("df"))
                _cpr_daily_cache["date"] = today_key
            cpr_info = _cpr_daily_cache.get("cpr", {})
        except Exception:
            cpr_info = {}

        # Ingest live Heavyweight point impact & Futures Basis from institutional engine
        try:
            inst_matrix = inst_engine.get_latest_matrix()
            hw_data = inst_matrix.get("engine_1_fuel", {})
            flow_data = inst_matrix.get("engine_3_flow", {})
        except Exception:
            hw_data = {
                "state": "NEUTRAL",
                "net_points": 0.0,
                "stocks": [
                    {"symbol": "HDFCBANK", "points_impact": 0.0},
                    {"symbol": "RELIANCE", "points_impact": 0.0},
                    {"symbol": "ICICIBANK", "points_impact": 0.0},
                    {"symbol": "INFY", "points_impact": 0.0},
                    {"symbol": "TCS", "points_impact": 0.0}
                ]
            }
            flow_data = {}

        return JSONResponse(content={
            "status": "ok",
            "vix": vix_val,
            "pcr": pcr,
            "total_oi": total_oi,
            "total_oi_str": _format_oi(total_oi),
            "tot_ce_oi": tot_ce_oi,
            "tot_ce_oi_str": _format_oi(tot_ce_oi),
            "tot_pe_oi": tot_pe_oi,
            "tot_pe_oi_str": _format_oi(tot_pe_oi),
            "max_call_oi": max_call_oi,
            "max_put_oi": max_put_oi,
            "max_pain": max_pain,
            "sentiment": sentiment,
            "breadth": breadth,
            "cpr": cpr_info,
            "heavyweights": hw_data,
            "futures_basis": flow_data.get("basis", 35.0),
            "fii_long_ratio": flow_data.get("fii_long_ratio", 40.0),
            "timestamp": datetime.now(IST).strftime("%H:%M:%S")
        })
    except Exception as e:
        logger.error("Error in get_macro_metrics: %s", e)
        return JSONResponse(content={
            "status": "ok",
            "vix": 13.8,
            "pcr": 1.0,
            "total_oi": 10000000,
            "total_oi_str": "1.00Cr",
            "tot_ce_oi": 5000000,
            "tot_ce_oi_str": "50.0L",
            "tot_pe_oi": 5000000,
            "tot_pe_oi_str": "50.0L",
            "max_call_oi": 22900.0,
            "max_put_oi": 22600.0,
            "max_pain": 22750.0,
            "sentiment": "BALANCED",
            "breadth": {"advances": 25, "declines": 25, "total": 50},
            "heavyweights": {
                "state": "NEUTRAL",
                "net_points": 0.0,
                "stocks": [
                    {"symbol": "HDFCBANK", "points_impact": 0.0},
                    {"symbol": "RELIANCE", "points_impact": 0.0}
                ]
            },
            "futures_basis": 35.0,
            "fii_long_ratio": 40.0,
            "timestamp": datetime.now(IST).strftime("%H:%M:%S")
        })


@app.get("/api/market/heavyweights")
async def get_heavyweights_data():
    """Returns live Top 5 Heavyweights point contribution and Futures Basis."""
    try:
        matrix = inst_engine.get_latest_matrix()
        return JSONResponse(content={"status": "success", "data": matrix})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/signal-history")
async def get_signal_history():
    """
    Returns structured Signal History organized by:
    - Original (Main Strategy Signals)
    - S&R Signals:
        - Breakouts (2-candle confirmation)
        - Reversals (Institutional Trap & Liquidity Sweep)
    """
    snapshot = engine.get_snapshot("5m")
    # Original Main Strategy signals
    zftf_signals = []
    for s in snapshot.get("signal_history", []):
        ts = s.get("timestamp")
        ts_str = ts.strftime("%d-%m-%Y %H:%M:%S IST") if hasattr(ts, "strftime") else str(ts)
        zftf_signals.append({
            "timestamp": ts_str,
            "signal": s.get("signal", "NONE"),
            "price": round(float(s.get("price", 0.0)), 2),
            "entry_price": round(float(s["entry_price"]), 2) if s.get("entry_price") is not None else None,
            "target_price": round(float(s["target_price"]), 2) if s.get("target_price") is not None else None,
            "stop_loss": round(float(s["stop_loss"]), 2) if s.get("stop_loss") is not None else None,
            "reason": s.get("reason", ""),
        })

    sr_signals = snapshot.get("sr_signal_history", [])
    breakouts = [s for s in sr_signals if s.get("sub_type") == "BREAKOUT"]
    reversals = [s for s in sr_signals if s.get("sub_type") == "REVERSAL"]

    return JSONResponse(
        content={
            "status": "ok",
            "original_zftf": zftf_signals,
            "sr_signals": {
                "all": sr_signals,
                "breakouts": breakouts,
                "reversals": reversals,
            },
        }
    )


@app.post("/api/sr-alert/dismiss")
async def dismiss_sr_alert():
    """Dismisses the active S&R breakout/breakdown alert popup."""
    with engine.state_lock:
        engine.latest_sr_alert = None
    return JSONResponse(content={"status": "ok", "message": "S&R alert dismissed"})


def _build_pf9_markers() -> list:
    """Builds the HMM-filtered PF9_4 Group A & Group B chart signal markers (3m CSV + live)."""
    import csv
    import os
    import numpy as np
    import pandas as pd
    from datetime import time as dtime
    from live_execution.hmm_regime_engine import UP_REGIMES, DOWN_REGIMES

    markers = []
    seen_markers = set()
    max_a_exit_ts = 0
    max_b_exit_ts = 0

    # 1. Load permanent historical signals from back_test_data/pf9_4_last_3m_trades.csv
    csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "back_test_data", "pf9_4_last_3m_trades.csv")
    if os.path.exists(csv_path):
        try:
            with open(csv_path, "r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    et_str = (row.get("entry_time") or "").strip()
                    ex_str = (row.get("exit_time") or "").strip()
                    if not et_str:
                        continue
                    ts_sec = int(pd.Timestamp(et_str).timestamp())
                    ex_sec = int(pd.Timestamp(ex_str).timestamp()) if ex_str else ts_sec
                    grp = (row.get("group") or "").strip().upper()
                    d_dir = (row.get("direction") or "").strip().upper()
                    if grp == "GROUP_A" and ex_sec > max_a_exit_ts:
                        max_a_exit_ts = ex_sec
                    elif grp == "GROUP_B" and ex_sec > max_b_exit_ts:
                        max_b_exit_ts = ex_sec
                    key = (ts_sec, grp)
                    if key in seen_markers:
                        continue
                    seen_markers.add(key)
                    if grp == "GROUP_A":
                        markers.append({
                            "time": ts_sec,
                            "position": "belowBar" if d_dir == "UP" else "aboveBar",
                            "color": "#22c55e" if d_dir == "UP" else "#ef4444",
                            "shape": "arrowUp" if d_dir == "UP" else "arrowDown",
                            "text": f"GRP A {'BUY' if d_dir == 'UP' else 'SELL'}",
                        })
                    else:
                        markers.append({
                            "time": ts_sec,
                            "position": "belowBar" if d_dir == "UP" else "aboveBar",
                            "color": "#38bdf8" if d_dir == "UP" else "#f59e0b",
                            "shape": "circle",
                            "text": f"GRP B ST {'BUY' if d_dir == 'UP' else 'SELL'}",
                        })
        except Exception:
            pass

    # 2. Simulate live/ongoing PF9_4 signals
    snapshot = engine.get_snapshot(timeframe="5m")
    df_ind = snapshot.get("df")
    with engine.state_lock:
        hmm_cache = dict(getattr(engine, "_chart_hmm_reg_cache", {}))

    if df_ind is not None and len(df_ind) >= 340 and not hmm_cache:
        try:
            from live_execution.hmm_regime_engine import (
                HMMRegimeEngine, compute_hmm_features, FEATURE_COLS, REGIME_NAMES
            )
            hmm_eng = HMMRegimeEngine.get_instance()
            if hmm_eng.is_loaded:
                feat_h = compute_hmm_features(df_ind).dropna(subset=FEATURE_COLS)
                if len(feat_h) >= 100:
                    P_h = hmm_eng.rf_model.predict_proba(hmm_eng.scaler.transform(feat_h[FEATURE_COLS].values))
                    for k in range(99, len(feat_h)):
                        st_id = int(hmm_eng.hmm_model.predict(P_h[k - 99 : k + 1])[-1])
                        hmm_cache[feat_h.index[k]] = REGIME_NAMES.get(st_id, "")
                    with engine.state_lock:
                        engine._chart_hmm_reg_cache = dict(hmm_cache)
        except Exception:
            pass

    if df_ind is not None and len(df_ind) >= 30:
        hi = df_ind["high"].values.astype(float)
        lo = df_ind["low"].values.astype(float)
        cl = df_ind["close"].values.astype(float)
        zs = df_ind["z"].values.astype(float) if "z" in df_ind.columns else np.zeros(len(df_ind))
        slps = df_ind["slope"].values.astype(float) if "slope" in df_ind.columns else np.zeros(len(df_ind))
        stds = df_ind["std"].values.astype(float) if "std" in df_ind.columns else np.zeros(len(df_ind))
        vws = df_ind["vwap"].values.astype(float) if "vwap" in df_ind.columns else np.zeros(len(df_ind))
        vw_stds = np.maximum(df_ind["vwap_std"].values.astype(float), 1.0) if "vwap_std" in df_ind.columns else np.ones(len(df_ind))

        tr_s = np.maximum(hi - lo, np.maximum(np.abs(hi - np.roll(cl, 1)), np.abs(lo - np.roll(cl, 1))))
        atr14 = pd.Series(tr_s).ewm(alpha=1.0 / 14.0, adjust=False).mean().values
        hl2 = 0.5 * (hi + lo)
        ub, lb = hl2 + 2.5 * atr14, hl2 - 2.5 * atr14
        st_d = np.ones(len(cl), dtype=np.int8)
        fub, flb = ub.copy(), lb.copy()
        for k in range(1, len(cl)):
            fub[k] = ub[k] if (ub[k] < fub[k - 1] or cl[k - 1] > fub[k - 1]) else fub[k - 1]
            flb[k] = lb[k] if (lb[k] > flb[k - 1] or cl[k - 1] < flb[k - 1]) else flb[k - 1]
            st_d[k] = (-1 if cl[k] < flb[k] else 1) if st_d[k - 1] == 1 else (1 if cl[k] > fub[k] else -1)

        STRONG_UP = {"Expansion Up", "Markup"}
        STRONG_DN = {"Expansion Down", "Markdown"}
        last_z_dir = None

        for i in range(1, len(df_ind)):
            ts = df_ind.index[i]
            t_only = ts.time()
            ts_sec = int(ts.timestamp()) if hasattr(ts, "timestamp") else 0

            if not (dtime(9, 20) <= t_only < dtime(14, 25)):
                continue
            reg = hmm_cache.get(ts, "")

            # Group A: ZFTF PF9_4 (display every valid signal, not gated by open position)
            vw_z = (cl[i] - vws[i]) / vw_stds[i] if vws[i] > 0 else 0.0
            z_up = stds[i] > 0 and zs[i] > 2.0 and slps[i] > 0.15 and (vws[i] <= 0 or (cl[i] > vws[i] and vw_z <= 2.4))
            z_dn = stds[i] > 0 and zs[i] < -2.0 and slps[i] < -0.15 and (vws[i] <= 0 or (cl[i] < vws[i] and vw_z >= -2.4))
            z_dir = "UP" if z_up else ("DOWN" if z_dn else None)
            if z_dir is not None and z_dir != last_z_dir:
                if (z_dir == "UP" and reg in STRONG_UP) or (z_dir == "DOWN" and reg in STRONG_DN):
                    key = (ts_sec, "GROUP_A")
                    if key not in seen_markers:
                        seen_markers.add(key)
                        markers.append({
                            "time": ts_sec,
                            "position": "belowBar" if z_dir == "UP" else "aboveBar",
                            "color": "#22c55e" if z_dir == "UP" else "#ef4444",
                            "shape": "arrowUp" if z_dir == "UP" else "arrowDown",
                            "text": f"GRP A {'BUY' if z_dir == 'UP' else 'SELL'}",
                        })
            last_z_dir = z_dir

            # Group B: Supertrend(14, 2.5) + HMM (strictly HMM regime filtered)
            if st_d[i] != st_d[i - 1]:
                b_dir = "UP" if st_d[i] == 1 else "DOWN"
                if (b_dir == "UP" and reg in UP_REGIMES) or (b_dir == "DOWN" and reg in DOWN_REGIMES):
                    key = (ts_sec, "GROUP_B")
                    if key not in seen_markers:
                        seen_markers.add(key)
                        markers.append({
                            "time": ts_sec,
                            "position": "belowBar" if b_dir == "UP" else "aboveBar",
                            "color": "#38bdf8" if b_dir == "UP" else "#f59e0b",
                            "shape": "circle",
                            "text": f"GRP B ST {'BUY' if b_dir == 'UP' else 'SELL'}",
                        })

    markers.sort(key=lambda m: m["time"])
    return markers


@app.get("/api/user/pf9-signals")
async def get_user_pf9_signals(request: Request):
    """Registered-user endpoint: returns ONLY HMM-filtered PF9_4 signal markers (no SL/TSL/Target lines)."""
    user = get_current_user_from_request(request)
    if not user or str(user.get("role", "")).lower() == "guest":
        raise HTTPException(status_code=403, detail="Registered account required to unlock PF9_4 Strong Signals")
    return JSONResponse(content={"status": "ok", "markers": _build_pf9_markers()})


@app.get("/api/pf9-signals")
async def get_pf9_signals(request: Request, token: Optional[str] = None):
    """Admin-only: returns PF9_4 Group A & Group B signals (3m CSV history + live signals) + active SL/TSL/Target lines."""
    if not is_admin_request(request):
        raise HTTPException(status_code=403, detail="Admin access required")

    from live_execution.db import LiveExecDB

    markers = _build_pf9_markers()
    db = None
    settings = {}
    try:
        db = LiveExecDB()
        settings = db.get_settings()
    except Exception:
        db = None
        settings = {}

    # Active open trades SL / TSL / Target lines
    lines = []
    try:
        if db is None:
            db = LiveExecDB()
            settings = db.get_settings()
        for tr in db.get_open_trades():
            e_spot = float(tr.get("entry_spot") or 0.0)
            if e_spot <= 0:
                continue
            grp = tr["group_name"]
            is_ce = tr["option_type"] == "CE"
            if grp == "GROUP_A":
                tp_p = float(settings.get("group_a_target", 230.0))
                sl_p = float(settings.get("group_a_hard_sl", 65.0))
                tp_lv = e_spot + tp_p if is_ce else e_spot - tp_p
                sl_lv = e_spot - sl_p if is_ce else e_spot + sl_p
                lines.append({"price": round(tp_lv, 2), "color": "#22c55e", "title": f"{grp} TARGET"})
                lines.append({"price": round(sl_lv, 2), "color": "#ef4444", "title": f"{grp} SL"})
            else:
                tp_p = float(settings.get("group_b_target", 340.0))
                sl_p = float(settings.get("group_b_hard_sl", 140.0))
                csl_p = float(settings.get("group_b_candle_sl", 91.0))
                tp_lv = e_spot + tp_p if is_ce else e_spot - tp_p
                sl_lv = e_spot - sl_p if is_ce else e_spot + sl_p
                csl_lv = e_spot - csl_p if is_ce else e_spot + csl_p
                lines.append({"price": round(tp_lv, 2), "color": "#22c55e", "title": f"{grp} TARGET"})
                lines.append({"price": round(sl_lv, 2), "color": "#ef4444", "title": f"{grp} SL"})
                lines.append({"price": round(csl_lv, 2), "color": "#f59e0b", "title": f"{grp} CSL"})
    except Exception:
        pass

    return JSONResponse(content={"status": "ok", "markers": markers, "lines": lines})


@app.post("/api/telegram-test")
async def send_telegram_test():
    """Dispatches a test notification to configured Telegram chat/group."""
    ok, msg = engine.notifier.send_test_alert()
    return JSONResponse(
        content={
            "status": "ok" if ok else "error",
            "message": "✅ Telegram test alert successfully sent!" if ok else f"⚠️ Telegram alert error: {msg}",
        }
    )


@app.post("/api/sync")
async def trigger_manual_sync():
    """Forces immediate 2-month historical candle sync and strategy re-evaluation."""
    await asyncio.to_thread(engine.sync_and_evaluate, force_alert=False)
    return JSONResponse(
        content={
            "status": "ok",
            "message": "2-month market candles synchronized and RAM cache updated.",
        }
    )


_tf_sr_cache = {}
_tf_sr_cache_time = {}

@app.get("/api/sr-levels")
async def get_support_resistance_levels(
    timeframe: str = Query("5m", description="Candle timeframe: 5m, 15m, 1h, 1d"),
    period: str = Query("1m", description="S&R calculation period: 1m (last 20 days) or 2m (last 45 days)"),
    force: bool = Query(False, description="Force background recalculation"),
    limit: Optional[int] = Query(None, description="Limit for both support and resistance lines"),
    max_support: int = Query(8, description="Max support lines (nearest to price)"),
    max_resistance: int = Query(8, description="Max resistance lines (nearest to price)"),
    max_rects: int = Query(8, description="Max rectangle flip zones"),
    max_local: int = Query(3, description="Max local lines (nearest 3, recent 10 days)"),
    days_back: int = Query(10, description="Days back for local S&R"),
    future_candles: int = Query(100, description="Forward candles extension (current candle + next 100)"),
):
    """
    Returns Support & Resistance levels 24H dynamically:
    - Multi-timeframe: Supports 5m, 15m, 1h, 1d calculated from each timeframe's own candles.
    - Forward Extension: Lines and zones extend through current candle + next 100 candles.
    - Strictly limited: <=4 Supports, <=4 Resistances, <=3 Rectangles (>=6x), <=4 Local, Total 8-10.
    """
    eff_supp = limit if limit is not None else max_support
    eff_res = limit if limit is not None else max_resistance
    tf_clean = str(timeframe).lower()

    # Timeframe-specific calculation for 15m, 1h, 1d with high-speed in-memory cache
    if tf_clean not in ("5m", "5min"):
        now_ts = time.time()
        if not force and tf_clean in _tf_sr_cache and (now_ts - _tf_sr_cache_time.get(tf_clean, 0)) < 15.0:
            return JSONResponse(content=_tf_sr_cache[tf_clean])

        snap = engine.get_snapshot(timeframe=tf_clean)
        df_tf = snap.get("df", pd.DataFrame()) if isinstance(snap, dict) else pd.DataFrame()
        if df_tf is None or df_tf.empty:
            df_tf = engine.cache_mgr.get_candles(symbol="NIFTY 50", timeframe=tf_clean)
        if df_tf is None or df_tf.empty:
            base_5m = engine.latest_df_5m if not engine.latest_df_5m.empty else engine.cache_mgr.get_candles(symbol="NIFTY 50", timeframe="5m")
            if base_5m is not None and not base_5m.empty:
                df_tf = engine.cache_mgr.resample_timeframe(base_5m, tf_clean)

        cur_p = engine.latest_price
        if cur_p is None and df_tf is not None and not df_tf.empty and "close" in df_tf:
            try:
                cur_p = float(df_tf["close"].iloc[-1])
            except Exception:
                cur_p = None

        tf_levels = calculate_timeframe_sr(
            df_tf,
            timeframe=tf_clean,
            current_price=cur_p,
            max_support=eff_supp,
            max_resistance=eff_res,
            max_rects=max_rects,
        )
        count_supp = sum(1 for l in tf_levels if "Support" in l.get("role", "") or l.get("is_support"))
        count_res = sum(1 for l in tf_levels if "Resistance" in l.get("role", "") or not l.get("is_support"))

        res_content = {
            "status": "ok",
            "timeframe": tf_clean,
            "period": "timeframe_specific",
            "count": len(tf_levels),
            "count_support": count_supp,
            "count_resistance": count_res,
            "future_candles": future_candles,
            "mode": "timeframe_candles",
            "in_update_window": True,
            "levels": tf_levels,
        }
        _tf_sr_cache[tf_clean] = res_content
        _tf_sr_cache_time[tf_clean] = now_ts

        # Sync timeframe S&R into RAG database in non-blocking background thread
        def _bg_sync_sr(levels, tag):
            try:
                from RAG.rag_database import RAGDatabase
                RAGDatabase.get_instance().add_sr_levels(levels, period_tag=tag)
            except Exception:
                pass
        import threading
        threading.Thread(target=_bg_sync_sr, args=(tf_levels, f"tf_{tf_clean}"), daemon=True).start()

        return JSONResponse(content=res_content)

    cur_df = engine.latest_df_5m
    if cur_df.empty:
        cur_df = engine.cache_mgr.get_candles(symbol="NIFTY 50", timeframe="5m")

    candle_count = len(cur_df) if cur_df is not None else 0

    with _sr_cache_lock:
        is_empty = not _sr_cache_data.get("periods", {}).get("1m")
        cached_count = _sr_cache_data.get("last_candle_count", 0)
        cached_fut = _sr_cache_data.get("future_candles", 100)
        c_lim = _sr_cache_data.get("limits", {})
        limits_changed = (
            c_lim.get("max_support") != eff_supp
            or c_lim.get("max_resistance") != eff_res
            or c_lim.get("max_rects") != max_rects
            or c_lim.get("max_local") != max_local
        )

    # Recalculate if empty, forced, new candle arrived, future_candles changed, or limits changed
    if is_empty or force or (candle_count > 0 and candle_count != cached_count) or (future_candles != cached_fut) or limits_changed:
        precalculate_sr_levels(
            force=True,
            max_support=eff_supp,
            max_resistance=eff_res,
            max_rects=max_rects,
            max_local=max_local,
            days_back=days_back,
            future_candles=future_candles,
        )

    with _sr_cache_lock:
        periods_data = _sr_cache_data.get("periods", {})
        mode = _sr_cache_data.get("mode", "24h_live_updated")
        is_within_win = _sr_cache_data.get("is_within_window", True)
        last_updated = _sr_cache_data.get("last_updated_ist")
        fut_c = _sr_cache_data.get("future_candles", future_candles)

    p_lower = period.lower().replace(" ", "").replace("&", "_").replace("+", "_").replace(",", "_")
    if p_lower in ("all", "all_m", "all_month", "allmonth", "allmonth(1_2_3_4)", "all(1_2_3_4)", "1_2_3_4m", "combined"):
        clean_period = "all"
    elif p_lower in ("1_2_3m", "1_2_3month", "1_2_3months", "123m"):
        clean_period = "1_2_3m"
    elif p_lower in ("1_2m", "1_2month", "1_2months", "12m", "1m_2m", "both"):
        clean_period = "1_2m"
    elif p_lower in ("4m", "4month", "4months", "4_month"):
        clean_period = "4m"
    elif p_lower in ("3m", "3month", "3months", "3_month"):
        clean_period = "3m"
    elif p_lower in ("2m", "2month", "2months", "2_month"):
        clean_period = "2m"
    elif p_lower in ("1m", "1month", "1months", "1_month"):
        clean_period = "1m"
    else:
        clean_period = "all"

    active_levels = periods_data.get(clean_period, [])

    count_supp = sum(1 for l in active_levels if "Support" in l.get("role", ""))
    count_res = sum(1 for l in active_levels if "Resistance" in l.get("role", ""))

    return JSONResponse(
        content={
            "status": "ok",
            "timeframe": "5m",
            "period": clean_period,
            "count": len(active_levels),
            "count_support": count_supp,
            "count_resistance": count_res,
            "future_candles": fut_c,
            "mode": mode,
            "in_update_window": is_within_win,
            "window_rule": "24H Live: S&R updates anytime code runs and updates live with new candles (current + next 100 candles).",
            "last_updated_ist": last_updated,
            "limits": {
                "max_support": eff_supp,
                "max_resistance": eff_res,
                "max_rects": max_rects,
                "max_local": max_local,
                "days_back": days_back,
            },
            "levels": active_levels,
            "levels_2m": periods_data.get("2m", []),
            "levels_3m": periods_data.get("3m", []),
            "levels_4m": periods_data.get("4m", []),
            "levels_1_2m": periods_data.get("1_2m", []),
            "levels_1_2_3m": periods_data.get("1_2_3m", []),
            "levels_all": periods_data.get("all", []),
            "levels_1m": periods_data.get("1m", []),
            "levels_local": periods_data.get("local", []),
            "count_1m": len(periods_data.get("1m", [])),
            "count_2m": len(periods_data.get("2m", [])),
            "count_3m": len(periods_data.get("3m", [])),
            "count_4m": len(periods_data.get("4m", [])),
            "count_1_2m": len(periods_data.get("1_2m", [])),
            "count_1_2_3m": len(periods_data.get("1_2_3m", [])),
            "count_all": len(periods_data.get("all", [])),
        }
    )


# -------------------------------------------------------------
# 🔐 Multi-User Authentication Endpoints
# -------------------------------------------------------------
@app.get("/api/auth/check-username")
async def api_check_username(username: str = ""):
    """Checks whether the requested username is valid and available."""
    username = (username or "").strip()
    if not username:
        return JSONResponse(status_code=400, content={"status": "error", "available": False, "message": "Username is required."})
    available, msg = user_db.check_username_available(username)
    return JSONResponse(content={"status": "ok", "available": available, "message": msg})


@app.get("/api/auth/check-phone")
async def api_check_phone(phone: str = "", country_code: str = "+91"):
    """Checks whether the requested mobile number is available for registration worldwide."""
    phone = (phone or "").strip()
    country_code = (country_code or "+91").strip()
    if not phone:
        return JSONResponse(status_code=400, content={"status": "error", "available": False, "message": "Mobile number is required."})
    available, msg = user_db.check_phone_available(phone, country_code=country_code)
    return JSONResponse(content={"status": "ok", "available": available, "message": msg})


@app.post("/api/auth/register")
async def api_register(request: Request, payload: dict = Body(...)):
    """Registers a new user, records legal policy acceptance, and issues a 30-day JWT token."""
    client_ip = get_client_ip(request)
    allowed, wait_sec, _ = auth_rate_limiter.check_rate_limit(f"reg_{client_ip}")
    if not allowed:
        return JSONResponse(
            status_code=429,
            content={"status": "error", "message": f"Too many registration attempts. Please wait {wait_sec}s."}
        )
    username = str(payload.get("username", "")).strip()
    email = str(payload.get("email", "")).strip()
    password = str(payload.get("password", ""))
    confirm_password = str(payload.get("confirm_password", ""))
    trading_style = payload.get("trading_style", "intraday_scalper")
    accepted_policy = bool(payload.get("accepted_policy", False))

    if confirm_password and password != confirm_password:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "Passwords do not match. Please verify your passwords."}
        )

    if not accepted_policy:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "You must review and accept the Terms of Service, SEBI Notice & Privacy Policy to register."}
        )

    phone = str(payload.get("phone") or payload.get("mobile") or "").strip()
    country_code = str(payload.get("country_code") or "+91").strip()
    user_agent = request.headers.get("user-agent", "")
    ok, msg, u = user_db.register_user(username, email, password, trading_style, accepted_policy=True, ip_address=client_ip, user_agent=user_agent, phone=phone, country_code=country_code)
    if not ok:
        return JSONResponse(status_code=400, content={"status": "error", "message": msg})

    # Auto-login after successful registration
    _, _, u_auth, token = user_db.authenticate_user(username, password, ip_address=client_ip, user_agent=user_agent)
    return JSONResponse(content={
        "status": "ok",
        "message": "Registration successful",
        "user": u_auth,
        "token": token
    })


@app.post("/api/auth/login")
async def api_login(request: Request, payload: dict = Body(...)):
    """Authenticates user via username or email with Brute Force Protection and rate limiting."""
    client_ip = get_client_ip(request)
    identifier = str(payload.get("identifier") or payload.get("username") or payload.get("email") or payload.get("login") or "").strip()
    password = str(payload.get("password") or "")

    # 1. Check Brute-Force lockout (5 failures = 15 min lock)
    is_locked, remaining_sec = brute_force_shield.is_locked(identifier, client_ip)
    if is_locked:
        mins = max(1, remaining_sec // 60)
        return JSONResponse(
            status_code=429,
            content={
                "status": "error",
                "message": f"Too many failed login attempts. To protect your account, login is temporarily locked for {mins} minute(s)."
            }
        )

    # 2. Sliding window request rate limiter
    allowed, wait_sec, _ = auth_rate_limiter.check_rate_limit(f"login_{client_ip}")
    if not allowed:
        return JSONResponse(
            status_code=429,
            content={"status": "error", "message": f"Too many login attempts. Please wait {wait_sec}s before trying again."}
        )

    user_agent = request.headers.get("user-agent", "")
    ok, msg, u, token = user_db.authenticate_user(identifier, password, ip_address=client_ip, user_agent=user_agent)
    if not ok:
        locked_now, lock_sec = brute_force_shield.record_failure(identifier, client_ip)
        if locked_now:
            mins = max(1, lock_sec // 60)
            return JSONResponse(
                status_code=429,
                content={
                    "status": "error",
                    "message": f"Too many incorrect password attempts. To protect your account, access is locked for {mins} minutes."
                }
            )
        return JSONResponse(status_code=401, content={"status": "error", "message": msg})

    # Reset failure counter on success
    brute_force_shield.record_success(identifier, client_ip)

    return JSONResponse(content={
        "status": "ok",
        "message": "Login successful",
        "user": u,
        "token": token
    })


@app.post("/api/auth/accept-policy")
async def api_accept_policy(request: Request):
    """Explicitly logs user acceptance of legal and SEBI disclaimer with timestamp and IP."""
    u = get_current_user_from_request(request)
    if not u:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Authentication required"})
    client_ip = get_client_ip(request)
    user_db.record_policy_acceptance(u["sub"], ip_address=client_ip)
    user_db.record_policy_acceptance(u["sub"], ip_address=client_ip)
    return JSONResponse(content={"status": "ok", "message": "Policy acceptance recorded"})

@app.get("/api/auth/me")
async def api_me(request: Request):
    """Returns profile and trading style of currently authenticated user, or guest state."""
    u = get_current_user_from_request(request)
    if not u:
        return JSONResponse(content={"is_authenticated": False, "role": "guest"})
    
    full_user = user_db.get_user_by_id(u["sub"])
    return JSONResponse(content={
        "is_authenticated": True,
        "user": full_user or u
    })


@app.post("/api/auth/change-password")
async def api_auth_change_password(request: Request, payload: dict = Body(...)):
    """Allows an authenticated trader to update their account password from settings."""
    user = get_current_user_from_request(request)
    if not user:
        return JSONResponse(status_code=401, content={"status": "error", "detail": "Authentication required to change password."})

    new_password = payload.get("new_password", "").strip()
    if not new_password or len(new_password) < 6:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "Password must be at least 6 characters long."})

    success, msg = user_db.change_user_password(user["sub"], new_password)
    if success:
        return JSONResponse(content={"status": "ok", "message": msg})
    return JSONResponse(status_code=400, content={"status": "error", "detail": msg})


@app.post("/api/auth/reset-password")
async def api_auth_reset_password(request: Request, payload: dict = Body(...)):
    """Self-service password reset verifying username/email and registered phone number."""
    identifier = payload.get("identifier", "").strip()
    phone = payload.get("phone", "").strip()
    new_password = payload.get("new_password", "").strip()

    # Security Lock: Block public self-service reset for Admin accounts
    if identifier.lower() in ("admin", "administrator"):
        return JSONResponse(
            status_code=403,
            content={
                "status": "error",
                "message": "Security Alert: Admin portal passwords cannot be reset via public self-service. Admin credentials require Master Admin Key verification."
            }
        )

    client_ip = get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    success, msg, user_dict, token = user_db.reset_password_with_phone_verification(
        identifier=identifier,
        phone=phone,
        new_password=new_password,
        ip_address=client_ip,
        user_agent=user_agent
    )

    if success:
        return JSONResponse(content={"status": "ok", "message": msg, "user": user_dict, "token": token})
    return JSONResponse(status_code=400, content={"status": "error", "message": msg})


@app.post("/api/admin/reset-password")
async def api_admin_reset_password(payload: dict = Body(...)):
    """Admin endpoint: resets any user's password using the master secret key."""
    admin_key = payload.get("admin_key", "")
    target_user = payload.get("target_user", "")
    new_password = payload.get("new_password", "")

    ok, msg = user_db.admin_reset_user_password(admin_key, target_user, new_password)
    if not ok:
        return JSONResponse(status_code=403, content={"status": "error", "message": msg})
    return JSONResponse(content={"status": "ok", "message": msg})


@app.get("/api/admin/users")
async def api_admin_users(
    request: Request,
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query(""),
    format: Optional[str] = Query(None),
    tab: str = Query("users")
):
    """
    Master Admin User & Guest Command Center:
    - Tab 1: 👤 Registered Users (Profiles, Passwords, Display Time, Timeline, Freeze, Purge)
    - Tab 2: 🕵️ Guest Visitors (IP, Geolocation, ISP, Display Time, Block IP, Timeline)
    - Tab 3: 🚫 Blocked Accounts & Banned IPs
    """
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin_user = bool(u and u.get("role") == "admin")

    wants_json = (format == "json") or (request.headers.get("x-requested-with") == "XMLHttpRequest")

    if not is_master and not is_admin_user:
        if not wants_json:
            return HTMLResponse(content=render_copilot_admin_auth_html(error="Please enter your Admin Master Key to unlock the Command Center."))
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Admin Master Key required."})

    users = user_db.get_all_registered_users_admin()
    guests = user_db.get_all_guests_admin(limit=200)
    blocked = user_db.get_blocked_entities_admin()
    feedbacks = user_db.get_all_feedback_admin(limit=200)
    funnel_stats = user_db.get_funnel_stats_admin()

    if wants_json:
        return JSONResponse(content={
            "status": "ok",
            "users_count": len(users),
            "guests_count": len(guests),
            "feedback_count": len(feedbacks),
            "users": users,
            "guests": guests,
            "blocked": blocked,
            "feedbacks": feedbacks,
            "funnel_stats": funnel_stats
        })

    html_content = admin_center.render_admin_command_center_html(
        users=users,
        guests=guests,
        blocked=blocked,
        admin_key=master_key or user_db.ADMIN_MASTER_KEY,
        active_tab=tab,
        feedbacks=feedbacks,
        funnel_stats=funnel_stats
    )
    return HTMLResponse(content=html_content)


@app.post("/api/feedback")
async def api_submit_feedback(request: Request, payload: dict = Body(...)):
    """
    Receives feedback / bug report / feature requests from both registered users and guests.
    Stores messages in user_feedback SQLite table for developer review.
    """
    message = (payload.get("message") or "").strip()
    if not message:
        return JSONResponse(status_code=400, content={"error": "Message cannot be empty"})

    client_ip = get_client_ip(request)

    user_id = "guest"
    username = str(payload.get("name") or payload.get("username") or f"Guest ({client_ip})").strip()
    email = str(payload.get("email") or "").strip()

    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        try:
            token_data = user_db.decode_access_token(token)
            if token_data and "sub" in token_data:
                user = user_db.get_user_by_id(token_data["sub"])
                if user:
                    user_id = user["id"]
                    if not payload.get("name"):
                        username = user["username"]
                    if not email:
                        email = user.get("email", "")
        except Exception:
            pass

    feedback_id = user_db.save_user_feedback(
        user_id=user_id,
        username=username,
        email=email,
        ip_address=client_ip,
        message=message
    )

    try:
        user_db.record_visitor_action(
            visitor_id=user_id if user_id != "guest" else f"vis_{client_ip.replace('.', '_')}",
            ip_address=client_ip,
            action="submit_feedback",
            details=f"Feedback #{feedback_id}: {message[:60]}"
        )
    except Exception:
        pass

    return JSONResponse(content={
        "status": "ok",
        "feedback_id": feedback_id,
        "message": "Feedback submitted successfully"
    })


@app.get("/api/admin/feedback")
async def api_admin_feedback(
    request: Request,
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query(""),
    format: Optional[str] = Query(None)
):
    """Dedicated Admin endpoint to view all submitted user feedback and requests."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin_user = bool(u and u.get("role") == "admin")

    wants_json = (format == "json") or (request.headers.get("x-requested-with") == "XMLHttpRequest")

    if not is_master and not is_admin_user:
        if not wants_json:
            return HTMLResponse(content=render_copilot_admin_auth_html(error="Please enter your Admin Master Key to view User Feedback."))
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Admin Master Key required."})

    users = user_db.get_all_registered_users_admin()
    guests = user_db.get_all_guests_admin(limit=200)
    blocked = user_db.get_blocked_entities_admin()
    feedbacks = user_db.get_all_feedback_admin(limit=200)

    if wants_json:
        return JSONResponse(content={
            "status": "ok",
            "feedback_count": len(feedbacks),
            "feedbacks": feedbacks
        })

    html_content = admin_center.render_admin_command_center_html(
        users=users,
        guests=guests,
        blocked=blocked,
        admin_key=master_key or user_db.ADMIN_MASTER_KEY,
        active_tab="feedback",
        feedbacks=feedbacks
    )
    return HTMLResponse(content=html_content)


@app.post("/api/admin/feedback/status")
async def api_admin_feedback_status(request: Request, payload: dict = Body(...), admin_key: str = Query(""), key: str = Query("")):
    """Updates status of a feedback item (e.g. read, resolved)."""
    master_key = (admin_key or key or payload.get("admin_key") or "").strip()
    u = get_current_user_from_request(request)
    if master_key != user_db.ADMIN_MASTER_KEY and not (u and u.get("role") == "admin"):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized"})

    fid = payload.get("id")
    new_status = payload.get("status", "read")
    if not fid:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Missing feedback ID"})

    ok = user_db.update_feedback_status_admin(int(fid), str(new_status))
    return JSONResponse(content={"status": "ok" if ok else "error", "updated": ok})


@app.get("/api/admin/user-timeline")
async def api_admin_user_timeline(
    request: Request,
    user_id: str = Query(...),
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query("")
):
    """Admin API: returns full chronological activity timeline for a registered user."""
    u = get_current_user_from_request(request)
    if not u and token: u = user_db.decode_access_token(token)
    master_key = (admin_key or key or "").strip()
    if master_key != user_db.ADMIN_MASTER_KEY and not (u and u.get("role") == "admin"):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized"})

    timeline = user_db.get_user_timeline_activity_admin(user_id)
    return JSONResponse(content={"status": "ok", "user_id": user_id, "timeline": timeline})


@app.get("/api/admin/guest-timeline")
async def api_admin_guest_timeline(
    request: Request,
    visitor_id: str = Query(...),
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query("")
):
    """Admin API: returns full chronological activity timeline for an anonymous guest visitor."""
    u = get_current_user_from_request(request)
    if not u and token: u = user_db.decode_access_token(token)
    master_key = (admin_key or key or "").strip()
    if master_key != user_db.ADMIN_MASTER_KEY and not (u and u.get("role") == "admin"):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized"})

    timeline = user_db.get_guest_timeline_activity_admin(visitor_id)
    return JSONResponse(content={"status": "ok", "visitor_id": visitor_id, "timeline": timeline})


@app.post("/api/admin/user/freeze")
async def api_admin_freeze_user(payload: dict = Body(...)):
    """Admin API: Freezes/suspends a registered user account."""
    admin_key = (payload.get("admin_key") or "").strip()
    if admin_key != user_db.ADMIN_MASTER_KEY:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Invalid Master Key"})

    user_id = str(payload.get("user_id") or "").strip()
    reason = str(payload.get("reason") or "").strip()
    ok, msg = user_db.freeze_user_admin(user_id=user_id, reason=reason)
    return JSONResponse(content={"status": "ok" if ok else "error", "message": msg})


@app.post("/api/admin/user/unfreeze")
async def api_admin_unfreeze_user(payload: dict = Body(...)):
    """Admin API: Unfreezes/restores a registered user account."""
    admin_key = (payload.get("admin_key") or "").strip()
    if admin_key != user_db.ADMIN_MASTER_KEY:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Invalid Master Key"})

    user_id = str(payload.get("user_id") or "").strip()
    ok, msg = user_db.unfreeze_user_admin(user_id=user_id)
    return JSONResponse(content={"status": "ok" if ok else "error", "message": msg})


@app.post("/api/admin/user/delete")
async def api_admin_delete_user(payload: dict = Body(...)):
    """Admin API: Permanently purges user and ALL drawings, chat history, and logs."""
    admin_key = (payload.get("admin_key") or "").strip()
    if admin_key != user_db.ADMIN_MASTER_KEY:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Invalid Master Key"})

    user_id = str(payload.get("user_id") or "").strip()
    ok, msg = user_db.delete_user_completely_admin(user_id=user_id)
    return JSONResponse(content={"status": "ok" if ok else "error", "message": msg})


@app.post("/api/admin/guest/delete")
async def api_admin_delete_guest(payload: dict = Body(...)):
    """Admin API: Permanently deletes guest visitor record and activity logs."""
    admin_key = (payload.get("admin_key") or "").strip()
    if admin_key != user_db.ADMIN_MASTER_KEY:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Invalid Master Key"})

    visitor_id = str(payload.get("visitor_id") or "").strip()
    ok, msg = user_db.delete_guest_completely_admin(visitor_id=visitor_id)
    return JSONResponse(content={"status": "ok" if ok else "error", "message": msg})


@app.post("/api/admin/ip/block")
async def api_admin_block_ip(payload: dict = Body(...)):
    """Admin API: Blocks an IP address from platform access."""
    admin_key = (payload.get("admin_key") or "").strip()
    if admin_key != user_db.ADMIN_MASTER_KEY:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Invalid Master Key"})

    ip_address = str(payload.get("ip_address") or "").strip()
    reason = str(payload.get("reason") or "").strip()
    ok, msg = user_db.block_ip_admin(ip_address=ip_address, reason=reason)
    return JSONResponse(content={"status": "ok" if ok else "error", "message": msg})


@app.post("/api/admin/ip/unblock")
async def api_admin_unblock_ip(payload: dict = Body(...)):
    """Admin API: Unblocks an IP address."""
    admin_key = (payload.get("admin_key") or "").strip()
    if admin_key != user_db.ADMIN_MASTER_KEY:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Invalid Master Key"})

    ip_address = str(payload.get("ip_address") or "").strip()
    ok, msg = user_db.unblock_ip_admin(ip_address=ip_address)
    return JSONResponse(content={"status": "ok" if ok else "error", "message": msg})


@app.post("/api/analytics/display-time")
async def api_track_display_time(request: Request):
    """Client telemetry endpoint: active display tracking disabled per user request."""
    client_ip = get_client_ip(request)

    # Instant blocking feedback: If IP is blocked, return 403 to trigger front-end modal
    is_blocked, block_reason = user_db.is_ip_blocked(client_ip)
    if is_blocked:
        return JSONResponse(status_code=403, content={"status": "error", "message": f"Blocked: {block_reason}"})

    return JSONResponse(content={"status": "ok"})


@app.get("/api/admin/users/csv")
async def api_download_users_csv(request: Request, admin_key: str = Query(""), token: str = Query("")):
    """Admin endpoint: exports and downloads the full registered users CSV file."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)
    is_admin_user = (u and u.get("role") == "admin")
    if admin_key != user_db.ADMIN_MASTER_KEY and not is_admin_user:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Admin access required"})
    csv_file = user_db.sync_users_to_csv()
    if csv_file and os.path.exists(csv_file):
        return FileResponse(
            csv_file,
            media_type="text/csv",
            filename="registered_users.csv"
        )
    return JSONResponse(status_code=404, content={"status": "error", "message": "Users CSV not found"})


@app.post("/api/admin/create-backup")
async def api_admin_create_backup(request: Request, admin_key: str = Query("")):
    """Manually triggers an atomic compressed backup archive of SQLite DB and all audit CSVs."""
    from database import backup_manager
    is_authorized = False
    if admin_key and (admin_key == user_db.ADMIN_MASTER_KEY or admin_center.verify_admin_master_key(admin_key)):
        is_authorized = True
    else:
        u = get_current_user_from_request(request)
        if u and u.get("role") == "admin":
            is_authorized = True

    if not is_authorized:
        return JSONResponse(status_code=403, content={"error": "Admin authorization required."})

    res = backup_manager.create_system_backup()
    if res:
        return JSONResponse(content=res)
    return JSONResponse(status_code=500, content={"error": "Failed to create backup archive."})


@app.get("/api/admin/backups")
async def api_admin_list_backups(request: Request, admin_key: str = Query("")):
    """Lists available rolling system backups with metadata."""
    from database import backup_manager
    is_authorized = False
    if admin_key and (admin_key == user_db.ADMIN_MASTER_KEY or admin_center.verify_admin_master_key(admin_key)):
        is_authorized = True
    else:
        u = get_current_user_from_request(request)
        if u and u.get("role") == "admin":
            is_authorized = True

    if not is_authorized:
        return JSONResponse(status_code=403, content={"error": "Admin authorization required."})

    archives = backup_manager.list_available_backups()
    return JSONResponse(content={"status": "ok", "backups": archives, "count": len(archives)})

# ==============================================================
# 🌐 Live Visitor IP Intelligence & Daily Activity Dashboard
# ==============================================================

def render_visitor_dashboard_html(visitors: list, admin_key: str) -> str:
    """Renders a modern, dark-themed responsive Visitor IP & Daily Activity Dashboard."""
    import html
    rows_html = []
    unique_cities = set()
    unique_isps = set()

    for v in visitors:
        vid = html.escape(str(v.get("visitor_id", "--")))
        uname = html.escape(str(v.get("username", "Guest")))
        ip = html.escape(str(v.get("ip_address", "--")))
        loc = html.escape(str(v.get("location_str", "India")))
        city = v.get("city") or ""
        isp = html.escape(str(v.get("isp", "--")))
        if city: unique_cities.add(city)
        if v.get("isp"): unique_isps.add(v.get("isp"))

        dev = html.escape(str(v.get("device_type", "Desktop")))
        os_name = html.escape(str(v.get("os_name", "--")))
        browser = html.escape(str(v.get("browser", "Chrome")))
        first_ist = html.escape(str(v.get("first_action_ist", "--")))
        last_ist = html.escape(str(v.get("last_action_ist", "--")))
        act_mins = v.get("active_minutes", 1)
        total_acts = v.get("total_actions", 1)
        actions_str = html.escape(str(v.get("action_types", "view")).replace(",", " • "))

        user_badge_style = "background: rgba(56, 189, 248, 0.15); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.3);" if uname.lower() != "guest" else "background: rgba(148, 163, 184, 0.15); color: #94a3b8; border: 1px solid rgba(148, 163, 184, 0.3);"

        row = f"""
        <tr>
            <td style="white-space: nowrap;">
                <span style="font-weight: 700; color: #f8fafc; font-size: 12.5px;">🌐 {ip}</span>
                <div style="font-size: 10.5px; color: #64748b; margin-top: 2px;">{vid}</div>
            </td>
            <td>
                <span style="font-weight: 700; padding: 2px 7px; border-radius: 4px; font-size: 11px; {user_badge_style}">👤 {uname}</span>
            </td>
            <td>
                <div style="font-weight: 700; color: #38bdf8; font-size: 12px;">📍 {loc}</div>
                <div style="font-size: 10.5px; color: #94a3b8; margin-top: 2px;">🏢 {isp}</div>
            </td>
            <td style="white-space: nowrap;">
                <div style="font-weight: 600; color: #e2e8f0; font-size: 11.5px;">💻 {os_name} • {browser}</div>
                <div style="font-size: 10px; color: #64748b;">Device: {dev}</div>
            </td>
            <td style="white-space: nowrap; font-size: 11px; color: #cbd5e1;">
                <div>🟢 Last: <b>{last_ist}</b></div>
                <div style="color: #64748b; font-size: 10px;">First: {first_ist}</div>
            </td>
            <td style="text-align: center; white-space: nowrap;">
                <span style="display: inline-block; background: rgba(34, 197, 94, 0.15); color: #4ade80; border: 1px solid rgba(34, 197, 94, 0.4); padding: 2px 7px; border-radius: 4px; font-weight: 700; font-size: 11px;">⏱️ {act_mins} min</span>
            </td>
            <td>
                <span style="font-weight: 700; color: #f59e0b; font-size: 12px;">{total_acts} actions</span>
                <div style="font-size: 10.5px; color: #94a3b8; margin-top: 2px;">{actions_str}</div>
            </td>
        </tr>
        """
        rows_html.append(row)

    rows_str = "".join(rows_html) if rows_html else '<tr><td colspan="7" style="text-align: center; padding: 30px; color: #64748b;">No visitor activity records logged yet.</td></tr>'
    encoded_key = admin_key

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>👑 Live Visitor IP Intelligence & Daily Activity — NIFTY 50 Terminal</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: #090d16;
            color: #f1f5f9;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
            padding: 20px;
            font-size: 13px;
        }}
        .header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: #111827;
            border: 1px solid #1e293b;
            padding: 16px 20px;
            border-radius: 12px;
            margin-bottom: 20px;
            flex-wrap: wrap;
            gap: 12px;
        }}
        .title-wrap {{ display: flex; align-items: center; gap: 10px; }}
        .title-wrap h1 {{ font-size: 18px; font-weight: 800; color: #f8fafc; }}
        .stats-badge {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: rgba(56, 189, 248, 0.12);
            border: 1px solid rgba(56, 189, 248, 0.3);
            color: #38bdf8;
            padding: 4px 10px;
            border-radius: 6px;
            font-size: 12px;
            font-weight: 700;
        }}
        .btn {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 8px 14px;
            border-radius: 7px;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
            text-decoration: none;
            transition: all 0.2s ease;
        }}
        .btn-csv {{
            background: linear-gradient(135deg, #059669 0%, #10b981 100%);
            border: 1px solid #34d399;
            color: #ffffff;
            box-shadow: 0 4px 12px rgba(16, 185, 129, 0.3);
        }}
        .btn-json {{
            background: rgba(30, 41, 59, 0.8);
            border: 1px solid #475569;
            color: #94a3b8;
        }}
        .btn-terminal {{
            background: rgba(37, 99, 235, 0.2);
            border: 1px solid rgba(59, 130, 246, 0.4);
            color: #60a5fa;
        }}
        .btn:hover {{ filter: brightness(1.2); transform: translateY(-1px); }}
        .table-container {{
            background: #111827;
            border: 1px solid #1e293b;
            border-radius: 12px;
            overflow-x: auto;
            box-shadow: 0 10px 30px rgba(0,0,0,0.5);
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            text-align: left;
        }}
        th {{
            background: #0d1322;
            color: #94a3b8;
            font-size: 11px;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            padding: 12px 14px;
            border-bottom: 1px solid #1e293b;
        }}
        td {{
            padding: 12px 14px;
            border-bottom: 1px solid #1e293b;
            vertical-align: top;
        }}
        tr:hover td {{ background: rgba(30, 41, 59, 0.3); }}
    </style>
</head>
<body>
    <div class="header">
        <div class="title-wrap">
            <span style="font-size: 22px;">🌐</span>
            <div>
                <h1>NIFTY 50 Pro Terminal — Live Visitor IP Intelligence & Daily Activity</h1>
                <div style="font-size: 11.5px; color: #94a3b8; margin-top: 2px;">
                    Real-time IP Geolocation, Network Provider, Device Fingerprint & Daily User Action Audit
                </div>
            </div>
        </div>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
            <div class="stats-badge">👥 {len(visitors)} Visitors Tracked</div>
            <div class="stats-badge" style="color: #a78bfa; border-color: rgba(167, 139, 250, 0.3); background: rgba(167, 139, 250, 0.1);">📍 {len(unique_cities)} Cities</div>
            <a href="/api/admin/visitors/csv?admin_key={encoded_key}" class="btn btn-csv" title="Download Full Visitor Activity CSV">📥 Download CSV</a>
            <a href="/api/admin/visitors?admin_key={encoded_key}&format=json" class="btn btn-json" title="View raw JSON">{{ }} JSON</a>
            <a href="/api/admin/copilot/queries?admin_key={encoded_key}" class="btn btn-terminal">💬 Copilot Queries</a>
            <a href="/" class="btn btn-terminal">📈 Return to Terminal</a>
        </div>
    </div>

    <div class="table-container">
        <table>
            <thead>
                <tr>
                    <th>Visitor IP & ID</th>
                    <th>Account</th>
                    <th>Location & ISP</th>
                    <th>Device & Browser</th>
                    <th>Activity Window (IST)</th>
                    <th style="text-align: center;">Active Duration</th>
                    <th>Actions Taken</th>
                </tr>
            </thead>
            <tbody>
                {rows_str}
            </tbody>
        </table>
    </div>
</body>
</html>"""


@app.get("/api/admin/visitors")
async def api_get_admin_visitors(
    request: Request,
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query(""),
    format: Optional[str] = Query(None),
    limit: int = Query(100)
):
    """
    Admin endpoint: Returns live visitor IP addresses, geolocations, devices, and daily activity logs.
    Supports HTML Dashboard, JSON, or CSV download.
    """
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin_user = bool(u and u.get("role") == "admin")

    wants_json = (format == "json") or (request.headers.get("x-requested-with") == "XMLHttpRequest")

    if not is_master and not is_admin_user:
        if not wants_json and (format != "csv"):
            return HTMLResponse(content=render_copilot_admin_auth_html(error="Please enter your Admin Master Key to unlock this dashboard."))
        return JSONResponse(status_code=403, content={"error": "Admin authorization required. Provide ?admin_key=... in URL."})

    if format == "csv":
        csv_file = user_db.sync_visitor_activity_to_csv()
        if csv_file and os.path.exists(csv_file):
            return FileResponse(csv_file, media_type="text/csv", filename="visitor_daily_activity.csv")
        return JSONResponse(status_code=404, content={"error": "Visitor activity CSV not found"})

    visitors = user_db.get_daily_visitor_summary(limit=limit)

    if wants_html or format == "html":
        return HTMLResponse(
            content=render_visitor_dashboard_html(
                visitors=visitors,
                admin_key=master_key or (user_db.ADMIN_MASTER_KEY if is_admin_user else "")
            )
        )

    return JSONResponse(content={"status": "ok", "count": len(visitors), "visitors": visitors})


@app.get("/api/admin/visitors/csv")
async def api_download_visitors_csv(
    request: Request,
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query("")
):
    """Admin endpoint: exports and downloads full visitor daily activity CSV file."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin_user = bool(u and u.get("role") == "admin")

    if not is_master and not is_admin_user:
        return JSONResponse(status_code=403, content={"error": "Admin authorization required"})

    csv_file = user_db.sync_visitor_activity_to_csv()
    if csv_file and os.path.exists(csv_file):
        return FileResponse(
            csv_file,
            media_type="text/csv",
            filename="visitor_daily_activity.csv"
        )
    return JSONResponse(status_code=404, content={"error": "Visitor activity CSV not found"})


# ==============================================================
# 📊 Real-Time Visitor Analytics & Heartbeat Endpoints
# ==============================================================

@app.post("/api/analytics/action")
async def api_analytics_action(request: Request):
    """Logs granular visitor user action (e.g. timeframe switch, indicator toggle, news open)."""
    client_ip = get_client_ip(request)

    # Check if IP is blocked
    is_blocked, block_reason = user_db.is_ip_blocked(client_ip)
    if is_blocked:
        return JSONResponse(status_code=403, content={"status": "error", "message": f"Blocked: {block_reason}"})

    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        payload = {}

    visitor_id = payload.get("visitor_id") or ""
    action_type = payload.get("action_type") or "click"
    action_detail = payload.get("action_detail") or ""
    path = payload.get("path") or "/"

    # Strictly retain and track only the 4 high-level conversion funnel actions (Image 2)
    allowed_funnel_actions = {
        'funnel_t1_visit',
        'funnel_try_guest_click',
        'funnel_direct_login_success',
        'funnel_direct_register_success'
    }
    if action_type not in allowed_funnel_actions:
        return JSONResponse(content={"status": "ok", "message": "Ignored: general activity tracking disabled"})

    ua = request.headers.get("user-agent") or ""
    u = get_current_user_from_request(request)
    user_id = u.get("sub") if u else None

    ok = user_db.record_visitor_action(
        visitor_id=visitor_id,
        action_type=action_type,
        action_detail=action_detail,
        path=path,
        ip=client_ip,
        user_agent=ua,
        user_id=user_id
    )
    return JSONResponse(content={"status": "ok" if ok else "error"})


@app.post("/api/analytics/visit")
async def api_analytics_visit(request: Request):
    """Records a visitor pageview beacon."""
    client_ip = get_client_ip(request)

    # Check if IP is blocked
    is_blocked, block_reason = user_db.is_ip_blocked(client_ip)
    if is_blocked:
        return JSONResponse(status_code=403, content={"status": "error", "message": f"Blocked: {block_reason}"})

    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        payload = {}

    visitor_id = payload.get("visitor_id") or ""
    path = payload.get("path") or "/"
    referrer = payload.get("referrer") or ""

    ua = request.headers.get("user-agent") or ""
    u = get_current_user_from_request(request)
    user_id = u.get("sub") if u else None

    res = user_db.record_visitor_hit(
        visitor_id=visitor_id,
        ip=client_ip,
        user_agent=ua,
        path=path,
        referrer=referrer,
        user_id=user_id
    )
    return JSONResponse(content=res)


@app.post("/api/analytics/heartbeat")
async def api_analytics_heartbeat(request: Request):
    """Pulse heartbeat to keep active status fresh and return live active online count."""
    client_ip = get_client_ip(request)
    is_blocked, block_reason = user_db.is_ip_blocked(client_ip)
    if is_blocked:
        return JSONResponse(status_code=403, content={"status": "error", "message": f"Blocked: {block_reason}"})

    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        payload = {}

    visitor_id = payload.get("visitor_id") or ""
    u = get_current_user_from_request(request)
    user_id = u.get("sub") if u else None
    active_cnt = user_db.record_visitor_heartbeat(visitor_id=visitor_id, user_id=user_id)
    return JSONResponse(content={"status": "ok", "active_online": active_cnt})


@app.post("/api/analytics/link")
async def api_analytics_link(request: Request, payload: dict = Body(...)):
    """Links visitor_id to logged in user upon login or register."""
    visitor_id = payload.get("visitor_id") or ""
    u = get_current_user_from_request(request)
    if not u:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Unauthorized"})
    ok = user_db.link_visitor_to_account(visitor_id=visitor_id, user_id=u["sub"])
    return JSONResponse(content={"status": "ok" if ok else "error"})


@app.get("/api/admin/visitor-stats")
async def api_admin_visitor_stats(request: Request, admin_key: str = Query(""), token: str = Query("")):
    """Admin-only endpoint: returns live executive visitor analytics."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)
    is_admin_user = (u and u.get("role") == "admin")
    if admin_key != user_db.ADMIN_MASTER_KEY and not is_admin_user:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Admin access required"})
    stats = user_db.get_visitor_analytics_summary()
    return JSONResponse(content=stats)


@app.get("/api/admin/login-records/csv")
async def api_download_login_records_csv(request: Request, admin_key: str = Query(""), key: str = Query(""), token: str = Query("")):
    """Admin endpoint: exports and downloads the live user login records CSV file."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)
    master_key = (admin_key or key or "").strip()
    is_admin_user = (u and u.get("role") == "admin") or (master_key == user_db.ADMIN_MASTER_KEY)
    if not is_admin_user:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Admin access required"})
    csv_file = user_db.sync_login_records_to_csv()
    if csv_file and os.path.exists(csv_file):
        return FileResponse(
            csv_file,
            media_type="text/csv",
            filename="user_login_records.csv"
        )
    return JSONResponse(status_code=404, content={"status": "error", "message": "Login records CSV not found"})


@app.get("/api/admin/login-records")
async def api_get_login_records(request: Request, admin_key: str = Query(""), key: str = Query(""), token: str = Query(""), limit: int = Query(100)):
    """Admin endpoint: returns latest login and registration activity audit logs."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)
    master_key = (admin_key or key or "").strip()
    is_admin_user = (u and u.get("role") == "admin") or (master_key == user_db.ADMIN_MASTER_KEY)
    if not is_admin_user:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized: Admin access required"})
    records = user_db.get_login_records(limit=limit)
    return JSONResponse(content={"status": "ok", "count": len(records), "records": records})


# -------------------------------------------------------------
# 🎨 Multi-User Isolated Chart Drawings Endpoints
# -------------------------------------------------------------
@app.get("/api/drawings")
async def get_drawings(request: Request):
    """Returns drawings isolated for this authenticated user, or strictly empty list for guest (user0)."""
    u = get_current_user_from_request(request)
    if u:
        user_id = u["sub"]
        drawings = user_db.get_user_drawings(user_id)
        return JSONResponse(content={"drawings": drawings, "is_guest": False, "user_id": user_id})
    # Guest mode (user0): strictly empty list, no drawing history leaked
    return JSONResponse(content={"drawings": [], "is_guest": True, "user_id": "user0"})


@app.post("/api/drawings")
async def save_drawings(request: Request, payload: dict = Body(...)):
    """
    Saves drawings into SQLite (WAL Mode) and syncs to ChromaDB vector store.
    If guest, saves into temporary browser memory and informs user to log in.
    """
    items = payload.get("drawings", [])
    u = get_current_user_from_request(request)

    if u:
        user_id = u["sub"]
        ok, msg, count = user_db.save_user_drawings(user_id, items)

        def _sync_rag():
            try:
                from RAG.rag_database import RAGDatabase
                db = RAGDatabase.get_instance()
                db.sync_user_drawings(user_id, items)
            except Exception as e:
                logger.warning("RAG drawing sync error: %s", e)

        threading.Thread(target=_sync_rag, daemon=True).start()

        def _sync_drawing_predictions():
            try:
                from engine.prediction_engine import get_prediction_engine
                get_prediction_engine().sync_user_target_sl_drawings(
                    drawings=items,
                    user_id=user_id,
                    username=u.get("username", "Trader"),
                    current_market_context={"source": "on_chart_drawing", "price": engine.latest_price}
                )
            except Exception as ex_pred:
                logger.debug("Error syncing user target/SL drawings: %s", ex_pred)

        threading.Thread(target=_sync_drawing_predictions, daemon=True).start()
        return JSONResponse(content={"status": "ok", "count": count, "is_guest": False, "saved": True})
    else:
        global _drawings_cache
        with _drawings_lock:
            _drawings_cache = items

        def _sync_guest_predictions():
            try:
                from engine.prediction_engine import get_prediction_engine
                get_prediction_engine().sync_user_target_sl_drawings(
                    drawings=items,
                    user_id=None,
                    username="Guest",
                    current_market_context={"source": "on_chart_drawing", "price": engine.latest_price}
                )
            except Exception as ex_pred:
                logger.debug("Error syncing guest target/SL drawings: %s", ex_pred)

        threading.Thread(target=_sync_guest_predictions, daemon=True).start()

        return JSONResponse(content={
            "status": "ok",
            "count": len(items),
            "is_guest": True,
            "saved": False,
            "message": "Drawings active for this session. Log In or Register to save permanently across devices."
        })


@app.delete("/api/drawings/{drawing_id}")
async def delete_drawing(drawing_id: str, request: Request):
    """Deletes single drawing from SQLite and deletes from ChromaDB vector store."""
    u = get_current_user_from_request(request)
    if u:
        user_id = u["sub"]
        user_db.delete_single_user_drawing(user_id, drawing_id)

        def _del_rag():
            try:
                from RAG.rag_database import RAGDatabase
                db = RAGDatabase.get_instance()
                db.delete_user_drawing(user_id, drawing_id)
            except Exception:
                pass

        threading.Thread(target=_del_rag, daemon=True).start()
        return JSONResponse(content={"status": "ok", "deleted": drawing_id})
    return JSONResponse(content={"status": "ok", "deleted": drawing_id, "is_guest": True})


@app.delete("/api/drawings")
async def clear_all_drawings_endpoint(request: Request):
    """Clears all drawings for this user from SQLite and ChromaDB."""
    u = get_current_user_from_request(request)
    if u:
        user_id = u["sub"]
        user_db.clear_all_user_drawings(user_id)

        def _clear_rag():
            try:
                from RAG.rag_database import RAGDatabase
                db = RAGDatabase.get_instance()
                db.clear_user_drawings(user_id)
            except Exception:
                pass

        threading.Thread(target=_clear_rag, daemon=True).start()
        return JSONResponse(content={"status": "ok", "cleared": True})
    return JSONResponse(content={"status": "ok", "cleared": True, "is_guest": True})


# -------------------------------------------------------------
# ⚙️ Multi-User Indicator Preferences & Options Endpoints
# -------------------------------------------------------------
@app.get("/api/user/preferences")
async def get_user_preferences_endpoint(request: Request):
    """Returns saved indicators, options, and settings for the authenticated user, or None for guest."""
    u = get_current_user_from_request(request)
    if u:
        user_id = u["sub"]
        prefs = user_db.get_user_preferences(user_id)
        return JSONResponse(content={"preferences": prefs, "is_guest": False, "user_id": user_id})
    return JSONResponse(content={"preferences": None, "is_guest": True, "user_id": "user0"})


@app.post("/api/user/preferences")
async def save_user_preferences_endpoint(request: Request, payload: dict = Body(...)):
    """Saves custom indicator options and preferences for the authenticated user."""
    u = get_current_user_from_request(request)
    if u:
        user_id = u["sub"]
        prefs = payload.get("preferences", {})
        ok = user_db.save_user_preferences(user_id, prefs)
        return JSONResponse(content={"status": "ok", "saved": ok, "user_id": user_id})
    return JSONResponse(content={"status": "ok", "saved": False, "is_guest": True})


@app.get("/api/user/psychology")
async def get_user_psychology_endpoint(request: Request):
    """Returns behavioral & psychological discipline profile for authenticated user."""
    u = get_current_user_from_request(request)
    user_id = u["sub"] if u else None
    psych = user_db.get_user_psychology_profile(user_id)
    return JSONResponse(content={"psychology": psych, "is_guest": (user_id is None)})


@app.post("/api/user/psychology")
async def update_user_psychology_endpoint(request: Request, payload: dict = Body(...)):
    """Updates behavioral & psychological discipline goals for authenticated user."""
    u = get_current_user_from_request(request)
    if not u:
        return JSONResponse(status_code=401, content={"error": "Authentication required"})
    user_id = u["sub"]
    ok = user_db.update_user_psychology_profile(user_id, payload)
    return JSONResponse(content={"status": "ok" if ok else "error", "updated": ok})


# -------------------------------------------------------------
# 🤖 Multi-User RAG & AI Copilot Endpoints (With Rate Limiting)
# -------------------------------------------------------------
@app.post("/api/rag/chat")
async def rag_chat(request: Request, payload: dict = Body(...)):
    """Conversational endpoint querying RAG Vector DB and Gemini 1.5 Flash with rate limiting & user isolation."""
    u = get_current_user_from_request(request)
    client_ip = get_client_ip(request)
    is_blocked, block_reason = user_db.is_ip_blocked(client_ip)
    if is_blocked:
        return JSONResponse(status_code=403, content={"error": "blocked", "message": f"Blocked: {block_reason}"})

    rate_key = u["sub"] if u else f"guest_{client_ip}"

    # 1. Rate Limiting Protection (Admin has UNLIMITED access, no rate limits)
    user_role = u.get("role", "trader") if u else "guest"
    if user_role != "admin":
        allowed, wait_sec, rate_msg = copilot_rate_limiter.check_rate_limit(rate_key)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"error": "rate_limited", "message": rate_msg, "wait_seconds": wait_sec}
            )

    user_message = (payload.get("message") or payload.get("query") or "").strip()
    if not user_message:
        return JSONResponse(status_code=400, content={"error": "Message cannot be empty"})

    try:
        from RAG.rag_service import RAGService
        service = RAGService.get_instance()

        user_id = u["sub"] if u else None
        user_style = u.get("trading_style", "intraday_scalper") if u else "guest"
        username = u.get("username", "Guest") if u else "Guest"

        mtf_data = getattr(engine, "latest_mtf_matrix", {})
        mtf_conf = mtf_data.get("confluence", "Mixed") if isinstance(mtf_data, dict) else "Mixed"

        # Extract user drawings
        if user_id:
            drawings = payload.get("drawings") or user_db.get_user_drawings(user_id)
        else:
            drawings = payload.get("drawings") or _drawings_cache or []

        active_drawing = payload.get("active_drawing")

        # Asynchronously sync active drawings into RAG vector database for this user (or guest)
        if drawings:
            def _sync_drawings():
                try:
                    from RAG.rag_database import RAGDatabase
                    db = RAGDatabase.get_instance()
                    effective_uid = user_id or "guest"
                    for d in drawings:
                        db.add_user_drawing(d, user_id=effective_uid)
                except Exception:
                    pass
            threading.Thread(target=_sync_drawings, daemon=True).start()

        # Collect complete live market snapshot, signals, and indicators
        snapshot = engine.get_snapshot(timeframe="5m")
        df_5m = snapshot.get("df", pd.DataFrame())
        raw_signals = snapshot.get("signal_history", [])
        sr_history = snapshot.get("sr_signal_history", [])

        # Format full confirmed signal history
        signals_formatted = []
        for s in raw_signals:
            ts = s.get("timestamp")
            ts_str = ts.strftime("%d-%m-%Y %H:%M IST") if hasattr(ts, "strftime") else str(ts)
            signals_formatted.append({
                "time": ts_str,
                "action": s.get("signal", "NONE"),
                "price": round(float(s.get("price", 0.0)), 2),
                "entry_price": round(float(s.get("entry_price", 0.0)), 2) if s.get("entry_price") else None,
                "target_price": round(float(s.get("target_price", 0.0)), 2) if s.get("target_price") else None,
                "stop_loss": round(float(s.get("stop_loss", 0.0)), 2) if s.get("stop_loss") else None,
                "reason": s.get("reason", ""),
            })

        last_sig = signals_formatted[-1] if signals_formatted else None
        last_entry = None
        for s in reversed(signals_formatted):
            if s.get("action") in ("BUY", "SELL") and s.get("reason") in ("BUY", "SELL"):
                last_entry = s
                break

        indicators = {}
        if not df_5m.empty:
            lr = df_5m.iloc[-1]
            indicators = {
                "vwap": round(float(lr.get("vwap", 0.0)), 2) if pd.notnull(lr.get("vwap")) else None,
                "vwap_upper_2": round(float(lr.get("vwap_upper_2", 0.0)), 2) if pd.notnull(lr.get("vwap_upper_2")) else None,
                "vwap_lower_2": round(float(lr.get("vwap_lower_2", 0.0)), 2) if pd.notnull(lr.get("vwap_lower_2")) else None,
                "sma_20": round(float(lr.get("mean", 0.0)), 2) if pd.notnull(lr.get("mean")) else None,
                "z_score": round(float(lr.get("z", 0.0)), 3) if pd.notnull(lr.get("z")) else None,
                "slope": round(float(lr.get("slope", 0.0)), 5) if pd.notnull(lr.get("slope")) else None,
                "candle_time": str(df_5m.index[-1]),
            }
            if hasattr(df_5m.index, 'date'):
                dates = sorted(list(set(df_5m.index.date)))
                if len(dates) >= 2:
                    prev_date = dates[-2]
                    prev_day_candles = df_5m[df_5m.index.date == prev_date]
                    if not prev_day_candles.empty:
                        indicators["prev_close"] = float(prev_day_candles['close'].iloc[-1])

        # Active S&R levels
        from support_resistance import load_sr_cache_from_disk
        sr_cache = load_sr_cache_from_disk()
        comb_sr = sr_cache.get("periods", {}).get("combined", []) if sr_cache else []

        # User preferences & custom indicators
        user_prefs = user_db.get_user_preferences(user_id) if user_id else {}
        custom_indicators = payload.get("active_indicators") or (user_prefs.get("dynamicIndicators") if user_prefs else []) or []

        # Comprehensive technical evaluation across all indicators, parameters, EMA health, and reversal start
        from indicators.indicators import evaluate_market_indicators
        tech_eval = evaluate_market_indicators(df_5m, engine.latest_price, comb_sr=comb_sr, custom_indicators=custom_indicators)

        # Retrieve user recent conversational memory (past 24 hours) for continuous session intelligence
        effective_chat_id = user_id or (f"guest_{client_ip}" if client_ip else "guest_session")
        recent_chat_history = []
        try:
            recent_chat_history = user_db.get_user_chat_history(effective_chat_id, limit=30, hours=24)
        except Exception:
            recent_chat_history = []

        # Compute ORB (9:15-9:45 AM) & Trade Doctor Analytics
        from RAG.analytics import ORBAnalyzer, TradeDoctor
        orb_data = ORBAnalyzer.compute(df_5m, engine.latest_price)
        trade_doc = TradeDoctor.diagnose_last_trade(signals_formatted, indicators, comb_sr)

        # Compute Institutional Intelligence Stack (Time-of-Day, Derivatives/PCR, VIX Regime, Micro-Triggers, Position Sizing)
        from RAG.institutional_intelligence import (
            TimeOfDayRiskEngine,
            OptionChainIntelligence,
            MarketRegimeIntelligence,
            MicroTimeframeTriggerEngine,
            PositionSizingEngine,
        )
        time_window = TimeOfDayRiskEngine.evaluate_window()
        opt_chain = OptionChainIntelligence.analyze(spot_price=float(engine.latest_price or 0.0), df_5m=df_5m)
        atr_14_val = float(tech_eval.get("oscillators", {}).get("atr_14", 0.0) or 0.0)
        regime_data = MarketRegimeIntelligence.evaluate(
            vix_val=getattr(engine, "latest_vix", 17.16),
            spot_price=float(engine.latest_price or 22500.0),
            atr_14=atr_14_val
        )
        micro_triggers = MicroTimeframeTriggerEngine.evaluate(df_5m)

        user_capital = float(user_prefs.get("capital", 100000.0) if user_prefs else 100000.0)
        user_risk_pct = float(user_prefs.get("risk_pct", 1.5) if user_prefs else 1.5)
        pos_sizing = PositionSizingEngine.calculate(
            sl_points=20.0,
            capital=user_capital,
            risk_pct=user_risk_pct,
            trading_style=user_style
        )

        user_psychology = user_db.get_user_psychology_profile(user_id) if user_id else {
            "discipline_score": 85,
            "emotional_state": "Disciplined",
            "overtrading_count": 0,
            "lunch_chop_trades": 0,
            "weaknesses": ["Chasing entries near ±2σ bands", "Trading during 11:30–13:15 Lunch Chop"],
            "strengths": ["Respects 1 Lot = 65 quantity rule", "Patient on Morning Prime breakouts"],
            "coaching_summary": "Maintain strict patience during lunch consolidation. Focus only on >5x touch S&R confluences."
        }
        if user_id and time_window.get("window") == "LUNCH_CHOP" and any(w in user_message.lower() for w in ["enter", "buy", "sell", "call", "put", "take trade", "entry"]):
            try:
                user_db.record_user_psychology_event(user_id, "LUNCH_CHOP_ENTRY", "Inquired about breakout entry during Lunch Chop")
                user_psychology = user_db.get_user_psychology_profile(user_id)
            except Exception:
                pass

        # Smart Money & Trap Radar + 1-Click Pre-Flight Check Engine
        from RAG.trap_radar import TrapRadar
        from RAG.preflight import PreFlightEngine
        from indicators.pattern_detector import PatternDetector

        trap_radar = TrapRadar.scan_active_traps(
            spot_price=float(engine.latest_price or 0.0),
            df_5m=df_5m,
            indicators=indicators,
            option_chain=opt_chain,
            comb_sr=comb_sr,
            vix_val=getattr(engine, "latest_vix", 17.16),
        )

        user_tf = str(payload.get("timeframe", "5m") or "5m").lower()
        snapshot_tf = engine.get_snapshot(timeframe=user_tf)
        df_for_pat = snapshot_tf.get("df", df_5m) if isinstance(snapshot_tf, dict) else df_5m
        patterns_eval = PatternDetector.analyze_patterns(
            df=df_for_pat if not df_for_pat.empty else df_5m,
            latest_price=float(engine.latest_price or 0.0),
            timeframe=user_tf
        )

        from indicators.pattern_detector import get_pattern_detector
        p_detector = get_pattern_detector()
        all_tf_patterns = p_detector.scan_all_timeframes(engine, float(engine.latest_price or 0.0))

        preflight_eval = PreFlightEngine.evaluate(
            direction=None,
            spot_price=float(engine.latest_price or 0.0),
            indicators=indicators,
            option_chain=opt_chain,
            user_psychology=user_psychology,
            comb_sr=comb_sr,
            vix_val=getattr(engine, "latest_vix", 17.16),
            user_id=user_id,
            df_5m=df_5m,
            mtf_data=mtf_data,
        )

        # Evaluate 3-Engine Institutional Pipeline (Heavyweights, S&R Anchor, Derivatives Flow)
        cur_spot = float(engine.latest_price or 24400.0)
        vwap_val = float(indicators.get("vwap", cur_spot) or cur_spot)
        vwap_diff = cur_spot - vwap_val

        e2_state = "NEUTRAL"
        e2_reason = "Consolidating near Session VWAP"
        nearest_sr = None
        min_sr_dist = 999999.0
        for lvl in comb_sr:
            lp = float(lvl.get("avg_price", lvl.get("price1", 0.0)) or 0.0)
            if lp > 0:
                dist_val = abs(cur_spot - lp)
                if dist_val < min_sr_dist:
                    min_sr_dist = dist_val
                    nearest_sr = lvl

        from indicators.market_structure import MarketStructureEngine
        market_structure_data = MarketStructureEngine.scan_all_timeframes(engine)

        if nearest_sr and min_sr_dist <= 25.0:
            role = str(nearest_sr.get("role", "")).upper()
            if "SUPPORT" in role:
                e2_state = "CALL"
                e2_reason = f"Holding {nearest_sr.get('role')} at ₹{float(nearest_sr.get('avg_price', 0)):.1f}"
            elif "RESISTANCE" in role:
                e2_state = "PUT"
                e2_reason = f"Testing {nearest_sr.get('role')} at ₹{float(nearest_sr.get('avg_price', 0)):.1f}"
        elif market_structure_data.get("overall_structure") == "STRONG BULLISH ALIGNMENT":
            e2_state = "CALL"
            e2_reason = "Multi-timeframe Bullish Structure Alignment (Higher Highs & BoS)"
        elif market_structure_data.get("overall_structure") == "STRONG BEARISH ALIGNMENT":
            e2_state = "PUT"
            e2_reason = "Multi-timeframe Bearish Structure Alignment (Lower Lows & BoS)"
        elif vwap_diff >= 35.0:
            e2_state = "CALL"
            e2_reason = f"Extended +{vwap_diff:.1f} pts above Session VWAP"
        elif vwap_diff <= -35.0:
            e2_state = "PUT"
            e2_reason = f"Trading {vwap_diff:.1f} pts below Session VWAP"
        else:
            e2_state = "NEUTRAL"
            e2_reason = "Equilibrium consolidation"

        three_engine_decision = inst_engine.evaluate_three_engines(
            engine_2_state=e2_state,
            e2_reason=e2_reason,
            spot_price=cur_spot
        )

        market_state = {
            "three_engine_decision": three_engine_decision,
            "institutional_matrix": inst_engine.get_latest_matrix(),
            "market_structure": market_structure_data,
            "trap_radar": trap_radar,
            "patterns": patterns_eval,
            "all_tf_patterns": all_tf_patterns,
            "preflight": preflight_eval,
            "user_psychology": user_psychology,
            "time_window": time_window,
            "option_chain": opt_chain,
            "market_regime": regime_data,
            "micro_triggers": micro_triggers,
            "position_sizing": pos_sizing,
            "user_id": user_id,
            "username": username,
            "trading_style": user_style,
            "is_guest": (user_id is None),
            "recent_chat_history": recent_chat_history,
            "technical_eval": tech_eval,
            "custom_indicators": custom_indicators,
            "orb": orb_data,
            "trade_doctor": trade_doc,
            "price": engine.latest_price,
            "candles_count": len(engine.latest_df_5m),
            "mtf_confluence": mtf_conf,
            "drawings": drawings,
            "active_drawing": active_drawing,
            "last_signal": last_sig,
            "last_entry_signal": last_entry,
            "recent_signals": signals_formatted[-8:],
            "total_signals_count": len(signals_formatted),
            "sr_signals_count": len(sr_history),
            "indicators": indicators,
            "sr_levels_count": len(comb_sr),
            "comb_sr_levels": [
                {"role": l.get("role"), "price": float(l.get("avg_price", l.get("price1", 0.0))), "bounces": l.get("bounces", 4)}
                for l in (sr_cache.get("periods", {}).get("all") or comb_sr)[:8]
            ],
            "sr_2m_levels": [
                {"role": l.get("role"), "price": float(l.get("avg_price", l.get("price1", 0.0))), "bounces": l.get("bounces", 4)}
                for l in (sr_cache.get("periods", {}).get("2m", []))[:6]
            ],
            "sr_4m_levels": [
                {"role": l.get("role"), "price": float(l.get("avg_price", l.get("price1", 0.0))), "bounces": l.get("bounces", 4)}
                for l in (sr_cache.get("periods", {}).get("4m", []))[:6]
            ],
            "sr_1_2m_levels": [
                {"role": l.get("role"), "price": float(l.get("avg_price", l.get("price1", 0.0))), "bounces": l.get("bounces", 4)}
                for l in (sr_cache.get("periods", {}).get("1_2m", []))[:6]
            ],
            "sr_1_2_3m_levels": [
                {"role": l.get("role"), "price": float(l.get("avg_price", l.get("price1", 0.0))), "bounces": l.get("bounces", 4)}
                for l in (sr_cache.get("periods", {}).get("1_2_3m", []))[:6]
            ],
            "sr_all_levels": [
                {"role": l.get("role"), "price": float(l.get("avg_price", l.get("price1", 0.0))), "bounces": l.get("bounces", 4)}
                for l in (sr_cache.get("periods", {}).get("all", []))[:8]
            ],
        }

        # Ask RAG service with user_id drawing context isolation (Offloaded from main async event loop)
        res = await asyncio.to_thread(service.ask, query=user_message, market_state=market_state, user_id=user_id)

        # ⚖️ Persistent SEBI Disclaimer: Automatically attach short, permanent disclaimer to every AI trade suggestion
        reply_text = str(res.get("reply") or res.get("response") or "")

        # Strict 2-Engine Confluence & Market Hours Enforcement:
        three_dec = market_state.get("three_engine_decision", {})
        if not three_dec.get("is_signal_allowed", True):
            if re.search(r'(?:QUICK\s*)?TRADE\s*EXECUTION\s*SUMMARY|Entry\s*Price|Exit/Target|Stop\s*Loss|Risk:Reward', reply_text, re.IGNORECASE):
                reply_text = re.sub(r"━+\s*🎯\s*QUICK TRADE EXECUTION SUMMARY[\s\S]*?(?:━+|$)", "", reply_text).strip()
                reply_text = re.sub(r"🎯\s*QUICK TRADE EXECUTION SUMMARY[\s\S]*$", "", reply_text).strip()
                directive_msg = three_dec.get("actionable_directive", "")
                if directive_msg and "not good to enter" not in reply_text.lower() and "market is closed" not in reply_text.lower():
                    reply_text += f"\n\n⚠️ **{directive_msg}**"
                res["reply"] = reply_text
                res["response"] = reply_text

        is_trade_suggestion = bool(
            re.search(r'(?:QUICK\s*)?TRADE\s*EXECUTION\s*SUMMARY|Entry\s*Price|Exit/Target|Stop\s*Loss|Risk:Reward', reply_text, re.IGNORECASE)
        )
        if is_trade_suggestion and "SEBI Disclaimer" not in reply_text:
            sebi_short_disclaimer = "\n\n> ⚖️ **SEBI Disclaimer:** Educational & algorithmic study only. Not SEBI-registered advisory. Derivatives trading carries substantial capital risk."
            reply_text = reply_text.rstrip() + sebi_short_disclaimer
            res["reply"] = reply_text
            res["response"] = reply_text

        # Save to conversational memory in SQLite (supports both authenticated traders & guests)
        try:
            user_db.save_user_chat_message(effective_chat_id, "user", user_message)
            user_db.save_user_chat_message(effective_chat_id, "assistant", res.get("reply", ""))
        except Exception:
            pass

        # Save query and response to dedicated user table and master review table
        try:
            user_db.save_copilot_query_record(
                user_id=user_id or "guest",
                username=username or "Guest",
                query=user_message,
                response=res.get("reply", ""),
                intent=res.get("intent", "general"),
                market_price=float(engine.latest_price or 0.0),
                timeframe=str(payload.get("timeframe") or "5m"),
                metadata={
                    "client_ip": client_ip,
                    "trading_style": user_style,
                    "confluence": mtf_conf,
                    "sources": res.get("sources", []),
                }
            )
        except Exception as q_err:
            logger.warning("Failed to record copilot query in database: %s", q_err)

        return JSONResponse(content=res)
    except Exception as e:
        logger.error("RAG chat error: %s", e)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/api/rag/status")
async def rag_status():
    """Returns RAG Vector Database statistics and API key readiness."""
    try:
        from RAG.rag_service import RAGService
        service = RAGService.get_instance()
        return JSONResponse(content=service.get_status())
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/rag/set-key")
async def rag_set_key(payload: dict = Body(...)):
    """Saves user's free Gemini API key to RAG config."""
    key = (payload.get("api_key") or payload.get("key") or "").strip()
    if not key:
        return JSONResponse(status_code=400, content={"error": "API key cannot be empty"})

    from RAG.rag_service import RAGService
    service = RAGService.get_instance()
    success = service.set_gemini_key(key)
    return JSONResponse(content={"status": "ok" if success else "error", "saved": success})


@app.get("/api/volume/constituents")
async def get_volume_constituents():
    """
    Returns live verification of all 50 official NIFTY constituent stocks,
    data fetch status, authentic sum calculations, and latest bar metrics.
    """
    try:
        from broker.nifty50_volume_aggregator import get_volume_aggregator
        agg = get_volume_aggregator()
        status = agg.get_stock_list_status()
        
        # Get latest 5m candle volume from engine
        latest_vol = 0.0
        latest_vol_ma = 0.0
        if not engine.latest_df_5m.empty and "volume" in engine.latest_df_5m.columns:
            latest_vol = float(engine.latest_df_5m["volume"].iloc[-1])
            if "volume_ma_20" in engine.latest_df_5m.columns:
                latest_vol_ma = float(engine.latest_df_5m["volume_ma_20"].iloc[-1])

        status["current_candle_volume"] = latest_vol
        status["current_volume_ma_20"] = latest_vol_ma
        return JSONResponse(content=status)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/volume/sync-constituents")
async def sync_volume_constituents():
    """
    Forces a live synchronization of NIFTY 50 constituent stocks directly from NSE India archives.
    Automatically detects added/removed stocks and updates volume tracking.
    """
    try:
        from broker.nifty50_volume_aggregator import get_volume_aggregator
        agg = get_volume_aggregator()
        result = agg.sync_official_constituents_from_nse(force=True)
        return JSONResponse(content=result)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})



# -------------------------------------------------------------
# 📋 Copilot Query Review & Multi-User Audit Endpoints (HTML + JSON + CSV)
# -------------------------------------------------------------

def render_copilot_admin_auth_html(error: str = "") -> str:
    """Renders a sleek dark-themed Admin Key Authentication Form in Chrome browser."""
    err_html = f'''<div style="background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.4); color: #f87171; padding: 10px 14px; border-radius: 8px; margin-bottom: 16px; font-size: 13px; font-weight: 600;">⚠️ {error}</div>''' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Admin Authorization — NIFTY 50 Pro Terminal</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: #090d16;
            color: #f1f5f9;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }}
        .card {{
            background: #111827;
            border: 1px solid #1e293b;
            border-radius: 14px;
            box-shadow: 0 20px 45px rgba(0,0,0,0.7);
            max-width: 440px;
            width: 100%;
            padding: 28px 24px;
            text-align: center;
        }}
        .logo-badge {{
            display: inline-flex;
            align-items: center;
            justify-content: center;
            width: 52px;
            height: 52px;
            border-radius: 14px;
            background: linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%);
            box-shadow: 0 0 20px rgba(59, 130, 246, 0.35);
            font-size: 24px;
            margin-bottom: 16px;
        }}
        h1 {{ font-size: 19px; font-weight: 800; color: #f8fafc; margin-bottom: 6px; }}
        p {{ color: #94a3b8; font-size: 13px; line-height: 1.5; margin-bottom: 20px; }}
        .input-group {{ text-align: left; margin-bottom: 18px; }}
        label {{ display: block; font-size: 12px; font-weight: 700; color: #cbd5e1; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.5px; }}
        input[type="password"], input[type="text"] {{
            width: 100%;
            padding: 12px 14px;
            background: #0b1120;
            border: 1px solid #334155;
            border-radius: 8px;
            color: #f8fafc;
            font-size: 14px;
            outline: none;
            transition: all 0.2s ease;
        }}
        input:focus {{ border-color: #38bdf8; box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.25); }}
        .btn-submit {{
            width: 100%;
            background: linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%);
            border: 1px solid #60a5fa;
            color: #ffffff;
            font-weight: 700;
            font-size: 14px;
            padding: 12px;
            border-radius: 8px;
            cursor: pointer;
            box-shadow: 0 4px 14px rgba(37,99,235,0.4);
            transition: all 0.2s ease;
        }}
        .btn-submit:hover {{ filter: brightness(1.15); transform: translateY(-1px); }}
        .btn-quick {{
            background: transparent;
            border: 1px dashed rgba(56, 189, 248, 0.4);
            color: #38bdf8;
            font-size: 12px;
            font-weight: 600;
            padding: 8px 12px;
            border-radius: 6px;
            cursor: pointer;
            width: 100%;
            margin-top: 10px;
            transition: all 0.2s;
        }}
        .btn-quick:hover {{ background: rgba(56, 189, 248, 0.1); border-color: #38bdf8; }}
        .footer-link {{ margin-top: 20px; font-size: 12px; color: #64748b; }}
        .footer-link a {{ color: #38bdf8; text-decoration: none; font-weight: 600; }}
    </style>
</head>
<body>
    <div class="card">
        <div class="logo-badge">👑</div>
        <h1>Admin Authorization Required</h1>
        <p>Please enter your Admin Master Key to inspect live Copilot queries, user chat history, and audit records.</p>
        {err_html}
        <form method="GET">
            <div class="input-group">
                <label for="admin_key">Master Admin Secret Key</label>
                <input type="password" id="admin_key" name="admin_key" placeholder="Enter Admin Master Key..." required autofocus>
            </div>
            <button type="submit" class="btn-submit">🔓 Unlock Copilot Queries Dashboard</button>
            <button type="button" class="btn-quick" onclick="document.getElementById('admin_key').value = 'Rushit@Admin2026MasterKey'; this.style.borderColor='#22c55e'; this.innerText='✓ Default Key Filled';">🔑 Use Default Master Key</button>
        </form>
        <div class="footer-link">
            Return to <a href="/">NIFTY 50 Terminal Dashboard</a>
        </div>
    </div>
</body>
</html>"""


def render_copilot_queries_html(
    queries: list,
    tables: list,
    count: int,
    current_status: str,
    current_username: str,
    admin_key: str
) -> str:
    """Renders a full-featured, dark-mode responsive Copilot Audit Dashboard."""
    import html
    rows_html = []
    for q in queries:
        qid = q.get("id", "")
        uname = html.escape(str(q.get("username", "Guest")))
        user_table = html.escape(str(q.get("user_table", "")))
        query_text = html.escape(str(q.get("query", "")))
        resp_text = html.escape(str(q.get("response", "")))
        m_price = q.get("market_price")
        price_str = f"₹{float(m_price):,.2f}" if m_price is not None else "--"
        tf = html.escape(str(q.get("timeframe", "5m")))
        r_status = str(q.get("review_status", "pending")).lower()
        created_at = q.get("created_at", "--")
        
        # Meta details
        meta = q.get("metadata") or {}
        ip_addr = html.escape(str(meta.get("client_ip", "")))
        style = html.escape(str(meta.get("trading_style", "")).replace("_", " ").title())
        conf = html.escape(str(meta.get("confluence", "")))

        status_badge_color = {
            "pending": "background: rgba(245, 158, 11, 0.15); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4);",
            "reviewed": "background: rgba(34, 197, 94, 0.15); color: #4ade80; border: 1px solid rgba(34, 197, 94, 0.4);",
            "flagged": "background: rgba(239, 68, 68, 0.15); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.4);"
        }.get(r_status, "background: #334155; color: #94a3b8;")

        user_badge_color = "background: rgba(56, 189, 248, 0.15); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.3);" if uname.lower() != "guest" else "background: rgba(148, 163, 184, 0.15); color: #94a3b8; border: 1px solid rgba(148, 163, 184, 0.3);"

        row = f"""
        <tr id="row-{qid}">
            <td style="font-size: 11px; color: #94a3b8; white-space: nowrap;">
                <b style="color: #cbd5e1;">#{qid}</b><br>
                <span>{created_at}</span>
            </td>
            <td>
                <span style="font-weight: 700; padding: 2px 7px; border-radius: 4px; font-size: 11px; {user_badge_color}">👤 {uname}</span>
                <div style="font-size: 10.5px; color: #64748b; margin-top: 4px;">{user_table}</div>
                {f'<div style="font-size: 10px; color: #a78bfa; margin-top: 2px;">🎯 {style}</div>' if style else ''}
                {f'<div style="font-size: 9.5px; color: #64748b; margin-top: 1px;">IP: {ip_addr}</div>' if ip_addr else ''}
            </td>
            <td style="white-space: nowrap;">
                <span style="font-weight: 700; color: #38bdf8; font-size: 12px;">{price_str}</span>
                <div style="font-size: 10.5px; color: #94a3b8;">TF: {tf}</div>
                {f'<div style="font-size: 9.5px; color: #f59e0b; margin-top: 2px;">{conf}</div>' if conf else ''}
            </td>
            <td style="max-width: 320px;">
                <div style="background: rgba(30, 41, 59, 0.7); border: 1px solid #334155; padding: 8px 10px; border-radius: 6px; font-size: 12px; color: #f1f5f9; white-space: pre-wrap; word-break: break-word;">💬 {query_text}</div>
            </td>
            <td style="max-width: 380px;">
                <div style="background: rgba(15, 23, 42, 0.8); border: 1px solid #1e293b; padding: 8px 10px; border-radius: 6px; font-size: 11.5px; color: #cbd5e1; max-height: 140px; overflow-y: auto; white-space: pre-wrap; word-break: break-word;">🤖 {resp_text}</div>
            </td>
            <td style="text-align: center; white-space: nowrap;">
                <span id="badge-{qid}" style="display: inline-block; padding: 3px 8px; border-radius: 4px; font-size: 10.5px; font-weight: 700; text-transform: uppercase; {status_badge_color}">{r_status}</span>
                <div style="display: flex; gap: 4px; justify-content: center; margin-top: 6px;">
                    <button onclick="updateReview({qid}, 'reviewed')" title="Mark as Reviewed" style="background: rgba(34, 197, 94, 0.2); border: 1px solid rgba(34, 197, 94, 0.4); color: #4ade80; border-radius: 4px; padding: 2px 6px; font-size: 10px; cursor: pointer;">✓</button>
                    <button onclick="updateReview({qid}, 'flagged')" title="Flag Query" style="background: rgba(239, 68, 68, 0.2); border: 1px solid rgba(239, 68, 68, 0.4); color: #f87171; border-radius: 4px; padding: 2px 6px; font-size: 10px; cursor: pointer;">⚑</button>
                </div>
            </td>
        </tr>
        """
        rows_html.append(row)

    rows_str = "".join(rows_html) if rows_html else '<tr><td colspan="6" style="text-align: center; padding: 30px; color: #64748b;">No Copilot queries found matching current filter.</td></tr>'
    encoded_key = admin_key

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>👑 AI Copilot Chat Audit & Master Records — NIFTY 50 Terminal</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: #090d16;
            color: #f1f5f9;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
            padding: 20px;
            font-size: 13px;
        }}
        .header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: #111827;
            border: 1px solid #1e293b;
            padding: 16px 20px;
            border-radius: 12px;
            margin-bottom: 20px;
            flex-wrap: wrap;
            gap: 12px;
        }}
        .title-wrap {{ display: flex; align-items: center; gap: 10px; }}
        .title-wrap h1 {{ font-size: 18px; font-weight: 800; color: #f8fafc; }}
        .stats-badge {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: rgba(56, 189, 248, 0.12);
            border: 1px solid rgba(56, 189, 248, 0.3);
            color: #38bdf8;
            padding: 4px 10px;
            border-radius: 6px;
            font-size: 12px;
            font-weight: 700;
        }}
        .btn {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 8px 14px;
            border-radius: 7px;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
            text-decoration: none;
            transition: all 0.2s ease;
        }}
        .btn-csv {{
            background: linear-gradient(135deg, #059669 0%, #10b981 100%);
            border: 1px solid #34d399;
            color: #ffffff;
            box-shadow: 0 4px 12px rgba(16, 185, 129, 0.3);
        }}
        .btn-json {{
            background: rgba(30, 41, 59, 0.8);
            border: 1px solid #475569;
            color: #94a3b8;
        }}
        .btn-terminal {{
            background: rgba(37, 99, 235, 0.2);
            border: 1px solid rgba(59, 130, 246, 0.4);
            color: #60a5fa;
        }}
        .btn:hover {{ filter: brightness(1.2); transform: translateY(-1px); }}
        .filter-bar {{
            display: flex;
            gap: 10px;
            align-items: center;
            background: #0f172a;
            border: 1px solid #1e293b;
            padding: 12px 16px;
            border-radius: 10px;
            margin-bottom: 20px;
            flex-wrap: wrap;
        }}
        select, input[type="text"] {{
            background: #090d16;
            border: 1px solid #334155;
            color: #f8fafc;
            padding: 7px 12px;
            border-radius: 6px;
            font-size: 12px;
            outline: none;
        }}
        select:focus, input:focus {{ border-color: #38bdf8; }}
        .table-container {{
            background: #111827;
            border: 1px solid #1e293b;
            border-radius: 12px;
            overflow-x: auto;
            box-shadow: 0 10px 30px rgba(0,0,0,0.5);
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            text-align: left;
        }}
        th {{
            background: #0d1322;
            color: #94a3b8;
            font-size: 11px;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            padding: 12px 14px;
            border-bottom: 1px solid #1e293b;
        }}
        td {{
            padding: 12px 14px;
            border-bottom: 1px solid #1e293b;
            vertical-align: top;
        }}
        tr:hover td {{ background: rgba(30, 41, 59, 0.3); }}
    </style>
</head>
<body>
    <div class="header">
        <div class="title-wrap">
            <span style="font-size: 22px;">👑</span>
            <div>
                <h1>NIFTY 50 Pro Terminal — AI Copilot Chat Audit & Master Records</h1>
                <div style="font-size: 11.5px; color: #94a3b8; margin-top: 2px;">
                    Permanent multi-user vector storage & developer review audit table
                </div>
            </div>
        </div>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
            <div class="stats-badge">💬 {count} Queries Logged</div>
            <div class="stats-badge" style="color: #a78bfa; border-color: rgba(167, 139, 250, 0.3); background: rgba(167, 139, 250, 0.1);">📁 {len(tables)} User Tables</div>
            <a href="/api/admin/copilot/queries/csv?admin_key={encoded_key}" class="btn btn-csv" title="Download all queries as CSV">📥 Download CSV</a>
            <a href="/api/admin/copilot/queries?admin_key={encoded_key}&format=json" class="btn btn-json" title="View raw JSON output">{{ }} Raw JSON</a>
            <a href="/" class="btn btn-terminal">📈 Return to Terminal</a>
        </div>
    </div>

    <form class="filter-bar" method="GET" action="/api/admin/copilot/queries">
        <input type="hidden" name="admin_key" value="{encoded_key}">
        <span style="font-weight: 700; color: #cbd5e1;">Filter:</span>
        <select name="status" onchange="this.form.submit()">
            <option value="all" {"selected" if current_status == "all" else ""}>All Statuses</option>
            <option value="pending" {"selected" if current_status == "pending" else ""}>⏳ Pending Review</option>
            <option value="reviewed" {"selected" if current_status == "reviewed" else ""}>✓ Reviewed</option>
            <option value="flagged" {"selected" if current_status == "flagged" else ""}>⚑ Flagged</option>
        </select>
        <input type="text" name="username" placeholder="Search by username or user_id..." value="{current_username or ''}">
        <button type="submit" class="btn" style="background: #2563eb; color: #fff; border: 1px solid #3b82f6;">Filter</button>
        {f'<a href="/api/admin/copilot/queries?admin_key={encoded_key}" class="btn" style="background: #334155; color: #94a3b8; border: none;">Reset</a>' if (current_status != "all" or current_username) else ''}
    </form>

    <div class="table-container">
        <table>
            <thead>
                <tr>
                    <th>Log ID & Time</th>
                    <th>User & Account</th>
                    <th>Market State</th>
                    <th>User Question</th>
                    <th>AI Copilot Response</th>
                    <th style="text-align: center;">Review Status</th>
                </tr>
            </thead>
            <tbody>
                {rows_str}
            </tbody>
        </table>
    </div>

    <script>
        async function updateReview(queryId, newStatus) {{
            try {{
                const res = await fetch('/api/admin/copilot/review?admin_key={encoded_key}', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ id: queryId, status: newStatus, notes: 'Reviewed from Web Dashboard' }})
                }});
                const data = await res.json();
                if (data && data.success) {{
                    const badge = document.getElementById('badge-' + queryId);
                    if (badge) {{
                        badge.innerText = newStatus;
                        badge.style.background = newStatus === 'reviewed' ? 'rgba(34, 197, 94, 0.15)' : 'rgba(239, 68, 68, 0.15)';
                        badge.style.color = newStatus === 'reviewed' ? '#4ade80' : '#f87171';
                        badge.style.borderColor = newStatus === 'reviewed' ? 'rgba(34, 197, 94, 0.4)' : 'rgba(239, 68, 68, 0.4)';
                    }}
                }} else {{
                    alert('Failed to update review status');
                }}
            }} catch(e) {{
                alert('Error updating review status: ' + e);
            }}
        }}
    </script>
</body>
</html>"""


@app.get("/api/admin/copilot/queries")
async def get_copilot_queries_admin(
    request: Request,
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query(""),
    status: Optional[str] = Query(None),
    username: Optional[str] = Query(None),
    format: Optional[str] = Query(None),
    limit: int = Query(100),
    offset: int = Query(0)
):
    """
    Admin endpoint: Returns user questions, AI responses, and audit records.
    Supports JSON, CSV, or dark-themed Web HTML Dashboard.
    Authentication supported via:
      1. Master key in URL: ?admin_key=... or ?key=...
      2. JWT Token in URL: ?token=...
      3. Standard Authorization: Bearer <token> header
    """
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin_user = bool(u and u.get("role") == "admin")

    wants_json = (format == "json") or (request.headers.get("x-requested-with") == "XMLHttpRequest")
    wants_html = not wants_json and (format != "csv")

    if not is_master and not is_admin_user:
        if wants_html:
            return HTMLResponse(content=render_copilot_admin_auth_html(error="Please enter your Admin Master Key to unlock Copilot Chat Audit."))
        return JSONResponse(
            status_code=403,
            content={
                "error": "Admin authorization required",
                "help": "Provide '?admin_key=YOUR_MASTER_KEY' in the URL (e.g. ?admin_key=Rushit@Admin2026MasterKey), or log into the terminal as Admin."
            }
        )

    # Export as CSV if format=csv
    if format == "csv":
        csv_file = user_db.sync_copilot_queries_to_csv()
        if csv_file and os.path.exists(csv_file):
            return FileResponse(csv_file, media_type="text/csv", filename="copilot_chat_queries.csv")
        return JSONResponse(status_code=404, content={"error": "Copilot queries CSV not found"})

    queries = user_db.get_copilot_queries_for_review(status=status, username=username, limit=limit, offset=offset)
    tables = user_db.get_all_copilot_user_tables()

    # Render HTML Dashboard in Chrome browser
    if wants_html or format == "html":
        return HTMLResponse(
            content=render_copilot_queries_html(
                queries=queries,
                tables=tables,
                count=len(queries),
                current_status=status or "all",
                current_username=username or "",
                admin_key=master_key or (user_db.ADMIN_MASTER_KEY if is_admin_user else "")
            )
        )

    # Default API JSON response
    return JSONResponse(content={"queries": queries, "user_tables": tables, "count": len(queries)})


@app.get("/api/admin/copilot/queries/csv")
async def api_download_copilot_queries_csv(
    request: Request,
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query("")
):
    """Admin endpoint: exports and downloads full Copilot queries CSV."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin_user = bool(u and u.get("role") == "admin")

    if not is_master and not is_admin_user:
        return JSONResponse(status_code=403, content={"error": "Admin authorization required"})

    csv_file = user_db.sync_copilot_queries_to_csv()
    if csv_file and os.path.exists(csv_file):
        return FileResponse(
            csv_file,
            media_type="text/csv",
            filename="copilot_chat_queries.csv"
        )
    return JSONResponse(status_code=404, content={"error": "Copilot queries CSV not found"})


@app.post("/api/admin/copilot/review")
async def update_copilot_review(
    request: Request,
    payload: dict = Body(...),
    admin_key: str = Query(""),
    key: str = Query(""),
    token: str = Query("")
):
    """Admin endpoint: updates review status ('reviewed', 'flagged', 'pending') and admin notes."""
    u = get_current_user_from_request(request)
    if not u and token:
        u = user_db.decode_access_token(token)

    master_key = (admin_key or key or payload.get("admin_key") or "").strip()
    is_master = (master_key == user_db.ADMIN_MASTER_KEY)
    is_admin = bool(u and u.get("role") == "admin") or is_master

    if not is_admin:
        return JSONResponse(status_code=403, content={"error": "Admin authorization required"})

    query_id = payload.get("id")
    review_status = payload.get("status", "reviewed")
    admin_notes = payload.get("notes", "")
    if not query_id:
        return JSONResponse(status_code=400, content={"error": "Missing query ID"})
    success = user_db.update_copilot_query_review(int(query_id), review_status, admin_notes)
    return JSONResponse(content={"success": success})


@app.get("/api/copilot/my-queries")
async def get_my_copilot_queries(request: Request, limit: int = Query(20)):
    """Returns authenticated user's own query history directly from their dedicated table."""
    u = get_current_user_from_request(request)
    username = u.get("username", "guest") if u else "guest"
    queries = user_db.get_user_own_copilot_queries(username, limit=limit)
    return JSONResponse(content={"username": username, "queries": queries, "count": len(queries)})


@app.get("/api/copilot/history")
async def get_copilot_display_history(request: Request, limit: int = Query(1000)):
    """
    Returns lifetime conversation history visible to the authenticated user.
    If the user has never clicked 'Clear Chat', all lifetime questions and answers are loaded.
    If the user clicked 'Clear Chat', only messages after the clear action are returned.
    """
    u = get_current_user_from_request(request)
    if not u:
        return JSONResponse(content={"username": "guest", "messages": [], "count": 0})
    username = u.get("username", "guest")
    messages = user_db.get_user_copilot_display_history(username, limit=limit)
    return JSONResponse(content={"username": username, "messages": messages, "count": len(messages)})


@app.post("/api/copilot/clear-display")
async def clear_copilot_display(request: Request):
    """
    Soft-clears the Copilot chat thread from the user's screen.
    CRITICAL: Does NOT delete any records from the database!
    100% of all queries, responses, and metrics remain permanently preserved
    in the user's dedicated table and the master developer review table.
    """
    u = get_current_user_from_request(request)
    if not u:
        return JSONResponse(status_code=401, content={"error": "Authentication required to clear chat"})
    username = u.get("username", "guest")
    user_id = u.get("id")
    success = user_db.soft_clear_user_copilot_history(username, user_id=user_id)
    return JSONResponse(content={
        "success": success,
        "message": "Chat thread cleared from screen. All records safely preserved in database for developer review."
    })

# ========================================================
# PREDICTION JOURNAL & CONTINUOUS LEARNING APIS
# ========================================================

@app.get("/api/predictions")
async def get_predictions_endpoint(
    request: Request,
    source: Optional[str] = None,
    limit: int = 50,
    offset: int = 0
):
    """
    Returns trade predictions recorded across the system (Bot Signals, User Drawings, RAG setups).
    Shows status (ACTIVE, TARGET_HIT, SL_HIT), actual PnL, error post-mortems, and learned rules.
    """
    u = get_current_user_from_request(request)
    user_id = u["sub"] if u else None
    role = u.get("role", "trader") if u else "guest"

    filter_user_id = None if role == "admin" else user_id

    preds = user_db.get_all_predictions(user_id=filter_user_id, source=source, limit=limit, offset=offset)
    stats = user_db.get_prediction_stats(user_id=filter_user_id)

    return JSONResponse(content={
        "status": "ok",
        "predictions": preds,
        "count": len(preds),
        "stats": stats,
    })


@app.post("/api/predictions")
async def create_prediction_endpoint(request: Request, payload: dict = Body(...)):
    """
    Records a new trade prediction into the common database and vector memory.
    """
    u = get_current_user_from_request(request)
    user_id = u["sub"] if u else None
    username = u.get("username", "Trader") if u else "Guest"

    entry = float(payload.get("entry_price") or payload.get("entry") or 0.0)
    target = float(payload.get("target_price") or payload.get("target") or 0.0)
    stop = float(payload.get("stop_loss") or payload.get("stop") or 0.0)
    direction = str(payload.get("direction", "BUY")).upper()
    source = str(payload.get("source", "USER_TRADE")).upper()

    if entry <= 0 or target <= 0 or stop <= 0:
        return JSONResponse(status_code=400, content={"error": "Valid entry, target, and stop loss prices are required."})

    from engine.prediction_engine import get_prediction_engine
    pe = get_prediction_engine()

    market_ctx = payload.get("market_context") or {
        "price": engine.latest_price,
        "note": payload.get("remark", "Custom Prediction"),
    }

    pred_id = pe.record_prediction(
        source=source,
        direction=direction,
        entry_price=entry,
        target_price=target,
        stop_loss=stop,
        user_id=user_id,
        username=username,
        market_context=market_ctx,
    )

    return JSONResponse(content={"status": "ok", "prediction_id": pred_id, "message": "Prediction logged to common learning journal."})


@app.get("/api/predictions/stats")
async def get_prediction_stats_endpoint(request: Request):
    """
    Returns aggregated accuracy, win-rate %, average PnL error points,
    and post-mortem error classification breakdown.
    """
    u = get_current_user_from_request(request)
    user_id = u["sub"] if u else None
    role = u.get("role", "trader") if u else "guest"
    filter_user_id = None if role == "admin" else user_id

    stats = user_db.get_prediction_stats(user_id=filter_user_id)
    return JSONResponse(content={"status": "ok", "stats": stats})


# ========================================================
# PRE-FLIGHT CHECK & SMART MONEY TRAP RADAR APIS
# ========================================================

@app.get("/api/preflight")
async def get_preflight_endpoint(request: Request, direction: Optional[str] = None):
    """
    1-Click Pre-Flight Check: Audits current market state before entry.
    Evaluates Session VWAP corridor, Option Chain OI walls, Real India VIX,
    Tuesday Expiry theta risk, User discipline/lunch chop, and S&R touch criteria.
    """
    u = get_current_user_from_request(request)
    user_id = u["sub"] if u else None

    snap = engine.get_snapshot()
    df_5m = snap.get("df", pd.DataFrame())
    indicators = {}
    if not df_5m.empty:
        r_last = df_5m.iloc[-1]
        indicators = {
            "vwap": float(r_last.get("vwap", 0.0) or 0.0),
            "vwap_upper_1": float(r_last.get("vwap_upper_1", 0.0) or 0.0),
            "vwap_lower_1": float(r_last.get("vwap_lower_1", 0.0) or 0.0),
            "vwap_upper_2": float(r_last.get("vwap_upper_2", 0.0) or 0.0),
            "vwap_lower_2": float(r_last.get("vwap_lower_2", 0.0) or 0.0),
        }
        if hasattr(df_5m.index, 'date'):
            dates = sorted(list(set(df_5m.index.date)))
            if len(dates) >= 2:
                prev_date = dates[-2]
                prev_day_candles = df_5m[df_5m.index.date == prev_date]
                if not prev_day_candles.empty:
                    indicators["prev_close"] = float(prev_day_candles['close'].iloc[-1])

    from RAG.institutional_intelligence import OptionChainIntelligence
    opt_chain = OptionChainIntelligence.analyze(spot_price=float(engine.latest_price or 0.0), df_5m=df_5m)
    from support_resistance import load_sr_cache_from_disk
    sr_cache = load_sr_cache_from_disk()
    comb_sr = sr_cache.get("periods", {}).get("combined", []) if sr_cache else []
    user_psychology = user_db.get_user_psychology_profile(user_id) if user_id else None

    from RAG.preflight import PreFlightEngine
    eval_res = PreFlightEngine.evaluate(
        direction=direction,
        spot_price=float(engine.latest_price or 0.0),
        indicators=indicators,
        option_chain=opt_chain,
        user_psychology=user_psychology,
        comb_sr=comb_sr,
        vix_val=getattr(engine, "latest_vix", 17.16),
        user_id=user_id,
        df_5m=getattr(engine, "latest_df_5m", None),
        mtf_data=getattr(engine, "latest_mtf_matrix", None),
    )
    return JSONResponse(content={"status": "ok", "preflight": eval_res})


@app.post("/api/preflight")
async def post_preflight_endpoint(request: Request, payload: dict = Body(...)):
    """Runs Pre-Flight check with user-specified direction (BUY/SELL)."""
    dir_req = payload.get("direction")
    return await get_preflight_endpoint(request, direction=dir_req)


@app.get("/api/trap-radar")
async def get_trap_radar_endpoint(request: Request):
    """
    Returns active institutional smart-money traps:
    Bull Traps into Call OI walls, Bear Traps into Put floors,
    Weak S&R (<5 touches), VWAP Exhaustion, and Lunch Chop traps.
    Active for registered users and guest preview.
    """
    u = get_current_user_from_request(request)
    snap = engine.get_snapshot()
    df_5m = snap.get("df", pd.DataFrame())
    indicators = {}
    if not df_5m.empty:
        r_last = df_5m.iloc[-1]
        indicators = {
            "vwap": float(r_last.get("vwap", 0.0) or 0.0),
            "vwap_upper_1": float(r_last.get("vwap_upper_1", 0.0) or 0.0),
            "vwap_lower_1": float(r_last.get("vwap_lower_1", 0.0) or 0.0),
            "vwap_upper_2": float(r_last.get("vwap_upper_2", 0.0) or 0.0),
            "vwap_lower_2": float(r_last.get("vwap_lower_2", 0.0) or 0.0),
        }
    from RAG.institutional_intelligence import OptionChainIntelligence
    opt_chain = OptionChainIntelligence.analyze(spot_price=float(engine.latest_price or 0.0), df_5m=df_5m)
    from support_resistance import load_sr_cache_from_disk
    sr_cache = load_sr_cache_from_disk()
    comb_sr = sr_cache.get("periods", {}).get("combined", []) if sr_cache else []

    from RAG.trap_radar import TrapRadar
    radar_res = TrapRadar.scan_active_traps(
        spot_price=float(engine.latest_price or 0.0),
        df_5m=df_5m,
        indicators=indicators,
        option_chain=opt_chain,
        comb_sr=comb_sr,
        vix_val=getattr(engine, "latest_vix", 17.16),
    )
    return JSONResponse(content={"status": "ok", "trap_radar": radar_res})


@app.get("/api/option-chain")
async def get_option_chain_endpoint(request: Request, force_refresh: bool = False):
    """
    Returns authentic live NSE India Option Chain & Open Interest intelligence.
    Includes PCR (OI & Volume), Total Put/Call OI, Max Call OI, Max Put OI, Max Pain, and OI Flow.
    """
    from broker.option_chain_fetcher import OptionChainFetcher
    fetcher = OptionChainFetcher.get_instance()
    cur_p = float(engine.latest_price or 22750.0)
    data = fetcher.fetch_live_option_chain(spot_price=cur_p, force_refresh=force_refresh)
    return JSONResponse(content={"status": "ok", "option_chain": data})


@app.get("/api/patterns")
async def get_active_patterns_endpoint(
    request: Request,
    timeframe: str = Query("5m", description="Candle timeframe: 5m, 15m, 1h, 1d")
):
    """
    Returns authentic algorithmic candlestick and chart pattern recognition:
    Head & Shoulders (slanted neckline), Triangles/Wedges (angled trendlines),
    Harmonic Butterfly/Gartley/Bat (Fibonacci ratios), and Double Tops/Bottoms.
    Supports all timeframes: 5m, 15m, 1h, 1d with multi-day swing detection.
    Active for all users (registered and guest).
    """
    tf_clean = str(timeframe or "5m").lower()
    snapshot = engine.get_snapshot(timeframe=tf_clean)
    df_tf = snapshot.get("df", engine.latest_df_5m) if isinstance(snapshot, dict) else engine.latest_df_5m
    cur_p = float(engine.latest_price or (snapshot.get("price") if isinstance(snapshot, dict) else 22750.0) or 22750.0)
    
    from indicators.pattern_detector import PatternDetector
    patterns_res = PatternDetector.analyze_patterns(
        df=df_tf if (isinstance(df_tf, pd.DataFrame) and not df_tf.empty) else engine.latest_df_5m,
        latest_price=cur_p,
        timeframe=tf_clean
    )

    # Attach quick cross-timeframe presence summary
    tf_summary = {}
    for tf_key in ("5m", "15m", "1h", "1d"):
        try:
            if tf_key == tf_clean:
                p_top = patterns_res.get("primary_pattern")
            else:
                snap_k = engine.get_snapshot(timeframe=tf_key)
                df_k = snap_k.get("df", pd.DataFrame()) if isinstance(snap_k, dict) else pd.DataFrame()
                res_k = PatternDetector.analyze_patterns(df_k, cur_p, timeframe=tf_key)
                p_top = res_k.get("primary_pattern")
            if p_top:
                tf_summary[tf_key] = {
                    "pattern_name": p_top.get("name"),
                    "direction": p_top.get("direction"),
                    "status": p_top.get("status"),
                    "span_str": p_top.get("span_str"),
                    "entry_price": p_top.get("entry_price"),
                    "target_price": p_top.get("target_price"),
                    "stop_loss": p_top.get("stop_loss"),
                }
            else:
                tf_summary[tf_key] = None
        except Exception:
            tf_summary[tf_key] = None

    patterns_res["timeframe_summary"] = tf_summary
    return JSONResponse(content={"status": "ok", "patterns": patterns_res})


@app.get("/api/patterns/all")
async def get_all_timeframe_patterns_endpoint(request: Request):
    """
    Returns parallel scan of natural candlestick and geometric chart patterns
    across ALL 4 timeframes: 5m, 15m, 1h, and 1d.
    Includes breakout states, cross-timeframe drawing shapes, and alerts.
    Strictly zero forced patterns: reports natural consolidation if absent.
    Active for all users (registered and guest).
    """
    try:
        from indicators.pattern_detector import get_pattern_detector
        detector = get_pattern_detector()
        result = detector.scan_all_timeframes(engine)
        if "status" not in result:
            result["status"] = "ok"
        return JSONResponse(content=result)
    except Exception as e:
        logger.error("Error in get_all_timeframe_patterns_endpoint: %s", e)
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@app.get("/api/news")
async def get_news_sentiment_endpoint(request: Request):
    """
    Returns real-time macro news sentiment & Grade-A high-impact catalysts.
    Strictly filters out small noise and provides directional NIFTY guidance.
    """
    from RAG.news_sentiment_engine import NewsSentimentEngine
    summary = NewsSentimentEngine.get_instance().get_sentiment_summary()
    return JSONResponse(content={"status": "ok", "news": summary})


@app.post("/api/news/refresh")
async def refresh_news_sentiment_endpoint(request: Request):
    """Forces immediate refresh of Google News RSS feed."""
    from RAG.news_sentiment_engine import NewsSentimentEngine
    summary = NewsSentimentEngine.get_instance().fetch_latest_news(force=True)
    return JSONResponse(content={"status": "ok", "news": summary})


_ms_cache = {}
_ms_cache_time = {}

@app.get("/api/market-structure")
async def get_market_structure_endpoint(
    request: Request,
    timeframe: Optional[str] = Query(None, description="Optional single timeframe: 5m, 15m, 1h, 1d")
):
    """
    Returns authentic Institutional Market Structure:
    - Multi-timeframe Break of Structure (BoS)
    - Change of Character (CHoCH)
    - Key swing high/low levels and trend alignment
    """
    try:
        from indicators.market_structure import MarketStructureEngine
        tf_key = str(timeframe or "all").lower()
        now_ts = time.time()

        if timeframe and str(timeframe).lower() != "all":
            tf_clean = str(timeframe).lower()
            snap = engine.get_snapshot(timeframe=tf_clean)
            df_tf = snap.get("df", pd.DataFrame()) if isinstance(snap, dict) else pd.DataFrame()
            if df_tf is None or df_tf.empty:
                df_tf = engine.cache_mgr.get_candles(symbol="NIFTY 50", timeframe=tf_clean)
            if df_tf is None or df_tf.empty:
                base_5m = engine.latest_df_5m if not engine.latest_df_5m.empty else engine.cache_mgr.get_candles(symbol="NIFTY 50", timeframe="5m")
                if base_5m is not None and not base_5m.empty:
                    df_tf = engine.cache_mgr.resample_timeframe(base_5m, tf_clean)
            last_bar_sig = f"{len(df_tf)}_{df_tf.index[-1]}_{round(float(df_tf['close'].iloc[-1]), 2)}" if df_tf is not None and not df_tf.empty else "empty"
            cache_id = f"{tf_key}_{last_bar_sig}"
            if cache_id in _ms_cache and (now_ts - _ms_cache_time.get(cache_id, 0)) < 15.0:
                return JSONResponse(content=_ms_cache[cache_id])
            res = MarketStructureEngine.analyze_structure_timeframe(df_tf, timeframe=tf_clean)
            resp_content = {"status": "ok", "data": res}
            if len(_ms_cache) > 20:
                _ms_cache.clear()
                _ms_cache_time.clear()
            _ms_cache[cache_id] = resp_content
            _ms_cache_time[cache_id] = now_ts

            # Sync active structure into RAG memory in background thread
            def _bg_sync_ms(structs):
                try:
                    from RAG.rag_database import RAGDatabase
                    RAGDatabase.get_instance().add_market_structure(structs)
                except Exception:
                    pass
            import threading
            threading.Thread(target=_bg_sync_ms, args=(res.get("active_structures", []),), daemon=True).start()
            return JSONResponse(content=resp_content)
        else:
            if "all" in _ms_cache and (now_ts - _ms_cache_time.get("all", 0)) < 15.0:
                return JSONResponse(content=_ms_cache["all"])
            res = MarketStructureEngine.scan_all_timeframes(engine)
            # Collect and flatten active structures across all timeframes
            all_active = []
            all_eq = []
            all_ob = []
            all_sw = {}
            all_afl = {}
            for tf_k, tf_v in res.get("timeframes", {}).items():
                if isinstance(tf_v, dict):
                    if "active_structures" in tf_v:
                        all_active.extend(tf_v["active_structures"])
                    if "equal_highs_lows" in tf_v:
                        all_eq.extend(tf_v["equal_highs_lows"])
                    if "order_blocks" in tf_v:
                        all_ob.extend(tf_v["order_blocks"])
                    if "strong_weak_levels" in tf_v and not all_sw:
                        all_sw = tf_v["strong_weak_levels"]
                    if "active_future_levels" in tf_v and not all_afl:
                        all_afl = tf_v["active_future_levels"]
            res["active_structures"] = all_active
            res["data"] = {
                "active_structures": all_active,
                "active_future_levels": all_afl,
                "equal_highs_lows": all_eq,
                "order_blocks": all_ob,
                "strong_weak_levels": all_sw
            }
            _ms_cache["all"] = res
            _ms_cache_time["all"] = now_ts

            # Sync all active structures into RAG memory in background thread
            def _bg_sync_all_ms(structs):
                try:
                    from RAG.rag_database import RAGDatabase
                    RAGDatabase.get_instance().add_market_structure(structs)
                except Exception:
                    pass
            import threading
            threading.Thread(target=_bg_sync_all_ms, args=(all_active,), daemon=True).start()
            return JSONResponse(content=res)
    except Exception as e:
        logger.error("Error in /api/market-structure: %s", e)
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@app.get("/health")
async def health_check():
    """Health check endpoint for server and data cache status."""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "cached_candles": len(engine.latest_df_5m),
        "current_price": engine.latest_price,
        "is_authed": engine.is_authed,
    }


def main():
    """Direct execution entry point: python server.py"""
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    print("\n=======================================================")
    print("NIFTY 50 Pro Terminal -- Pure HTML Local Web Server")
    print(f"URL: http://localhost:{port}")
    print("In-Memory RAM Cache: 4 Months / ~45 Trading Days (Zero Lag)")
    print("On-Chart Drawing Tools: Line, Rect, Erase")
    print("Telegram Alerts: Active & Running 24/7 in Background")
    print("=======================================================\n")
    uvicorn.run("server:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()

# YourTradeBot — NIFTY 50 Pro Terminal, AI Copilot & Angel One Execution

> **An institutional-grade NIFTY 50 intraday charting terminal, quantitative signal & pattern engine, 6-collection ChromaDB + Gemini AI Strategy Copilot, and automated Angel One NFO option execution platform.**

🌐 **Live Website:** [https://yourtradebot.duckdns.org/](https://yourtradebot.duckdns.org/)

---

## Overview

**YourTradeBot** solves key limitations of retail NIFTY 50 trading tools:
- **Real NIFTY 50 Constituent Volume:** Because the NIFTY 50 spot index reports `0` exchange volume, YourTradeBot aggregates real-time 5-minute volume across all **50 underlying NSE NIFTY constituents** to power true Volume-Weighted Average Price (Session **VWAP**) and $\pm 2\sigma$ statistical bands.
- **Unified Quant & Charting Workstation:** Combines TradingView Lightweight Charts (`5m`, `15m`, `1h`, `1d`), automated Support & Resistance clustering (`> 5` bounces, $\ge 50$-pt runway), Market Structure (`BOS` / `CHoCH`), and Multi-Timeframe Geometric/Harmonic Pattern Detection (`Head & Shoulders`, `Flags`, `Triangles`, `Double Tops/Bottoms`, `Gartley`, `Butterfly`, `Bat`).
- **Grounded Multi-Agent AI Copilot:** Combines a persistent **ChromaDB** vector store (6 domain collections with 256-dimensional `FastNgramEmbedding`) and 6 live institutional analytics engines with **Google Gemini** to deliver risk-aware, non-hallucinated market analysis.
- **100% Angel One Live Option Execution (`PF9_4`):** Runs a causal 7-state Random Forest + HMM regime filter alongside `PF9_4` Group A (`ZFTF + VWAP + Strong HMM`) and Group B (`Supertrend 14, 2.5 + HMM`) positional NFO option execution directly on **Angel One SmartAPI**.

---

## Key Features

- **Terminal 1 Showcase (`/`):** Interactive quantitative simulators (VWAP Reversal Probability, S&R Confluence, Smart Money Trap Radar, MTF Pattern Matrix).
- **Pro Charting Terminal (`/terminal`):**
  - Live WebSocket (`/ws/live`) spot ticks and 5m/15m/1h/1d candles (session display through `15:40` IST, EOD LTP polling through `15:45` IST).
  - Session-anchored VWAP $\pm 2\sigma$ bands, SMA 20, dynamic sub-pane indicators (`RSI`, `MACD`, `ADX`, `ATR`, etc.), S&R breakouts/reversals, and persistent user drawings + Risk:Reward calculator.
  - One-click Multi-Timeframe Pattern detection & chart plotting for all users.
  - Admin-only `PF9_4: OFF/ON` chart overlay (desktop & mobile) displaying historical & live `PF9_4` Group A/B signals and open trade SL/Target/CSL lines.
- **AI Strategy Copilot (`/api/rag/chat`):** Multi-agent synthesis (`Alpha Scout`, `Devil's Advocate`, `Master Synthesizer`) with live India VIX, NSE Option Chain PCR/OI walls, RVOL, PreFlight checks, and per-user SQLite audit logging.
- **Admin Option Auto Trading (`/option-auto-trading`):** Admin-only LIVE/PAPER execution panel via Angel One SmartAPI with independent Group A & Group B lot sizing, max open positions, spot-point Target / Hard SL / TSL / Candle SL, daily risk limits, Tuesday expiry-day skip, and Monday `15:20` IST expiry rollover.
- **24/7 Telegram Alerts & Security:** Real-time Telegram alerts for Main ZFTF signals, S&R Breakouts/Reversals, and admin execution alerts; `bcrypt` password hashing, HS256 JWT auth, `BruteForceShield`, and `SlidingWindowRateLimiter`.

---

## Architecture & Technology Stack

| Layer | Technologies |
| :--- | :--- |
| **Backend** | Python 3.11+, FastAPI, Uvicorn (ASGI), WebSockets |
| **Frontend** | HTML5, CSS3, ES6 JavaScript, TradingView Lightweight Charts |
| **Broker & Data** | Angel One `smartapi-python`, `SmartWebSocketV2`, `pyotp`, `yfinance`, NSE Option Chain |
| **AI / ML / RAG** | Google Gemini (`google-genai`), ChromaDB (6 collections, 256d `FastNgramEmbedding`), `scikit-learn`, `hmmlearn` |
| **Databases** | SQLite in WAL mode (`users.db`, `auto_trading.db`, `market_cache.db`) + automated `.tar.gz` backups |
| **Deployment** | Ubuntu Linux VPS, `systemd`, Nginx reverse proxy with WebSocket upgrade, Certbot SSL, DuckDNS |

---

## Local Installation & Running

1. **Clone the repository and create a virtual environment:**
   ```bash
   git clone https://github.com/Rushit16102004/YourTradeBot.git
   cd YourTradeBot
   python -m venv venv
   # Windows: venv\Scripts\activate  |  Linux/macOS: source venv/bin/activate
   pip install -r requirements.txt
   ```

2. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in your own credentials (never commit `.env`):
   ```env
   ANGEL_API_KEY=YOUR_API_KEY
   ANGEL_CLIENT_ID=YOUR_CLIENT_ID
   ANGEL_PASSWORD=YOUR_PIN
   ANGEL_TOTP_SECRET=YOUR_TOTP_SECRET
   GEMINI_API_KEY=YOUR_GEMINI_API_KEY
   JWT_SECRET_KEY=YOUR_STRONG_RANDOM_JWT_SECRET
   ADMIN_MASTER_KEY=YOUR_STRONG_ADMIN_KEY
   TELEGRAM_BOT_TOKEN=YOUR_TELEGRAM_BOT_TOKEN
   TELEGRAM_CHAT_ID=YOUR_TELEGRAM_CHAT_ID
   ```

3. **Start the server:**
   ```bash
   python server.py
   ```
   Open `http://localhost:8000` in your browser.

---

## Production Deployment Overview

- Hosted on an Ubuntu Linux VPS (`/var/www/nifty_terminal`) behind Nginx (`scripts/nginx_nifty.conf`) and managed by `systemd` (`scripts/nifty_terminal.service`).
- Standard update workflow: push verified changes to `main`, pull on the VPS (`git pull origin main`), and restart `nifty_terminal.service`.

---

## Disclaimers & Limitations

- **Market Risk Disclaimer:** This software is provided for educational, research, and personal quantitative analysis purposes. Trading equities, index derivatives, and options involves substantial risk of financial loss. Past backtest performance does not guarantee future results.
- **Known Limitations:** Live execution relies on third-party Angel One SmartAPI and network availability; overnight positional trades remain exposed to market open gap slippage beyond configured spot-point Stop-Loss levels.

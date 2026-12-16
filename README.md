# YourTradeBot (`V265.2`) — NIFTY 50 Pro Terminal & AI Strategy Copilot

> **An institutional-grade NIFTY 50 intraday charting terminal, systematic quantitative signal & pattern engine, multi-agent AI Strategy Copilot, and automated option execution platform.**

🌐 **Live Website:** [https://yourtradebot.duckdns.org/](https://yourtradebot.duckdns.org/)

---

## Overview

**YourTradeBot** solves key limitations of retail NIFTY 50 trading tools:
- **Real NIFTY 50 Constituent Volume:** Because the NIFTY 50 spot index reports `0` exchange volume, YourTradeBot aggregates real-time 5-minute volume across all **50 underlying NSE NIFTY constituents** to power true Volume-Weighted Average Price (Session **VWAP**) and $\pm 2\sigma$ statistical bands.
- **Unified Quant & Charting Workstation:** Combines TradingView Lightweight Charts (`5m`, `15m`, `1h`, `1d`), automated Support & Resistance clustering, Market Structure (`BOS` / `CHoCH`), and Multi-Timeframe Geometric/Harmonic Pattern Detection (`Head & Shoulders`, `Flags`, `Triangles`, `Double Tops/Bottoms`, `Gartley`, `Butterfly`, `Bat`).
- **Grounded Multi-Agent AI Copilot:** Combines a persistent **ChromaDB** vector store (6 domain collections with 256-dimensional `FastNgramEmbedding`) and 6 live institutional analytics engines with **Google Gemini** to deliver risk-aware, non-hallucinated market analysis.
- **Automated Broker Integration & Regime Filtering:** Combines a causal 7-state machine learning regime classifier with proprietary systematic strategies and automated NFO option order execution via **Angel One SmartAPI**.

---

## Key Features

- **Terminal 1 Showcase (`/`):** Interactive quantitative simulators (VWAP Reversal Probability, S&R Confluence, Smart Money Trap Radar, MTF Pattern Matrix).
- **Pro Charting Terminal (`/terminal`):**
  - Live WebSocket (`/ws/live`) spot ticks and multi-timeframe candles (`5m`, `15m`, `1h`, `1d`).
  - Session-anchored VWAP $\pm 2\sigma$ bands, moving averages, dynamic sub-pane indicators (`RSI`, `MACD`, `ADX`, `ATR`, etc.), S&R breakouts/reversals, and persistent user drawings + Risk:Reward position calculator.
  - One-click Multi-Timeframe Pattern detection and chart plotting for all users.
  - Admin-only proprietary strategy signal overlay and control panel.
- **AI Strategy Copilot (`/api/rag/chat`):** Multi-agent synthesis (`Alpha Scout`, `Devil's Advocate`, `Master Synthesizer`) with live India VIX, NSE Option Chain PCR/OI walls, RVOL, PreFlight checks, and per-user SQLite audit logging.
- **Admin Automated Execution Panel (`/option-auto-trading`):** Admin-only LIVE/PAPER execution dashboard with independent lot sizing, max open position controls, spot-point risk parameters, daily risk limits, and CSV exports.
- **24/7 Telegram Alerts & Security:** Real-time Telegram alerts for systematic strategy signals, S&R Breakouts/Reversals, and admin execution alerts; `bcrypt` password hashing, HS256 JWT auth, brute-force protection, and sliding-window rate limiting.

---

## Architecture & Technology Stack

| Layer | Technologies |
| :--- | :--- |
| **Backend** | Python 3.11+, FastAPI, Uvicorn (ASGI), WebSockets |
| **Frontend** | HTML5, CSS3, ES6 JavaScript, TradingView Lightweight Charts |
| **AI / ML / RAG** | Google Gemini (`google-genai`), ChromaDB (6 collections, 256d `FastNgramEmbedding`), `scikit-learn`, `hmmlearn` |
| **Broker & Data** | Angel One `smartapi-python`, `SmartWebSocketV2`, `pyotp`, `yfinance`, NSE Option Chain |
| **Databases** | SQLite in WAL mode + automated backups |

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

## Disclaimers & Limitations

- **Market Risk Disclaimer:** This software is provided for educational, research, and personal quantitative analysis purposes. Trading equities, index derivatives, and options involves substantial risk of financial loss. Past backtest performance does not guarantee future results.
- **Known Limitations:** Live execution relies on third-party broker API and network availability; overnight positional trades remain exposed to market open gap slippage beyond configured Stop-Loss levels.

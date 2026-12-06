# Option Auto Trading (`live_execution/`) — VPS Deployment Checklist

> **Security Note:** Never commit `.env`, API keys, TOTP secrets, or SQLite `.db` files to GitHub.

## 1. Install Required Python Libraries on VPS
Activate your VPS virtual environment and install the HMM & Groww packages:
```bash
source venv/bin/activate
pip install -r live_execution/requirements_live_execution.txt
```

## 2. Configure Groww Credentials in Server `.env`
Add the following keys to `.env` on the server (with static IP `130.210.26.32` whitelisted in Groww):
```env
GROWW_API_KEY=
GROWW_TOTP_SECRET=
# Or if using API Secret / pre-generated token:
GROWW_API_SECRET=
GROWW_ACCESS_TOKEN=
GROWW_STATIC_IP=130.210.26.32
```

## 3. Pre-Market Verification (Admin Only)
1. Log in as **Admin** at `https://yourtradebot.duckdns.org`.
2. Open **⚡ Option Auto Trading** from the menu.
3. Verify:
   - **Today's Live Trading** switch is **OFF** (default).
   - **Groww Broker, Contracts & Safety** shows `Groww API Ready`, `Static IP: 130.210.26.32`, and the correct upcoming **Tuesday Expiry** & **Lot Size (65)**.
   - **HMM Regime** shows `is_healthy` / `Group A Ready` after warm-up.
4. Keep switch **OFF** for Paper Testing first, then turn **ON** (with confirmation) only when ready for Live orders.

## 4. Safety & Time Rules Active
- **No new entries** at or after `15:00` IST (3:00 PM).
- **Force exit all open positions** (LIVE & PAPER) at `15:20` IST (3:20 PM).
- **Group A (ZFTF):** Target ₹8,000 | Hard SL ₹4,000 | 2-candle reverse HMM regime exit (`Compression` resets count).
- **Group B (S&R):** Breakout priority | Target ₹3,000 | TSL (+₹1,500 / ₹1,000 trail) | Hard SL ₹2,500 | Candle SL ₹1,500.
- **Daily Limits:** +₹6,000 profit / -₹3,500 loss (tracked separately for LIVE and PAPER).

# Kotak Neo Option Chain Analyzer

A Python market-data collector and live option-chain dashboard. It authenticates to Kotak Neo, resolves configured NSE cash symbols, nearest futures, a benchmark index, and near-the-money F&O contracts from Kotak's scrip master, subscribes to their live market feed, and writes tick/snapshot data to SQLite.

This is an analytics and data-collection tool, not a price predictor, trading strategy, or investment recommendation. It does not place orders. Treat calculated implied volatility and Greeks as Black-Scholes estimates: the model assumes European options, a configured risk-free rate, no dividends, and may not match exchange/broker values.

## What is included

- Configurable underlying symbols and complete strike coverage for the nearest listed expiry by default (or a narrower ATM range if configured).
- Live underlying and option subscriptions through the official Kotak Neo Python SDK.
- Call/put OI totals, per-strike OI concentration, tick-to-tick OI changes, and max-OI support/resistance levels with strength changes.
- Option premium direction and a heuristic OI/premium activity label, including whether the underlying move confirms the option move.
- Volume, best-bid/ask spread when present in the feed, and a basic liquidity flag.
- Implied volatility and Black-Scholes delta, gamma, daily theta, and vega (when prices permit).
- Session VWAP, one-minute ATR, and one-minute price momentum once sufficient live data has accumulated.
- A Streamlit dashboard for OI changes by strike, option premium/OI activity, spot price and volume, VWAP, futures price/OI, IV, ATM straddle, observed realized volatility, option-chain history, benchmark direction, and bid-ask/liquidity.
- SQLite persistence for raw ticks and emitted snapshots.

## Requirements

- Python 3.10-3.13 (the Kotak Neo SDK's currently documented range).
- A Kotak Neo Trade API application, registered TOTP, UCC, mobile number, and MPIN.
- Docker and Docker Compose are optional alternatives to a local virtual environment.
- Market-data access and API limits are controlled by Kotak Neo and may require account/API configuration.

## Configure

1. Copy `.env.example` to `.env`.
2. Set `KOTAK_CONSUMER_KEY`, `KOTAK_MOBILE_NUMBER`, `KOTAK_UCC`, and `KOTAK_MPIN`.
3. Set `KOTAK_TOTP_SECRET` to the Base32 seed from TOTP registration. The application generates a fresh six-digit code when logging in. For a one-time manual startup, you may instead set `KOTAK_TOTP` to the current six-digit authenticator code; set only one of these variables.
4. Edit [config/watchlist.yaml](config/watchlist.yaml). Symbols must have NSE cash and F&O instruments in the Kotak scrip master. The default streams every strike for each configured symbol's nearest expiry, its nearest futures contract, and `market.benchmark_symbol` (defaults to `NIFTY 50`). Set `strikes_each_side` to an integer to reduce the chain around ATM if necessary; the Neo SDK limits one subscription to 3,000 tokens.

`KOTAK_TOTP_SECRET` can generate new login codes, so protect it like a password: never commit it, restrict access to `.env`, and use a secret manager for unattended deployments. A `KOTAK_TOTP` code is short-lived and suitable only for manual startup; do not put the Base32 seed in that variable.

## Run locally with venv

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
$env:PYTHONPATH = "src"
python -m optionchain_analyzer.main
```

If PowerShell blocks activation, run `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`, then set `$env:PYTHONPATH = "src"` and run `.\.venv\Scripts\python.exe -m optionchain_analyzer.main`.

SQLite snapshots and raw ticks are written to `data/market.db` by default. Override with `DATABASE_PATH`. Full JSON snapshots are not printed to the terminal by default; set `PRINT_SNAPSHOTS=true` in `.env` to enable that output.

The Kotak Neo SDK logs full successful API response details at `INFO`. Keep `NEO_LOG_LEVEL=WARNING` in `.env` to suppress those responses while retaining warnings and errors.

Run the dashboard in a second PowerShell window while the collector is running:

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m streamlit run src\optionchain_analyzer\dashboard.py
```

Open `http://localhost:8501`. The dashboard refreshes every 10 seconds. OI changes compare the first and latest observed contract ticks in the selected window. Realized volatility is calculated from consecutive one-minute spot prices observed by the collector; no unobserved history is inferred.

## Run with Docker

Create `.env` as above, then:

```powershell
docker compose build
docker compose up
```

The Compose file starts both the collector and dashboard; open `http://localhost:8501`. It mounts `./data` for persistent SQLite storage. Logs can be followed with `docker compose logs -f`.

## Data and interpretation notes

- Kotak Neo's live feed is used as received; missing OI, quote depth, or volume fields remain unavailable rather than being fabricated. Start the session during market hours to accumulate useful observations.
- Snapshot OI/premium changes are tick-to-tick; dashboard period changes compare the first and latest observed contract ticks in the selected window, not the prior close.
- A put-call OI ratio and max-OI levels only describe the subscribed contracts (nearest expiry, all strikes by default), not every expiry or the full market.
- Liquidity is a simple spread/volume heuristic, not a fill-probability estimate.
- VWAP resets on application restart and accumulates volume changes observed after startup; it is not a full-session VWAP if the process starts after the market opens. One-minute ATR and momentum warm up from live bars; persistent historical OHLC is not currently loaded.
- Futures and benchmark metrics use the nearest future and configured benchmark available in Kotak's scrip master. Realized volatility is an annualized estimate from consecutive one-minute observations within the selected window, not a full historical close-to-close measure.
- Option Greeks and implied volatility are model outputs and can be undefined for stale, crossed, or arbitrage-inconsistent prices.
- The process requests a reconnect after websocket errors/closes. Verify reconnect behavior, current token/session validity, and any required Neo account/data entitlements with your account before relying on the feed.

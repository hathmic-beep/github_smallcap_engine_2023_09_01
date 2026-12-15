# Upstox Nifty Smallcap 250 Quantitative Engine (2023–Present)

Rules-based momentum, trend-consistency, and volume-flow smallcap equity strategy with:
- Backtest / historical replay starting from **2023-09-01** (with warmup candles from 2022-07-01)
- Graduated market-breadth exposure scaling (`<40%` paused, `40%–55%` 50% scale, `>=55%` 100% scale)
- Volatility-adjusted ATR trailing stops (`clamp(4 * ATR20%, 15%, 28%)`) + 30-day post-stop cooldown
- Sector concentration cap (max 5 stocks per sector/industry when metadata is available)
- Mid-month (15th) replacement deployment when breadth >= 50% and slots are free
- Realistic Indian delivery charges (STT, Stamp Duty, NSE Exchange Txn, SEBI, GST, DP fee) + marketable limit order payloads
- Daily idle-cash liquid yield modeling (~6.0% annualized)
- Concurrent Upstox V3 historical candle fetcher with exponential-backoff retries
- Intraday live quote updater with IST market-hours guard and persistent high-watermark tracking
- Unified interactive dashboard (`index.html` + `ledger.html`) with stop-proximity, weight %, drawdown, and Sharpe/Sortino analytics

## Setup & Environment Variables

| Variable | Default | Description |
|---|---|---|
| `UPSTOX_ACCESS_TOKEN` | *(required)* | Upstox V3 API Bearer token |
| `BACKTEST_START_DATE` | `2023-09-01` | First trading date to evaluate signals and NAV |
| `UPSTOX_SANDBOX` | `true` | Adds `X-Sandbox: true` header when placing orders |
| `PLACE_SANDBOX_ORDERS` | `false` | `false` = `DRY_RUN` logging only; `true` = sends orders to Upstox V3 |
| `LIQUID_CASH_ANNUAL_YIELD` | `0.06` | Annualized return credited daily on uninvested cash (`0.0` to disable) |
| `TELEGRAM_BOT_TOKEN` | *(optional)* | Telegram Bot token for stop/rebalance alerts |
| `TELEGRAM_CHAT_ID` | *(optional)* | Telegram Chat ID for alerts |

## Execution Order
1. Place `ind_niftysmallcap250list.csv` in the repository root (auto-falls back to NSE archive if absent).
2. Run EOD / historical simulation engine:
   ```bash
   export UPSTOX_ACCESS_TOKEN="your_token"
   export BACKTEST_START_DATE="2023-09-01"
   python upstox_smallcap_engine.py
   ```
3. Run intraday live quote updater (during NSE market hours `09:15–15:30` IST):
   ```bash
   python update_intraday_quotes.py
   ```
4. Enable GitHub Pages from the `main` branch root to view `index.html` and `ledger.html`.

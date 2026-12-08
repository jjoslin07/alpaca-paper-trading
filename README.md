# Alpaca Paper Trading Toolkit

Tools for paper trading stocks, options, and crypto via the [Alpaca](https://alpaca.markets) API.

## Setup

1. Create a free **Paper Only Account** at [alpaca.markets](https://alpaca.markets) (email only — no funding required).
2. Generate an API key/secret pair from the dashboard's paper trading section.
3. Copy the env template and fill in your keys:

   ```bash
   cp .env.example .env
   # edit .env with your APCA_API_KEY_ID and APCA_API_SECRET_KEY
   ```

> `.env` is gitignored — never commit real keys.

## Portfolio checker

```bash
python3 portfolio.py                          # full report: account, positions, open orders
python3 portfolio.py --watch AAPL,BTC/USD     # + live quotes (stocks and crypto pairs)
python3 portfolio.py --json                   # machine-readable output
```

- No dependencies — Python 3 standard library only.
- Positions are grouped by asset class: stocks, options (parsed into readable form, e.g. `AAPL 2026-12-18 Call $350`), and crypto.
- Watchlist accepts equity symbols (`AAPL`, `SPY`) and crypto pairs (`BTC/USD`).

## Backtesting

`backtest.py` simulates a trend-pullback swing strategy on a $2,000 cash-only account:

- **Entry:** close > SMA(200) and close crosses above SMA(20) from below → filled at next open (no lookahead)
- **Exits:** 4% stop loss, +8% take profit (stop checked first in a bar), 30-bar time stop
- **Sizing:** 1% equity risk per trade (~$500 positions), max 3 concurrent, fractional shares, 5 bps/side costs

```bash
python3 backtest.py                          # defaults: SPY QQQ AAPL MSFT NVDA AMZN GOOGL since 2016
python3 backtest.py --sl 0.05 --tp 0.06     # vary stop/TP
python3 backtest.py --sma-pullback 10       # vary the pullback line
```

`robustness.py` sweeps a grid of SL/TP/SMA variants in one run (data fetched once) to check that results aren't an artifact of specific parameters:

```bash
python3 robustness.py
```

Data: Alpaca Market Data API v2, `feed=sip` (full market), split-adjusted daily bars. Free accounts may query SIP history as long as the end date is ≥15 minutes in the past.

## Paper trading companion

`paper_trader.py` tracks a **virtual $2,000 account** (`trading/paper_state.json`) with the exact backtest rules, so you can practice the system for real before going live:

```bash
python3 paper_trader.py scan                 # entry signals + position status vs live prices
python3 paper_trader.py open AAPL            # record an entry at latest price (or --price P)
python3 paper_trader.py close AAPL --price 350.10 --reason stop
python3 paper_trader.py status               # equity, journal stats, daily loss-limit check
```

- `scan` flags positions that have hit their stop or take-profit against live prices.
- **Daily loss limit: $60 (3% of starting equity).** When today's realized + unrealized P&L hits it, the tool tells you to stand down until tomorrow. That rule is non-negotiable — it's what keeps a bad day from becoming a bad month.

## API notes

| Purpose | Base URL |
|---|---|
| Trading (orders, positions, account) | `https://paper-api.alpaca.markets` |
| Market data — stocks/options | `https://data.alpaca.markets` (`/v2/stocks/...`) |
| Market data — crypto | `https://data.alpaca.markets` (`/v1beta3/crypto/us/snapshots?symbols=BTC%2FUSD`) |

Paper and live trading use the same API spec; only the base URL and keys differ.

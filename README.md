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

## API notes

| Purpose | Base URL |
|---|---|
| Trading (orders, positions, account) | `https://paper-api.alpaca.markets` |
| Market data — stocks/options | `https://data.alpaca.markets` (`/v2/stocks/...`) |
| Market data — crypto | `https://data.alpaca.markets` (`/v1beta3/crypto/us/snapshots?symbols=BTC%2FUSD`) |

Paper and live trading use the same API spec; only the base URL and keys differ.

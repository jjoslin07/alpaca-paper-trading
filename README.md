# Alpaca Paper Trading Toolkit

A zero-dependency toolkit for **learning swing trading with real market data** — portfolio monitoring, multi-strategy backtesting, and rule-enforced paper trading via the [Alpaca](https://alpaca.markets) API. Ships three long-only strategies (trend-pullback, momentum breakout, RSI mean-reversion), each runnable as its own isolated $10k virtual portfolio, plus an SPY dollar-cost-averaging benchmark portfolio that is mirrored to a real Alpaca paper account. Cash-only, no margin.

> ⚠️ **Educational project, not financial advice.** Past performance (including backtests) does not guarantee future results. Paper trading is a simulation and does not model slippage gaps, market impact, or dividends. You are responsible for any trades you place.

## What's inside

| Tool | Purpose |
|---|---|
| `portfolio.py` | Live portfolio report: account, positions (stocks/options/crypto), open orders, watchlist quotes |
| `strategies.py` | Strategy definitions shared by all tools (trend-pullback, momentum breakout, RSI mean-reversion) |
| `backtest.py` | Event-driven backtester for any registered strategy on 11 years of full-market data |
| `robustness.py` | Parameter sweep to check results aren't an artifact of specific settings |
| `compare.py` | Side-by-side comparison table of all registered strategies over identical data |
| `paper_trader.py` | Per-strategy virtual $10k portfolios with live signals, journals, and hard daily loss limits — plus an SPY DCA benchmark portfolio (mirrored to Alpaca paper) |

Everything runs on the Python 3 standard library — no pip installs.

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

- Positions are grouped by asset class: stocks, options (parsed into readable form, e.g. `AAPL 2026-12-18 Call $350`), and crypto.
- Watchlist accepts equity symbols (`AAPL`, `SPY`) and crypto pairs (`BTC/USD`).

## The strategy & backtest results

**Rules (as simulated):**

- **Entry:** close > SMA(200) *and* close crosses above SMA(20) from below → filled at the next bar's open (no lookahead bias)
- **Exits:** 4% stop loss, +8% take profit (stop assumed first if both touched in a bar), 30-bar time stop
- **Sizing:** 1% of equity risked per trade (~$500 positions on $2k), max 3 concurrent, fractional shares allowed, cash-only, 5 bps/side costs

**Results (Jan 2016 → Dec 2026, SPY/QQQ/AAPL/MSFT/NVDA/AMZN/GOOGL):**

| Metric | Value |
|---|---|
| Return on $2,000 | +85.9% (~5.8%/yr) |
| Max drawdown | 17.2% (vs ~34% for SPY buy & hold over the same period) |
| Trades / win rate | 309 / 47.6% |
| Profit factor | 1.31 |

Honest caveats: this window was a historic tech bull market, so it badly lagged SPY buy & hold (+259.7%) on raw return — the trade-off is roughly half the drawdown and no need to sit through bear markets. Stop fills are assumed at exact prices (real gaps would be worse), and dividends aren't modeled for either side.

**Robustness:** a sweep of stop-loss (3–5%), take-profit (6–12%), and pullback-SMA (10/20/50) variants shows **every configuration profitable** over the full history (profit factors 1.29–1.56, max drawdowns 13–24%) — the edge belongs to the strategy family, not one lucky parameter combo.

**Strategy comparison (same data, same engine, $2k cash-only):**

| Strategy | Return | Max DD | Trades | Win rate | PF |
|---|---|---|---|---|---|
| trend-pullback (baseline) | +85.9% | 17.2% | 309 | 47.6% | 1.31 |
| momentum breakout | +81.2% | 14.8% | 290 | 52.1% | 1.39 |
| RSI mean-reversion | +14.5% | 4.1% | 40 | 65.0% | 1.98 |

Momentum is the strongest on risk metrics (lower DD, higher win rate and PF); RSI barely trades in this universe — RSI(14) < 30 while above SMA200 is a rare event, so its high PF rests on a small sample.

**Realistic funding: $10,000 start + $100/month (Jan 2016 → Dec 2026)**

The table above assumes one lump sum. Most people fund accounts gradually, so `compare.py` also simulates a realistic money flow — $10k up front plus $100 added at the start of each month ($23,100 total invested over the window) — and benchmarks it against SPY dollar-cost-averaged with the *same* contributions:

| Strategy | Final $ | Invested | Return | Max DD | Trades | Win rate | PF |
|---|---|---|---|---|---|---|---|
| momentum breakout | $34,614 | $23,100 | +49.8% | 13.0% | 290 | 52.1% | 1.35 |
| trend-pullback | $34,434 | $23,100 | +49.1% | 14.2% | 309 | 47.6% | 1.26 |
| RSI mean-reversion | $25,376 | $23,100 | +9.9% | 3.2% | 40 | 65.0% | 1.92 |
| SPY DCA (benchmark) | $62,666 | $23,100 | +171.3% | 33.9% | — | — | — |

Honest read: monthly contributions dilute the strategies' return-on-invested (new money has less time to compound), and over this specific window SPY DCA still wins on raw return — but with more than double the max drawdown (33.9% vs 13–14%). The case for these strategies is risk reduction, not beating a historic bull market; in a bear phase the gap reverses. RSI's small sample caveat applies here too.

```bash
python3 backtest.py                          # trend baseline since 2016
python3 backtest.py --strategy momentum      # any registered strategy (strategies.py)
python3 backtest.py --sl 0.05 --tp 0.06     # override stop/TP for the run
python3 robustness.py                        # parameter sweep of the trend baseline
python3 compare.py                           # all strategies side-by-side, one table
python3 compare.py --equity 10000 --monthly-deposit 100   # realistic funding + SPY DCA benchmark
```

Data: Alpaca Market Data API v2, `feed=sip` (full market), split-adjusted daily bars. Free accounts cannot query "recent" SIP data — in practice the most recent completed session stays locked for hours after close, so `fetch_bars` walks back day-by-day until it finds an end date the API accepts.

## Paper trading companion

`paper_trader.py` runs **any registered strategy as its own virtual $10,000 portfolio** — each gets a separate state file (`paper_state_<strategy>.json`, gitignored), journal, and loss limit, so multiple strategies can be validated side-by-side without interfering. Position sizing follows the 1% risk rule from the backtest (~$2,500 for the trend strategy):

```bash
python3 paper_trader.py scan                          # trend portfolio: signals + status; AUTO-EXECUTES entries & exits
python3 paper_trader.py scan --no-auto                # report-only, no execution
python3 paper_trader.py scan --strategy momentum      # any registered strategy (strategies.py)
python3 paper_trader.py scan --strategy all           # every portfolio in sequence (what the daily job runs)
python3 paper_trader.py open AAPL                     # record an entry for the selected portfolio
python3 paper_trader.py close AAPL --reason stop      # record an exit
python3 paper_trader.py status --strategy rsi         # equity, journal stats, loss-limit check
```

- **`scan` is the daily driver:** it reports entry signals and position status, then automatically executes entries (respecting the 3-position cap) and closes positions that hit their stop, take-profit, strategy signal exit, or time stop. Run it each morning after the open — or just ask your agent to "scan".
- **Alpaca mirroring is opt-in and per-portfolio** (`--mirror` or `--mirror dca`): by default all portfolios are virtual-only (priced at latest quote ± 5 bps), so multiple strategies never mix in one broker account. When enabled, orders must fill immediately during the open session — otherwise they're auto-cancelled and nothing is recorded — and the actual fill price becomes the journal's source of truth.
- **Daily loss limit: $300 (3% of starting equity) per portfolio.** When today's realized + unrealized P&L hits it, no new entries are made that day (exits still run). That rule is non-negotiable — it's what keeps a bad day from becoming a bad month.

### The SPY DCA benchmark portfolio (`dca`)

The fourth portfolio is a live version of the backtest benchmark's money flow — funded at **$10,000 initial + $500 on the first open session of each month** (the backtest table above used $100/month; run `compare.py --monthly-deposit 500` to see that variant) — all into SPY, held forever. It exists so you can watch the "just buy the market" alternative live alongside your strategies — and it's the only portfolio mirrored to your Alpaca paper account (the scheduled job runs `--mirror dca`), giving you a real broker-side record of the benchmark.

- **No exits by design** — no stops, targets, or time limits; buying through drawdowns is the strategy. It is therefore also exempt from the daily loss limit (blocking a monthly buy because SPY dropped 3% today would defeat DCA).
- Contributions only execute during an open regular session (checked via Alpaca's `/v2/clock`); if the market is closed or an order can't fill immediately, nothing is recorded and it retries at the next open.
- One caveat: because mirroring shares one broker account, don't also mirror another strategy that trades SPY — the account would hold both portfolios' shares in a single position and fills couldn't be attributed. Keep DCA as the only mirrored SPY holder.

## Automated daily scan (macOS)

`alpaca-scan.plist` is a launchd agent that runs **all four portfolios** (`scan --strategy all --mirror dca --email`) at **6:35 AM local time, Monday–Friday** — five minutes after the US market open. The signal strategies (trend, momentum, rsi) stay virtual-only so they never mix in one broker account; only the SPY DCA portfolio is mirrored to Alpaca paper (`--mirror dca`). If a strategy later graduates and you want it mirrored too, add its name to that flag — but see the shared-account caveat above if it trades SPY. Local time means DST is handled automatically; if the Mac is asleep at 6:35, launchd runs it on wake.

The script's safety guards make unattended execution safe:
- Entries are idempotent per symbol (re-running scan the same day can't double-open)
- Orders that can't fill immediately (market closed, holidays) are auto-cancelled and nothing is recorded
- The daily loss limit blocks new entries once hit — exits still run

```bash
# install
cp alpaca-scan.plist ~/Library/LaunchAgents/com.twobitjoe.alpaca-scan.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.twobitjoe.alpaca-scan.plist

# uninstall
launchctl bootout gui/$(id -u)/com.twobitjoe.alpaca-scan
rm ~/Library/LaunchAgents/com.twobitjoe.alpaca-scan.plist
```

Output is appended to `scan_cron.log` (gitignored).

### Daily email report

The scheduled job runs with `--email`: after each scan, the full report is emailed to you from your own address. Configure it in `.env` using an **app password** (not your real password):

```ini
SMTP_HOST=smtp.gmail.com        # or smtp.mail.me.com (iCloud), smtp-mail.outlook.com (Outlook)
SMTP_PORT=587
SMTP_USER=you@example.com
SMTP_PASS=your-16-char-app-password
SCAN_EMAIL_TO=you@example.com   # optional — defaults to SMTP_USER
```

Getting an app password:
- **Gmail:** Google Account → Security → 2-Step Verification → App passwords
- **iCloud:** icloud.com → Apple ID → Sign-In and Security → App Passwords
- **Outlook/Hotmail:** microsoftaccount.live.com → Security → Advanced security options → App passwords

If SMTP isn't configured the scan still runs normally — it just prints a `[notify]` note instead of emailing.

## API notes

| Purpose | Base URL |
|---|---|
| Trading (orders, positions, account) | `https://paper-api.alpaca.markets` |
| Market data — stocks/options | `https://data.alpaca.markets` (`/v2/stocks/...`) |
| Market data — crypto | `https://data.alpaca.markets` (`/v1beta3/crypto/us/snapshots?symbols=BTC%2FUSD`) |

Paper and live trading use the same API spec; only the base URL and keys differ.

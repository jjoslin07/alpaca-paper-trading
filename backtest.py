#!/usr/bin/env python3
"""Backtest: trend-pullback swing strategy for small accounts ($2k, cash-only).

Strategy (as specified):
  - Universe: liquid large caps + SPY/QQQ
  - Trend filter: close > SMA(200)
  - Entry signal: close crosses ABOVE SMA(20) from below while trend filter holds
    -> executed at the NEXT bar's open (no lookahead)
  - Stop loss: 4% below entry price
  - Take profit: +8% (2R)
  - Time stop: exit after 30 bars at that bar's close
  - If stop and TP are both touched in one bar, the STOP is assumed to fill first

Account model:
  - $2,000 starting equity, cash-only (no margin)
  - Risk per trade = 1% of current equity -> position notional = risk / 4%
  - Max 3 concurrent positions; fractional shares allowed
  - Costs: 5 bps slippage/spread per side, no commission

Data: Alpaca Market Data API v2, feed=sip (full market), split-adjusted daily bars.
Free accounts may query SIP history as long as `end` is >= 15 minutes in the past.

Usage:
    python3 trading/backtest.py [--symbols SPY,QQQ,AAPL] [--start 2016-01-01]
"""

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

SMA_TREND = 200      # trend filter lookback
SMA_PULLBACK = 20    # pullback line
STOP_PCT = 0.04      # stop loss distance from entry
TP_PCT = 0.08        # take profit (2R)
MAX_HOLD_BARS = 30   # time stop
START_EQUITY = 2000.0
RISK_FRACTION = 0.01 # 1% of equity risked per trade
MAX_POSITIONS = 3
COST_PER_SIDE = 0.0005  # 5 bps


def load_env():
    path = os.path.join(HERE, ".env")
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip())


def api_get(base_url, path):
    req = urllib.request.Request(
        f"{base_url}{path}",
        headers={
            "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def fetch_bars(symbol, start):
    """Fetch split-adjusted daily bars (SIP feed), paginating until exhausted."""
    base = os.environ.get("APCA_DATA_BASE_URL", "https://data.alpaca.markets").rstrip("/")
    # end must be >= 15 min in the past for free SIP history; use yesterday UTC
    end = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    bars, token = [], None
    while True:
        url = (f"/v2/stocks/{symbol}/bars?feed=sip&timeframe=1Day"
               f"&start={start}&end={end}&adjustment=split&limit=10000")
        if token:
            url += f"&page_token={token}"
        data = api_get(base, url)
        chunk = data.get("bars") or []
        bars.extend(chunk)
        token = data.get("next_page_token")
        if not token:
            break
    return [{"t": b["t"][:10], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]} for b in bars]


def sma(values, n):
    out = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def simulate(universe_data, start_date, sl=0.04, tp=0.08, sma_trend=200,
             sma_pullback=20, max_hold=30):
    """Event-driven daily simulation across the whole universe with one shared account."""
    # Build a unified timeline of trading days (union of all symbols' dates)
    all_days = sorted({b["t"] for bars in universe_data.values() for b in bars})
    idx = {sym: {b["t"]: i for i, b in enumerate(bars)} for sym, bars in universe_data.items()}

    # Precompute SMAs per symbol
    closes = {s: [b["c"] for b in bars] for s, bars in universe_data.items()}
    sma_fast = {s: sma(closes[s], sma_pullback) for s in universe_data}
    sma_slow = {s: sma(closes[s], sma_trend) for s in universe_data}

    equity = START_EQUITY
    cash = START_EQUITY
    positions = {}   # sym -> dict(entry_price, shares, stop, tp, entry_day_i, cost_basis)
    pending_entries = []  # signals fired yesterday, executed at today's open
    trades = []
    peak_equity = equity
    max_dd = 0.0

    for day in all_days:
        if day < start_date:
            continue

        # 1) Execute pending entries at today's open
        for sym in list(pending_entries):
            i = idx[sym].get(day)
            if i is None or len(positions) >= MAX_POSITIONS:
                continue
            bar = universe_data[sym][i]
            entry_price = bar["o"] * (1 + COST_PER_SIDE)
            risk_dollars = equity * RISK_FRACTION
            notional = risk_dollars / sl
            if notional > cash:
                notional = cash  # never exceed available cash
            if notional < 50:
                continue
            shares = notional / entry_price
            cost = shares * entry_price
            cash -= cost
            positions[sym] = {
                "entry": entry_price, "shares": shares,
                "stop": bar["o"] * (1 - sl),
                "tp": bar["o"] * (1 + tp),
                "bars_held": 0, "cost_basis": cost,
            }
        pending_entries = []

        # 2) Manage open positions on today's bar
        for sym in list(positions):
            i = idx[sym].get(day)
            if i is None:
                continue
            pos = positions[sym]
            bar = universe_data[sym][i]
            pos["bars_held"] += 1
            exit_price, reason = None, None
            # conservative: stop checked before TP within the same bar
            if bar["l"] <= pos["stop"]:
                exit_price, reason = pos["stop"], "stop"
            elif bar["h"] >= pos["tp"]:
                exit_price, reason = pos["tp"], "tp"
            elif pos["bars_held"] >= max_hold:
                exit_price, reason = bar["c"], "time"
            if exit_price is not None:
                proceeds = pos["shares"] * exit_price * (1 - COST_PER_SIDE)
                cash += proceeds
                pnl = proceeds - pos["cost_basis"]
                trades.append({
                    "symbol": sym, "pnl": pnl, "reason": reason,
                    "ret_pct": (exit_price / pos["entry"] - 1) * 100,
                    "bars_held": pos["bars_held"],
                })
                del positions[sym]

        # 3) Fire new signals on today's close -> execute tomorrow
        for sym in universe_data:
            if sym in positions or len(positions) + len(pending_entries) >= MAX_POSITIONS:
                continue
            i = idx[sym].get(day)
            if i is None or i < sma_trend + 1:
                continue
            c, prev_c = closes[sym][i], closes[sym][i - 1]
            s20, prev_s20 = sma_fast[sym][i], sma_fast[sym][i - 1]
            s200 = sma_slow[sym][i]
            if None in (s20, prev_s20, s200):
                continue
            # trend up + pullback recovery: crossed above SMA20 from below
            if c > s200 and prev_c <= prev_s20 and c > s20:
                pending_entries.append(sym)

        # 4) Mark to market at close
        mtm = cash + sum(
            p["shares"] * (universe_data[s][idx[s][day]]["c"] if day in idx[s] else p["entry"])
            for s, p in positions.items()
        )
        equity = mtm
        peak_equity = max(peak_equity, equity)
        max_dd = max(max_dd, (peak_equity - equity) / peak_equity)

    # Close anything still open at the last available close
    for sym, pos in list(positions.items()):
        bars = universe_data[sym]
        exit_price = bars[-1]["c"] * (1 - COST_PER_SIDE)
        proceeds = pos["shares"] * exit_price
        cash += proceeds
        trades.append({"symbol": sym, "pnl": proceeds - pos["cost_basis"],
                       "reason": "eod", "ret_pct": (exit_price / pos["entry"] - 1) * 100,
                       "bars_held": pos["bars_held"]})

    return equity, max_dd, trades


def report(equity, max_dd, trades, bench_ret, sl=0.04, tp=0.08, sma_trend=200,
           sma_pullback=20, max_hold=30):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    total_pnl = equity - START_EQUITY

    print("=" * 64)
    print("BACKTEST: trend-pullback swing, $2k cash-only account")
    print(f"Rules: close>SMA{sma_trend} + cross above SMA{sma_pullback} -> next open "
          f"| SL {sl * 100:.0f}% | TP {tp * 100:.0f}% | max {max_hold} bars")
    print(f"Sizing: 1% equity risk/trade (~$500 positions) | max 3 concurrent | 5bps/side costs")
    print("=" * 64)
    print(f"Final equity:      ${equity:,.2f}   ({total_pnl:+,.2f}, {total_pnl / START_EQUITY * 100:+.1f}%)")
    print(f"Benchmark SPY B&H: {bench_ret:+.1f}% over same period (price-only, no dividends)")
    print(f"Max drawdown:      {max_dd * 100:.1f}%")
    print("-" * 64)
    print(f"Trades:            {len(trades)}   Win rate: {len(wins) / len(trades) * 100 if trades else 0:.1f}%")
    if wins:
        print(f"Avg win:         ${gross_win / len(wins):,.2f}")
    if losses:
        print(f"Avg loss:        -${gross_loss / len(losses):,.2f}")
    pf = gross_win / gross_loss if gross_loss > 0 else float("inf")
    print(f"Profit factor:     {pf:.2f}")
    by_reason = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1
    print(f"Exit mix:          " + ", ".join(f"{k}={v}" for k, v in sorted(by_reason.items())))
    per_sym = {}
    for t in trades:
        d = per_sym.setdefault(t["symbol"], {"n": 0, "pnl": 0.0})
        d["n"] += 1
        d["pnl"] += t["pnl"]
    print("-" * 64)
    for s in sorted(per_sym, key=lambda x: -per_sym[x]["pnl"]):
        d = per_sym[s]
        print(f"  {s:<8} trades={d['n']:<4} pnl=${d['pnl']:+,.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="SPY,QQQ,AAPL,MSFT,NVDA,AMZN,GOOGL")
    ap.add_argument("--start", default="2016-01-01")
    ap.add_argument("--sl", type=float, default=0.04, help="stop loss fraction (default 0.04)")
    ap.add_argument("--tp", type=float, default=0.08, help="take profit fraction (default 0.08)")
    ap.add_argument("--sma-trend", type=int, default=200, help="trend filter SMA (default 200)")
    ap.add_argument("--sma-pullback", type=int, default=20, help="pullback SMA (default 20)")
    ap.add_argument("--max-hold", type=int, default=30, help="time stop in bars (default 30)")
    args = ap.parse_args()

    load_env()
    symbols = [s.strip().upper() for s in args.symbols.split(",")]
    print(f"Fetching daily bars (SIP, split-adjusted) from {args.start} ...", file=sys.stderr)
    data = {}
    for sym in symbols:
        try:
            bars = fetch_bars(sym, args.start)
            if len(bars) > SMA_TREND + 10:
                data[sym] = bars
                print(f"  {sym}: {len(bars)} bars ({bars[0]['t']} -> {bars[-1]['t']})", file=sys.stderr)
        except Exception as e:
            print(f"  {sym}: FAILED ({e})", file=sys.stderr)

    if not data:
        sys.exit("No data fetched.")

    # Benchmark: SPY buy & hold over the same simulated window (price-only)
    spy = data.get("SPY")
    bench_ret = None
    if spy:
        first_day = min(b["t"] for b in spy if b["t"] >= args.start)
        i0 = next(i for i, b in enumerate(spy) if b["t"] == first_day)
        bench_ret = (spy[-1]["c"] / spy[i0]["o"] - 1) * 100

    params = dict(sl=args.sl, tp=args.tp, sma_trend=args.sma_trend,
                  sma_pullback=args.sma_pullback, max_hold=args.max_hold)
    equity, max_dd, trades = simulate(data, args.start, **params)
    report(equity, max_dd, trades, bench_ret, **params)


if __name__ == "__main__":
    main()

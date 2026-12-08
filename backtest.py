#!/usr/bin/env python3
"""Backtester for registered strategies (see strategies.py) on a small cash-only account.

Execution model (no lookahead):
  - Signals are evaluated on bar i's close; entries fill at bar i+1's open
  - Exits per bar, in order: stop (intrabar low), take-profit (intrabar high),
    strategy custom exit, time-stop — conservative ordering throughout

Account model:
  - Cash-only, fractional shares, max 3 concurrent positions
  - Position size = (equity * risk_fraction) / stop_pct
  - Costs: 5 bps per side, no commission

Data: Alpaca Market Data API v2, feed=sip (full market), split-adjusted daily bars.
Free accounts may query SIP history as long as the end date is >=15 minutes in the past.

Usage:
    python3 backtest.py                          # trend-pullback baseline since 2016
    python3 backtest.py --strategy momentum      # any registered strategy
    python3 backtest.py --sl 0.05 --tp 0.06     # override exit params for the run
"""

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from strategies import STRATEGIES, Strategy, TrendPullback, get_strategy  # noqa: E402

START_EQUITY = 2000.0
RISK_FRACTION = 0.01
MAX_POSITIONS = 3
COST_PER_SIDE = 0.0005  # 5 bps
WARMUP = 201            # bars required before any signal (SMA200 + prior bar)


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


def rsi(closes, n=14):
    """Wilder-smoothed RSI. None until enough history exists."""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        ch = closes[i] - closes[i - 1]
        gains += max(ch, 0.0)
        losses += max(-ch, 0.0)
    avg_g, avg_l = gains / n, losses / n
    out[n] = 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)
    for i in range(n + 1, len(closes)):
        ch = closes[i] - closes[i - 1]
        avg_g = (avg_g * (n - 1) + max(ch, 0.0)) / n
        avg_l = (avg_l * (n - 1) + max(-ch, 0.0)) / n
        out[i] = 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)
    return out


def prepare_indicators(universe_data):
    """Precompute per-symbol indicator arrays used by strategy entry/exit checks."""
    out = {}
    for sym, bars in universe_data.items():
        closes = [b["c"] for b in bars]
        out[sym] = {
            "bars": bars,
            "closes": closes,
            "sma10": sma(closes, 10),
            "sma20": sma(closes, 20),
            "sma50": sma(closes, 50),
            "sma200": sma(closes, 200),
            "rsi14": rsi(closes),
        }
    return out


def simulate(universe_data, start_date, strategy=None, sl=None, tp=None, max_hold=None):
    """Event-driven daily simulation for one strategy on a shared cash-only account.

    Returns (final_equity, max_drawdown, trades).
    """
    strat = strategy or TrendPullback()
    ind = prepare_indicators(universe_data)
    sl = strat.stop_pct if sl is None else sl
    tp = strat.tp_pct if tp is None else tp
    max_hold = strat.max_hold if max_hold is None else max_hold

    all_days = sorted({b["t"] for bars in universe_data.values() for b in bars})
    idx = {sym: {b["t"]: i for i, b in enumerate(bars)} for sym, bars in universe_data.items()}

    equity = START_EQUITY
    cash = START_EQUITY
    positions = {}   # sym -> dict(entry, shares, stop, tp, bars_held, cost_basis)
    pending_entries = []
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
                notional = cash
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

        # 2) Manage open positions: stop -> TP -> custom exit -> time stop
        for sym in list(positions):
            i = idx[sym].get(day)
            if i is None:
                continue
            pos = positions[sym]
            bar = universe_data[sym][i]
            pos["bars_held"] += 1
            exit_price, reason = None, None
            if bar["l"] <= pos["stop"]:
                exit_price, reason = pos["stop"], "stop"
            elif bar["h"] >= pos["tp"]:
                exit_price, reason = pos["tp"], "tp"
            else:
                custom = strat.exit_check(ind[sym], i, pos)
                if custom is not None:
                    exit_price, reason = custom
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
            if i is None or i < WARMUP:
                continue
            if strat.entry_signal(ind[sym], i):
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


def metrics(equity, max_dd, trades, start_equity=START_EQUITY):
    """Compact performance summary used by report/compare/robustness."""
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gw = sum(t["pnl"] for t in wins)
    gl = -sum(t["pnl"] for t in losses)
    return {
        "ret": (equity / start_equity - 1) * 100,
        "dd": max_dd * 100,
        "n": len(trades),
        "wr": len(wins) / len(trades) * 100 if trades else 0.0,
        "pf": gw / gl if gl > 0 else float("inf"),
    }


def report(equity, max_dd, trades, bench_ret, strategy=None, sl=None, tp=None, max_hold=None):
    strat = strategy or TrendPullback()
    m = metrics(equity, max_dd, trades)
    total_pnl = equity - START_EQUITY

    print("=" * 64)
    print(f"BACKTEST: {strat.name} — {strat.description}")
    print(f"$2k cash-only | SL {sl:.0%} / TP {tp:.0%} / max {max_hold} bars "
          f"| 1% risk, max 3 positions, 5bps/side")
    print("=" * 64)
    print(f"Final equity:      ${equity:,.2f}   ({total_pnl:+,.2f}, {m['ret']:+.1f}%)")
    if bench_ret is not None:
        print(f"Benchmark SPY B&H: {bench_ret:+.1f}% over same period (price-only, no dividends)")
    print(f"Max drawdown:      {m['dd']:.1f}%")
    print("-" * 64)
    print(f"Trades:            {m['n']}   Win rate: {m['wr']:.1f}%")
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    if wins:
        print(f"Avg win:         ${sum(t['pnl'] for t in wins) / len(wins):,.2f}")
    if losses:
        print(f"Avg loss:        -${-sum(t['pnl'] for t in losses) / len(losses):,.2f}")
    pf = m["pf"]
    print(f"Profit factor:     {pf:.2f}" if pf != float("inf") else "Profit factor:     inf")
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
    ap.add_argument("--strategy", default="trend", choices=sorted(STRATEGIES),
                    help=f"registered strategy (default: trend)")
    ap.add_argument("--symbols", default="SPY,QQQ,AAPL,MSFT,NVDA,AMZN,GOOGL")
    ap.add_argument("--start", default="2016-01-01")
    ap.add_argument("--sl", type=float, default=None, help="override stop loss fraction")
    ap.add_argument("--tp", type=float, default=None, help="override take profit fraction")
    ap.add_argument("--max-hold", type=int, default=None, help="override time stop in bars")
    args = ap.parse_args()

    load_env()
    strat = get_strategy(args.strategy)
    symbols = [s.strip().upper() for s in args.symbols.split(",")]
    print(f"Fetching daily bars (SIP, split-adjusted) from {args.start} ...", file=sys.stderr)
    data = {}
    for sym in symbols:
        try:
            bars = fetch_bars(sym, args.start)
            if len(bars) > WARMUP + 10:
                data[sym] = bars
                print(f"  {sym}: {len(bars)} bars ({bars[0]['t']} -> {bars[-1]['t']})", file=sys.stderr)
        except Exception as e:
            print(f"  {sym}: FAILED ({e})", file=sys.stderr)

    if not data:
        sys.exit("No data fetched.")

    spy = data.get("SPY")
    bench_ret = None
    if spy:
        first_day = min(b["t"] for b in spy if b["t"] >= args.start)
        i0 = next(i for i, b in enumerate(spy) if b["t"] == first_day)
        bench_ret = (spy[-1]["c"] / spy[i0]["o"] - 1) * 100

    equity, max_dd, trades = simulate(data, args.start, strategy=strat,
                                      sl=args.sl, tp=args.tp, max_hold=args.max_hold)
    eff_sl = strat.stop_pct if args.sl is None else args.sl
    eff_tp = strat.tp_pct if args.tp is None else args.tp
    eff_hold = strat.max_hold if args.max_hold is None else args.max_hold
    report(equity, max_dd, trades, bench_ret, strategy=strat,
           sl=eff_sl, tp=eff_tp, max_hold=eff_hold)


if __name__ == "__main__":
    main()

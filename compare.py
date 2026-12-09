#!/usr/bin/env python3
"""Side-by-side comparison of all registered strategies over identical data.

Runs every strategy in strategies.py through the same engine, universe, and
date range, then prints one ranked table so you can compare return, drawdown,
win rate, and profit factor before committing paper-trading weeks to any of them.

Supports realistic funding: --equity sets the starting balance and
--monthly-deposit adds dollars at the start of each month (returns are then
reported on TOTAL invested). An SPY dollar-cost-averaged benchmark with the
same money flow is included for a fair like-for-like comparison.

Usage:
    python3 compare.py                                        # defaults ($2k, no deposits)
    python3 compare.py --equity 10000 --monthly-deposit 100  # $10k + $100/month
"""

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import COST_PER_SIDE, fetch_bars, load_env, metrics, simulate  # noqa: E402
from strategies import STRATEGIES  # noqa: E402

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]


def spy_dca_benchmark(data, start_date, start_equity, monthly_deposit):
    """Buy-and-hold SPY with the same contribution schedule.

    Returns (final_value, total_contributed, max_drawdown_pct).
    """
    bars = data.get("SPY")
    if not bars:
        return None
    shares = 0.0
    contributed = 0.0
    last_month = None
    peak, mdd = 0.0, 0.0
    for b in bars:
        day = b["t"]
        if day < start_date:
            continue
        m = day[:7]
        invest = 0.0
        if last_month is None:
            invest = start_equity
        elif monthly_deposit > 0 and m != last_month:
            invest = monthly_deposit
        if invest > 0:
            shares += invest * (1 - COST_PER_SIDE) / b["o"]
            contributed += invest
        last_month = m
        value = shares * b["c"]
        peak = max(peak, value)
        if peak > 0:
            mdd = max(mdd, (peak - value) / peak)
    return shares * bars[-1]["c"], contributed, mdd * 100


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2016-01-01")
    ap.add_argument("--equity", type=float, default=2000.0, help="starting balance")
    ap.add_argument("--monthly-deposit", type=float, default=0.0,
                    help="dollar contribution added at the start of each month")
    args = ap.parse_args()

    load_env()
    print(f"Fetching daily bars (SIP) from {args.start} ...", file=sys.stderr)
    data = {}
    for sym in UNIVERSE:
        try:
            data[sym] = fetch_bars(sym, args.start)
        except Exception as e:
            print(f"  {sym}: FAILED ({e})", file=sys.stderr)
    if not data:
        sys.exit("No data fetched.")

    rows = []
    for name in sorted(STRATEGIES):
        eq, dd, trades, contributed = simulate(
            data, args.start, strategy=STRATEGIES[name],
            start_equity=args.equity, monthly_deposit=args.monthly_deposit)
        m = metrics(eq, dd, trades, contributed=contributed)
        rows.append((name, STRATEGIES[name].description, eq, contributed, m))

    bench = spy_dca_benchmark(data, args.start, args.equity, args.monthly_deposit)

    funding = f"${args.equity:,.0f} start"
    if args.monthly_deposit > 0:
        funding += f" + ${args.monthly_deposit:,.0f}/month"
    print("=" * 104)
    print(f"STRATEGY COMPARISON — {funding}, cash-only, {args.start} -> present")
    if bench is not None:
        b_ret = (bench[0] / bench[1] - 1) * 100
        print(f"Benchmark SPY DCA (same money flow): final ${bench[0]:,.0f}, "
              f"{b_ret:+.1f}% on invested, max DD {bench[2]:.1f}%")
    print("=" * 104)
    print(f"{'strategy':<10} {'final $':>12} {'invested':>10} {'return':>9} "
          f"{'maxDD':>7} {'trades':>7} {'win%':>6} {'PF':>5}")
    print("-" * 104)
    for name, desc, eq, contributed, m in sorted(rows, key=lambda r: -r[4]["ret"]):
        pf = f"{m['pf']:.2f}" if m["pf"] != float("inf") else "inf"
        print(f"{name:<10} ${eq:>11,.0f} ${contributed:>9,.0f} {m['ret']:>+8.1f}% "
              f"{m['dd']:>6.1f}% {m['n']:>7d} {m['wr']:>5.1f}% {pf:>5}")
    if bench is not None:
        b_ret = (bench[0] / bench[1] - 1) * 100
        print(f"{'SPY DCA':<10} ${bench[0]:>11,.0f} ${bench[1]:>9,.0f} {b_ret:>+8.1f}% "
              f"{bench[2]:>6.1f}% {'—':>7} {'—':>6} {'—':>5}")
    print("-" * 104)
    for name, desc, *_ in rows:
        print(f"  {name:<10} {desc}")


if __name__ == "__main__":
    main()

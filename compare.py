#!/usr/bin/env python3
"""Side-by-side comparison of all registered strategies over identical data.

Runs every strategy in strategies.py through the same engine, universe, and
date range, then prints one ranked table so you can compare return, drawdown,
win rate, and profit factor before committing paper-trading weeks to any of them.

Usage:
    python3 compare.py [--start 2016-01-01]
"""

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import fetch_bars, load_env, metrics, simulate  # noqa: E402
from strategies import STRATEGIES  # noqa: E402

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2016-01-01")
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

    # Benchmark: SPY buy & hold over the same window (price-only)
    bench_ret = None
    spy = data.get("SPY")
    if spy:
        first_day = min(b["t"] for b in spy if b["t"] >= args.start)
        i0 = next(i for i, b in enumerate(spy) if b["t"] == first_day)
        bench_ret = (spy[-1]["c"] / spy[i0]["o"] - 1) * 100

    rows = []
    for name in sorted(STRATEGIES):
        eq, dd, trades = simulate(data, args.start, strategy=STRATEGIES[name])
        m = metrics(eq, dd, trades)
        rows.append((name, STRATEGIES[name].description, m))

    print("=" * 92)
    print(f"STRATEGY COMPARISON — $2k cash-only, {args.start} -> present")
    if bench_ret is not None:
        print(f"Benchmark SPY buy & hold (price-only): {bench_ret:+.1f}% over the same period")
    print("=" * 92)
    print(f"{'strategy':<10} {'return':>9} {'maxDD':>7} {'trades':>7} {'win%':>6} {'PF':>5}")
    print("-" * 92)
    for name, desc, m in sorted(rows, key=lambda r: -r[2]["ret"]):
        pf = f"{m['pf']:.2f}" if m["pf"] != float("inf") else "inf"
        print(f"{name:<10} {m['ret']:>+8.1f}% {m['dd']:>6.1f}% {m['n']:>7d} "
              f"{m['wr']:>5.1f}% {pf:>5}")
    print("-" * 92)
    for name, desc, _ in rows:
        print(f"  {name:<10} {desc}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Parameter sweep for the trend-pullback strategy — checks whether the edge is robust.

Fetches historical bars once, then re-runs the simulation across a grid of
stop-loss / take-profit / SMA-pullback variants and prints a ranked table.

Usage:
    python3 robustness.py [--start 2016-01-01]
"""

import argparse
import itertools
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import fetch_bars, load_env, metrics, simulate  # noqa: E402
from strategies import TrendPullback  # noqa: E402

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

    rows = []
    # Grid 1: stop-loss x take-profit (default SMAs)
    for sl, tp in itertools.product((0.03, 0.04, 0.05), (0.06, 0.08, 0.12)):
        eq, dd, trades, _contrib = simulate(data, args.start, strategy=TrendPullback(), sl=sl, tp=tp)
        rows.append((f"SL {sl:.0%} / TP {tp:.0%}", metrics(eq, dd, trades)))
    # Grid 2: pullback SMA variants (default SL/TP)
    for sp in (10, 50):
        eq, dd, trades, _contrib = simulate(data, args.start, strategy=TrendPullback(fast=f"sma{sp}"))
        rows.append((f"SMA-pull {sp} / SL4 TP8", metrics(eq, dd, trades)))

    print("=" * 78)
    print("ROBUSTNESS SWEEP — trend-pullback swing, $2k cash-only (full history)")
    print("=" * 78)
    print(f"{'config':<26} {'return':>9} {'maxDD':>7} {'trades':>7} {'win%':>6} {'PF':>5}")
    print("-" * 78)
    for label, m in sorted(rows, key=lambda r: -r[1]["ret"]):
        pf = f"{m['pf']:.2f}" if m["pf"] != float("inf") else "inf"
        print(f"{label:<26} {m['ret']:>+8.1f}% {m['dd']:>6.1f}% {m['n']:>7d} "
              f"{m['wr']:>5.1f}% {pf:>5}")


if __name__ == "__main__":
    main()

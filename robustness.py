#!/usr/bin/env python3
"""Parameter sweep for backtest.py — checks whether the edge is robust or an artifact.

Fetches historical bars once, then re-runs the simulation across a grid of
stop-loss / take-profit / SMA-pullback variants and prints a ranked table.

Usage:
    python3 trading/robustness.py [--start 2016-01-01]
"""

import argparse
import itertools
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import fetch_bars, load_env, simulate  # noqa: E402

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]


def stats(equity, max_dd, trades):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gw = sum(t["pnl"] for t in wins)
    gl = -sum(t["pnl"] for t in losses)
    pf = gw / gl if gl > 0 else float("inf")
    wr = len(wins) / len(trades) * 100 if trades else 0.0
    return {"ret": (equity / 2000 - 1) * 100, "dd": max_dd * 100,
            "n": len(trades), "wr": wr, "pf": pf}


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
        eq, dd, trades = simulate(data, args.start, sl=sl, tp=tp)
        s = stats(eq, dd, trades)
        rows.append((f"SL {sl:.0%} / TP {tp:.0%}", s))
    # Grid 2: pullback SMA variants (default SL/TP)
    for sp in (10, 50):
        eq, dd, trades = simulate(data, args.start, sma_pullback=sp)
        s = stats(eq, dd, trades)
        rows.append((f"SMA-pull {sp} / SL4 TP8", s))

    print("=" * 78)
    print("ROBUSTNESS SWEEP — trend-pullback swing, $2k cash-only (full history)")
    print("=" * 78)
    print(f"{'config':<26} {'return':>9} {'maxDD':>7} {'trades':>7} {'win%':>6} {'PF':>5}")
    print("-" * 78)
    for label, s in sorted(rows, key=lambda r: -r[1]["ret"]):
        pf = f"{s['pf']:.2f}" if s["pf"] != float("inf") else "inf"
        print(f"{label:<26} {s['ret']:>+8.1f}% {s['dd']:>6.1f}% {s['n']:>7d} "
              f"{s['wr']:>5.1f}% {pf:>5}")


if __name__ == "__main__":
    main()

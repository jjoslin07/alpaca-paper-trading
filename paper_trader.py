#!/usr/bin/env python3
"""Paper-trading companion for the trend-pullback swing strategy.

Tracks a VIRTUAL $2,000 account in trading/paper_state.json using the exact
rules from backtest.py (1% risk per trade, 4% stop, 8% TP, max 3 positions,
5 bps/side costs). Use it to practice the system for real before going live.

Commands:
    python3 paper_trader.py scan                 # entry signals + position status vs live prices
    python3 paper_trader.py open SYM [--price P] # record an entry (default: latest trade price)
    python3 paper_trader.py close SYM --price P  # record an exit, update journal
    python3 paper_trader.py status               # account summary + daily loss-limit check

Daily loss limit: 3% of starting equity ($60). When today's realized + unrealized
P&L hits it, the tool tells you to stand down until tomorrow. No exceptions —
that rule is the point.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import api_get, fetch_bars, load_env, sma  # noqa: E402

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]
STATE_PATH = os.path.join(HERE, "paper_state.json")

START_EQUITY = 2000.0
RISK_FRACTION = 0.01
SL_PCT = 0.04
TP_PCT = 0.08
MAX_POSITIONS = 3
COST_PER_SIDE = 0.0005
DAILY_LOSS_LIMIT = START_EQUITY * 0.03  # $60


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            return json.load(f)
    return {"starting_equity": START_EQUITY, "cash": START_EQUITY,
            "positions": {}, "trades": [], "daily_realized_pnl": {}}


def save_state(state):
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2)


def equity_of(state):
    return state["cash"] + sum(p["cost_basis"] for p in state["positions"].values())


def latest_price(sym):
    """Latest trade price via snapshot; falls back to last daily close."""
    try:
        snap = api_get(os.environ.get("APCA_DATA_BASE_URL", "https://data.alpaca.markets").rstrip("/"),
                       f"/v2/stocks/{sym}/snapshot")
        t = (snap.get("latestTrade") or {}).get("p")
        if t:
            return float(t)
    except Exception:
        pass
    bars = fetch_bars(sym, "2026-01-01")
    return bars[-1]["c"]


def entry_signals():
    """Signals from the last COMPLETED bar (execute at next session's open)."""
    out = []
    for sym in UNIVERSE:
        try:
            bars = fetch_bars(sym, "2025-06-01")
        except Exception as e:
            print(f"  {sym}: data error ({e})", file=sys.stderr)
            continue
        closes = [b["c"] for b in bars]
        if len(closes) < 201:
            continue
        s_fast = sma(closes, 20)
        s_slow = sma(closes, 200)
        i = len(closes) - 1
        c, prev_c = closes[i], closes[i - 1]
        if None in (s_fast[i], s_fast[i - 1], s_slow[i]):
            continue
        if c > s_slow[i] and prev_c <= s_fast[i - 1] and c > s_fast[i]:
            out.append((sym, c))
    return out


def cmd_scan(_args):
    state = load_state()
    print("=" * 64)
    print(f"PAPER TRADER — {today()} (virtual ${state['starting_equity']:,.0f} account)")
    print("=" * 64)

    signals = entry_signals()
    if signals:
        print("\nENTRY SIGNALS (from last completed close -> act at next open):")
        for sym, c in signals:
            blocked = " [BLOCKED: max positions]" if len(state["positions"]) >= MAX_POSITIONS else ""
            print(f"  {sym:<8} last close ${c:,.2f}{blocked}")
    else:
        print("\nNo entry signals from the last completed session.")

    if state["positions"]:
        print("\nOPEN POSITIONS:")
        for sym, p in sorted(state["positions"].items()):
            try:
                px = latest_price(sym)
            except Exception as e:
                print(f"  {sym}: price error ({e})")
                continue
            upl = (px / p["entry"] - 1) * p["cost_basis"]
            flag = ""
            if px <= p["stop"]:
                flag = "  <<< STOP HIT — close it"
            elif px >= p["tp"]:
                flag = "  <<< TAKE PROFIT HIT — close it"
            print(f"  {sym:<8} entry ${p['entry']:,.2f} now ${px:,.2f}  "
                  f"uP&L ${upl:+,.2f}  stop ${p['stop']:,.2f} / tp ${p['tp']:,.2f}{flag}")

    # Daily loss limit check
    realized_today = state["daily_realized_pnl"].get(today(), 0.0)
    unreal = sum((latest_price(s) / p["entry"] - 1) * p["cost_basis"]
                 for s, p in state["positions"].items()) if state["positions"] else 0.0
    day_total = realized_today + unreal
    print(f"\nToday's P&L: ${day_total:+,.2f} (realized {realized_today:+,.2f}, "
          f"unrealized {unreal:+,.2f}) | daily limit -${DAILY_LOSS_LIMIT:,.0f}")
    if day_total <= -DAILY_LOSS_LIMIT:
        print("*** DAILY LOSS LIMIT HIT — NO NEW TRADES TODAY. Close out and stop. ***")


def cmd_open(args):
    state = load_state()
    sym = args.symbol.upper()
    if len(state["positions"]) >= MAX_POSITIONS:
        sys.exit(f"Blocked: already at max {MAX_POSITIONS} positions.")
    if sym in state["positions"]:
        sys.exit(f"Already holding {sym}.")
    px = args.price or latest_price(sym)
    eq = equity_of(state)
    notional = min(eq * RISK_FRACTION / SL_PCT, state["cash"])
    entry_px = px * (1 + COST_PER_SIDE)
    shares = notional / entry_px
    cost = shares * entry_px
    if cost < 50:
        sys.exit("Position too small (<$50).")
    state["cash"] -= cost
    state["positions"][sym] = {
        "entry": px, "shares": shares, "cost_basis": cost,
        "stop": px * (1 - SL_PCT), "tp": px * (1 + TP_PCT), "opened": today(),
    }
    save_state(state)
    print(f"OPENED {sym}: {shares:.4f} sh @ ${px:,.2f} (${cost:,.2f})")
    print(f"  stop ${state['positions'][sym]['stop']:,.2f} | tp ${state['positions'][sym]['tp']:,.2f}")
    print(f"  cash left ${state['cash']:,.2f} | equity ${equity_of(state):,.2f}")


def cmd_close(args):
    state = load_state()
    sym = args.symbol.upper()
    if sym not in state["positions"]:
        sys.exit(f"No open position for {sym}.")
    p = state["positions"][sym]
    px = args.price or latest_price(sym)
    proceeds = p["shares"] * px * (1 - COST_PER_SIDE)
    pnl = proceeds - p["cost_basis"]
    state["cash"] += proceeds
    del state["positions"][sym]
    state["trades"].append({"symbol": sym, "price": px, "qty": p["shares"],
                            "date": today(), "reason": args.reason or "manual", "pnl": pnl})
    d = today()
    state["daily_realized_pnl"][d] = state["daily_realized_pnl"].get(d, 0.0) + pnl
    save_state(state)
    print(f"CLOSED {sym} @ ${px:,.2f}: P&L ${pnl:+,.2f}")
    day_total = state["daily_realized_pnl"][d]
    if day_total <= -DAILY_LOSS_LIMIT:
        print("*** DAILY LOSS LIMIT HIT — NO MORE TRADES TODAY. ***")


def cmd_status(_args):
    state = load_state()
    eq = equity_of(state)
    trades = state["trades"]
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gw, gl = sum(t["pnl"] for t in wins), -sum(t["pnl"] for t in losses)
    pf = gw / gl if gl > 0 else float("inf")

    print("=" * 64)
    print(f"PAPER TRADER STATUS — {today()}")
    print("=" * 64)
    print(f"Equity: ${eq:,.2f} ({(eq / START_EQUITY - 1) * 100:+.1f}% vs start) | "
          f"Cash: ${state['cash']:,.2f}")
    if state["positions"]:
        print("Open positions:")
        for sym, p in sorted(state["positions"].items()):
            print(f"  {sym:<8} entry ${p['entry']:,.2f} ({p['opened']}) "
                  f"stop ${p['stop']:,.2f} / tp ${p['tp']:,.2f}")
    else:
        print("No open positions.")
    if trades:
        pf_s = f"{pf:.2f}" if pf != float("inf") else "inf"
        print(f"\nJournal: {len(trades)} closed | win rate {len(wins) / len(trades) * 100:.1f}% | PF {pf_s}")
        print("Last trades:")
        for t in trades[-5:]:
            print(f"  {t['date']}  {t['symbol']:<8} ${t['price']:>9,.2f}  "
                  f"${t['pnl']:+8.2f}  [{t['reason']}]")
    else:
        print("\nJournal is empty — no closed trades yet.")


def main():
    load_env()
    ap = argparse.ArgumentParser(description="Paper-trading companion (virtual $2k account)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scan", help="entry signals + position status")
    p_open = sub.add_parser("open", help="record an entry")
    p_open.add_argument("symbol")
    p_open.add_argument("--price", type=float, default=None)
    p_close = sub.add_parser("close", help="record an exit")
    p_close.add_argument("symbol")
    p_close.add_argument("--price", type=float, required=True)
    p_close.add_argument("--reason", choices=["stop", "tp", "time", "manual"], default=None)
    sub.add_parser("status", help="account summary + journal")

    args = ap.parse_args()
    {"scan": cmd_scan, "open": cmd_open, "close": cmd_close, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    main()

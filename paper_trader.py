#!/usr/bin/env python3
"""Paper-trading companion for the trend-pullback swing strategy.

Tracks a VIRTUAL $10,000 account in trading/paper_state.json using the exact
rules from backtest.py (1% risk per trade, 4% stop, 8% TP, max 3 positions).
Use it to practice the system for real before going live.

Commands:
    python3 paper_trader.py scan                 # signals + position status; AUTO-EXECUTES
                                                 # entries and stop/TP exits (use --no-auto
                                                 # for a report-only scan)
    python3 paper_trader.py open SYM             # record an entry (mirrored to Alpaca paper)
    python3 paper_trader.py close SYM            # record an exit, update journal (mirrored)
    python3 paper_trader.py status               # account summary + daily loss-limit check

By default every open/close is MIRRORED as a market order in your Alpaca paper
account (paper-api.alpaca.markets), and the actual fill price becomes the
journal's source of truth. Mirroring requires an open regular session — if the
order would queue, it is cancelled and you are told to retry at the open.
Use --no-mirror to keep a trade virtual-only.

Daily loss limit: 3% of starting equity ($300). When today's realized +
unrealized P&L hits it, the tool tells you to stand down until tomorrow.
No exceptions — that rule is the point.
"""

import argparse
import io
import json
import os
import smtplib
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.mime.text import MIMEText

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import api_get, fetch_bars, load_env, sma  # noqa: E402

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]
STATE_PATH = os.path.join(HERE, "paper_state.json")

START_EQUITY = 10000.0
RISK_FRACTION = 0.01
SL_PCT = 0.04
TP_PCT = 0.08
MAX_POSITIONS = 3
COST_PER_SIDE = 0.0005
DAILY_LOSS_LIMIT = START_EQUITY * 0.03  # $300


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


def alpaca_request(method, path, payload=None):
    base = os.environ.get("APCA_API_BASE_URL", "https://paper-api.alpaca.markets").rstrip("/")
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
        "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
    }
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
            return json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Alpaca API {e.code}: {e.read().decode()}") from e


def mirror_buy(sym, notional):
    """Market buy of $notional; must fill immediately (open session). Returns (price, qty)."""
    order = alpaca_request("POST", "/v2/orders", {
        "symbol": sym, "side": "buy", "type": "market",
        "time_in_force": "day", "notional": f"{notional:.2f}",
    })
    if order.get("status") != "filled" or not order.get("filled_avg_price"):
        alpaca_request("DELETE", f"/v2/orders/{order['id']}")
        raise RuntimeError(f"Order {order['id']} did not fill immediately (market closed?) — canceled.")
    return float(order["filled_avg_price"]), float(order["filled_qty"])


def mirror_sell(sym, qty):
    """Market sell of qty shares; must fill immediately. Returns fill price."""
    order = alpaca_request("POST", "/v2/orders", {
        "symbol": sym, "side": "sell", "type": "market",
        "time_in_force": "day", "qty": f"{qty:.6f}",
    })
    if order.get("status") != "filled" or not order.get("filled_avg_price"):
        alpaca_request("DELETE", f"/v2/orders/{order['id']}")
        raise RuntimeError(f"Order {order['id']} did not fill immediately (market closed?) — canceled.")
    return float(order["filled_avg_price"])


def alpaca_position_qty(sym):
    positions = alpaca_request("GET", f"/v2/positions?symbol={sym}")
    if not positions:
        return 0.0
    return float(positions[0]["qty"])


class _Tee:
    """Write to multiple streams (console + capture buffer)."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)

    def flush(self):
        for st in self.streams:
            st.flush()


def send_email_report(subject, body):
    """Email the scan report via SMTP if configured in .env; warn otherwise."""
    host = os.environ.get("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASS")
    to_addr = os.environ.get("SCAN_EMAIL_TO") or user
    if not (host and user and password):
        print("\n[notify] SMTP not configured — skipping email. Add SMTP_HOST/SMTP_PORT/"
              "SMTP_USER/SMTP_PASS (+ optional SCAN_EMAIL_TO) to .env")
        return False
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to_addr
    with smtplib.SMTP(host, port, timeout=30) as server:
        server.starttls()
        server.login(user, password)
        server.sendmail(user, [to_addr], msg.as_string())
    print(f"\n[notify] Report emailed to {to_addr}")
    return True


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


def cmd_scan(args):
    state = load_state()
    print("=" * 64)
    print(f"PAPER TRADER — {today()} (virtual ${state['starting_equity']:,.0f} account)")
    mode = "AUTO-EXECUTE entries/exits" if not args.no_auto else "report-only (--no-auto)"
    print(f"Mirror mode ON | scan: {mode}")
    print("=" * 64)

    exit_flags = {}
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
            flag, reason = "", None
            if px <= p["stop"]:
                flag, reason = "  <<< STOP HIT — closing now", "stop"
            elif px >= p["tp"]:
                flag, reason = "  <<< TAKE PROFIT HIT — closing now", "tp"
            if reason:
                exit_flags[sym] = reason
            print(f"  {sym:<8} entry ${p['entry']:,.2f} now ${px:,.2f}  "
                  f"uP&L ${upl:+,.2f}  stop ${p['stop']:,.2f} / tp ${p['tp']:,.2f}{flag}")

    # Auto-execute entries and exits (unless --no-auto)
    changed = False
    if not args.no_auto:
        realized_now = state["daily_realized_pnl"].get(today(), 0.0)
        unreal_now = sum((latest_price(s) / p["entry"] - 1) * p["cost_basis"]
                         for s, p in state["positions"].items()) if state["positions"] else 0.0
        day_total_now = realized_now + unreal_now
        if day_total_now <= -DAILY_LOSS_LIMIT:
            print(f"\n*** DAILY LOSS LIMIT HIT (${day_total_now:+,.2f}) — no new entries today; exits only. ***")
        else:
            for sym, _ in signals:
                if len(state["positions"]) >= MAX_POSITIONS:
                    break
                try:
                    if execute_entry(state, sym):
                        changed = True
                except RuntimeError as e:
                    print(f"  {sym}: entry not executed — {e}")
        for sym, reason in exit_flags.items():
            try:
                if execute_close(state, sym, reason=reason):
                    changed = True
            except RuntimeError as e:
                print(f"  {sym}: exit not executed — {e}")
    if changed:
        save_state(state)

    # Daily loss limit check
    realized_today = state["daily_realized_pnl"].get(today(), 0.0)
    unreal = sum((latest_price(s) / p["entry"] - 1) * p["cost_basis"]
                 for s, p in state["positions"].items()) if state["positions"] else 0.0
    day_total = realized_today + unreal
    print(f"\nToday's P&L: ${day_total:+,.2f} (realized {realized_today:+,.2f}, "
          f"unrealized {unreal:+,.2f}) | daily limit -${DAILY_LOSS_LIMIT:,.0f}")
    if day_total <= -DAILY_LOSS_LIMIT:
        print("*** DAILY LOSS LIMIT HIT — NO NEW TRADES TODAY. Close out and stop. ***")


def execute_entry(state, sym, no_mirror=False):
    """Open a position per strategy rules. Returns True if opened."""
    if sym in state["positions"]:
        return False  # idempotent: safe to re-run scan the same day
    eq = equity_of(state)
    notional = min(eq * RISK_FRACTION / SL_PCT, state["cash"])
    if notional < 50:
        return False
    if no_mirror:
        px = latest_price(sym) * (1 + COST_PER_SIDE)
        shares = notional / px
        cost = shares * px
        src = "virtual"
    else:
        print(f"Placing mirror market buy of ~${notional:,.2f} {sym} in Alpaca paper ...")
        px, shares = mirror_buy(sym, notional)
        cost = shares * px
        src = "Alpaca fill"
    state["cash"] -= cost
    state["positions"][sym] = {
        "entry": px, "shares": shares, "cost_basis": cost,
        "stop": px * (1 - SL_PCT), "tp": px * (1 + TP_PCT), "opened": today(),
    }
    print(f"OPENED {sym} [{src}]: {shares:.4f} sh @ ${px:,.2f} (${cost:,.2f})")
    print(f"  stop ${state['positions'][sym]['stop']:,.2f} | tp ${state['positions'][sym]['tp']:,.2f}")
    return True


def execute_close(state, sym, reason="manual", no_mirror=False):
    """Close a position per strategy rules. Returns True if closed."""
    p = state["positions"][sym]
    if no_mirror:
        px = latest_price(sym) * (1 - COST_PER_SIDE)
        proceeds = p["shares"] * px
        src = "virtual"
    else:
        qty = alpaca_position_qty(sym)
        if qty <= 0:
            raise RuntimeError(f"No {sym} position in Alpaca paper to mirror-close.")
        print(f"Placing mirror market sell of {qty:.4f} {sym} in Alpaca paper ...")
        px = mirror_sell(sym, qty)
        proceeds = qty * px
        src = "Alpaca fill"
    pnl = proceeds - p["cost_basis"]
    state["cash"] += proceeds
    del state["positions"][sym]
    state["trades"].append({"symbol": sym, "price": px, "qty": p["shares"],
                            "date": today(), "reason": reason, "pnl": pnl})
    d = today()
    state["daily_realized_pnl"][d] = state["daily_realized_pnl"].get(d, 0.0) + pnl
    print(f"CLOSED {sym} [{src}] @ ${px:,.2f}: P&L ${pnl:+,.2f}")
    return True


def cmd_open(args):
    state = load_state()
    sym = args.symbol.upper()
    if len(state["positions"]) >= MAX_POSITIONS:
        sys.exit(f"Blocked: already at max {MAX_POSITIONS} positions.")
    if sym in state["positions"]:
        sys.exit(f"Already holding {sym}.")
    execute_entry(state, sym, no_mirror=args.no_mirror)
    save_state(state)
    print(f"  cash left ${state['cash']:,.2f} | equity ${equity_of(state):,.2f}")


def cmd_close(args):
    state = load_state()
    sym = args.symbol.upper()
    if sym not in state["positions"]:
        sys.exit(f"No open position for {sym}.")
    execute_close(state, sym, reason=args.reason or "manual", no_mirror=args.no_mirror)
    save_state(state)
    day_total = state["daily_realized_pnl"].get(today(), 0.0)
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
    ap = argparse.ArgumentParser(description="Paper-trading companion (virtual $10k account)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="signals + status; auto-executes entries/exits")
    p_scan.add_argument("--no-auto", action="store_true", help="report only, do not execute")
    p_scan.add_argument("--email", action="store_true",
                        help="also email the report (SMTP via .env)")
    p_open = sub.add_parser("open", help="record an entry (mirrored to Alpaca paper)")
    p_open.add_argument("symbol")
    p_open.add_argument("--no-mirror", action="store_true", help="virtual-only, no Alpaca order")
    p_close = sub.add_parser("close", help="record an exit (mirrored to Alpaca paper)")
    p_close.add_argument("symbol")
    p_close.add_argument("--reason", choices=["stop", "tp", "time", "manual"], default=None)
    p_close.add_argument("--no-mirror", action="store_true", help="virtual-only, no Alpaca order")
    sub.add_parser("status", help="account summary + journal")

    args = ap.parse_args()
    buf, real_stdout = None, sys.stdout
    if args.cmd == "scan" and getattr(args, "email", False):
        buf = io.StringIO()
        sys.stdout = _Tee(real_stdout, buf)
    try:
        {"scan": cmd_scan, "open": cmd_open, "close": cmd_close, "status": cmd_status}[args.cmd](args)
    except RuntimeError as e:
        if buf is not None:
            sys.stdout = real_stdout
        sys.exit(f"Error: {e}")
    if buf is not None:
        sys.stdout = real_stdout
        send_email_report(f"Alpaca Paper Scan — {today()}", buf.getvalue())


if __name__ == "__main__":
    main()

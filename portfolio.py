#!/usr/bin/env python3
"""Alpaca paper-trading portfolio checker.

Usage:
    python3 trading/portfolio.py                 # full report
    python3 trading/portfolio.py --watch AAPL,SPY   # add live quotes for tickers
    python3 trading/portfolio.py --json           # machine-readable output

Reads APCA_API_KEY_ID / APCA_API_SECRET_KEY from trading/.env (or the environment).
Uses only the Python standard library.
"""

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    """Load KEY=VALUE pairs from trading/.env without overriding real env vars."""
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
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def fmt_usd(v):
    sign = "-" if v < 0 else ""
    return f"{sign}${abs(v):,.2f}"


def parse_option_symbol(sym):
    """Parse OCC option symbol like 'AAPL  260116C00350000' into readable parts."""
    m = re.match(r"^(\S+)\s+(\d{6})([CP])(\d{8})$", sym)
    if not m:
        return None
    underlying, expiry, cp, strike_raw = m.groups()
    try:
        exp_date = datetime.strptime(expiry, "%y%m%d").date()
        strike = int(strike_raw) / 1000
    except ValueError:
        return None
    kind = "Call" if cp == "C" else "Put"
    return f"{underlying} {exp_date:%Y-%m-%d} {kind} ${strike:g}"


def main():
    parser = argparse.ArgumentParser(description="Alpaca paper portfolio checker")
    parser.add_argument("--watch", help="Comma-separated tickers to quote (e.g. AAPL,SPY)")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args()

    load_env()
    missing = [k for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing env vars: {', '.join(missing)} (check trading/.env)")

    base = os.environ.get("APCA_API_BASE_URL", "https://paper-api.alpaca.markets").rstrip("/")
    data_base = os.environ.get("APCA_DATA_BASE_URL", "https://data.alpaca.markets").rstrip("/")

    account = api_get(base, "/v2/account")
    positions = api_get(base, "/v2/positions")
    orders = api_get(base, "/v2/orders?status=open")

    if args.json:
        print(json.dumps({"account": account, "positions": positions, "open_orders": orders}, indent=2))
        return

    # ---- Account summary -------------------------------------------------
    print("=" * 62)
    print(f"ALPACA PAPER PORTFOLIO   {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    print("=" * 62)
    print(f"Cash:            {fmt_usd(float(account['cash']))}")
    print(f"Buying power:    {fmt_usd(float(account['buying_power']))}")
    print(f"Portfolio value: {fmt_usd(float(account['portfolio_value']))}")
    eq = float(account["equity"]) - float(account["cash"])
    if abs(eq) > 0.005:
        print(f"Unrealized P&L:  {fmt_usd(eq)}")

    # ---- Positions -------------------------------------------------------
    by_class = {"us_equity": [], "option": [], "crypto": []}
    for p in positions:
        by_class.setdefault(p.get("asset_class", "other"), []).append(p)

    for cls, label in (("us_equity", "STOCKS"), ("option", "OPTIONS"), ("crypto", "CRYPTO")):
        rows = by_class.get(cls, [])
        if not rows:
            continue
        print(f"\n{label}")
        print("-" * 62)
        for p in sorted(rows, key=lambda x: -abs(float(x["market_value"]))):
            qty = float(p["qty"])
            mv = float(p["market_value"])
            upl = float(p.get("unrealized_pl") or 0)
            uplp = float(p.get("unrealized_plpc") or 0) * 100
            if cls == "option":
                name = parse_option_symbol(p["symbol"]) or p["symbol"]
                qty_s = f"{qty:g} contracts"
            elif cls == "crypto":
                name, qty_s = p["symbol"], f"{qty:,.6g}"
            else:
                name, qty_s = p["symbol"], f"{qty:g}"
            pl_s = "" if abs(upl) < 0.005 else f"  {fmt_usd(upl)} ({uplp:+.2f}%)"
            print(f"  {name:<38} {qty_s:>16}  MV {fmt_usd(mv):>14}{pl_s}")

    if not positions:
        print("\nNo open positions.")

    # ---- Open orders -----------------------------------------------------
    if orders:
        print("\nOPEN ORDERS")
        print("-" * 62)
        for o in orders:
            price = f"@ {float(o['limit_price']):g}" if o.get("limit_price") else ""
            stop = f" stop {float(o['stop_price']):g}" if o.get("stop_price") else ""
            print(f"  {o['side'].upper():<4} {float(o['qty']):g} x {o['symbol']:<12} "
                  f"{o['type']} {price}{stop} [{o['time_in_force']}] status={o['status']}")
    else:
        print("\nNo open orders.")

    # ---- Watchlist quotes ------------------------------------------------
    if args.watch:
        print("\nWATCHLIST")
        print("-" * 62)
        for sym in [s.strip().upper() for s in args.watch.split(",") if s.strip()]:
            try:
                if "/" in sym:  # crypto pair, e.g. BTC/USD
                    from urllib.parse import quote as urlquote
                    batch = api_get(data_base, f"/v1beta3/crypto/us/snapshots?symbols={urlquote(sym)}")
                    snap = (batch.get("snapshots") or {}).get(sym)
                    if not snap:
                        raise ValueError(f"no snapshot for {sym}")
                else:
                    snap = api_get(data_base, f"/v2/stocks/{sym}/snapshot")
                trade = snap.get("latestTrade") or {}
                quote = snap.get("latestQuote") or {}
                price = float(trade.get("p", 0))
                bid, ask = float(quote.get("bp", 0)), float(quote.get("ap", 0))
                t = trade.get("t", "")[:19].replace("T", " ")
                print(f"  {sym:<8} last {price:>10,.2f}   bid/ask {bid:,.2f}/{ask:,.2f}   ({t} UTC)")
            except Exception as e:
                print(f"  {sym:<8} (no data: {e})")

    print()


if __name__ == "__main__":
    main()

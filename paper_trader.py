#!/usr/bin/env python3
"""Paper-trading companion for registered strategies (see strategies.py).

Each strategy gets its OWN virtual $10,000 portfolio in a separate state file
(paper_state_<strategy>.json) with its own journal and loss limit — so multiple
strategies can be validated side-by-side without interfering. Entry/exit rules
come from the strategy definition; sizing is 1% equity risk per trade.

A fourth portfolio, "dca", runs the SPY dollar-cost-averaging benchmark as a
live portfolio: $10k initial + $100 on the first open session of each month,
held forever (no exits by design). It is exempt from the daily loss limit —
DCA buys regardless of short-term P&L, which is the point. The scheduled job
mirrors ONLY this portfolio to the Alpaca paper account (--mirror dca); the
signal strategies stay virtual-only.

Commands:
    python3 paper_trader.py scan                 # signals + status; AUTO-EXECUTES entries
                                                 # and stop/TP/signal exits (--no-auto for
                                                 # report-only)
    python3 paper_trader.py open SYM             # record an entry
    python3 paper_trader.py close SYM            # record an exit, update journal
    python3 paper_trader.py status               # account summary + daily loss-limit check

Options (after the subcommand, e.g. `scan --strategy momentum`):
    --strategy NAME   which portfolio to run: a strategy name, "dca", or "all"
                      to run every portfolio in sequence (default: trend)
    --mirror [NAMES]  also place real orders in your Alpaca paper account. OFF by
                      default so multiple portfolios never mix in one broker
                      account. Bare `--mirror` mirrors the selected portfolio(s);
                      `--mirror dca` with `--strategy all` mirrors only DCA.
                      (The scheduled morning job runs --mirror dca.)

Mirroring requires an open regular session — if a market order would queue,
it is auto-cancelled and nothing is recorded; retry at the open. When
mirroring, the actual fill price becomes the journal's source of truth.

Daily loss limit: 3% of starting equity ($300) per portfolio. When today's
realized + unrealized P&L hits it, no new entries are made that day (exits
still run). No exceptions — that rule is the point.
"""

import argparse
import io
import json
import os
import smtplib
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.mime.text import MIMEText

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backtest import api_get, fetch_bars, load_env, prepare_indicators  # noqa: E402
from strategies import STRATEGIES, get_strategy  # noqa: E402

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]
PORTFOLIOS = sorted(STRATEGIES) + ["dca"]  # dca is not a signal strategy (see below)

DCA_SYMBOL = "SPY"
DCA_INITIAL = 10000.0   # initial investment, matches the backtest funding
DCA_MONTHLY = 100.0     # added on the first open session of each month

START_EQUITY = 10000.0
RISK_FRACTION = 0.01
MAX_POSITIONS = 3
COST_PER_SIDE = 0.0005
DAILY_LOSS_LIMIT = START_EQUITY * 0.03  # $300, per portfolio


def state_path(strategy_name):
    return os.path.join(HERE, f"paper_state_{strategy_name}.json")


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_state(strategy_name):
    path = state_path(strategy_name)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    if strategy_name == "dca":
        # DCA starts empty; the initial $10k arrives as a contribution (deposit),
        # matching how monthly deposits are funded in the backtest.
        return {"starting_equity": 0.0, "cash": 0.0, "positions": {}, "trades": [],
                "daily_realized_pnl": {}, "contributions": []}
    return {"starting_equity": START_EQUITY, "cash": START_EQUITY,
            "positions": {}, "trades": [], "daily_realized_pnl": {}}


def save_state(state, strategy_name):
    with open(state_path(strategy_name), "w") as f:
        json.dump(state, f, indent=2)


def equity_of(state):
    return state["cash"] + sum(p["cost_basis"] for p in state["positions"].values())


def mirror_enabled(args, name):
    """--mirror is off by default; bare --mirror mirrors the selected portfolio(s);
    `--mirror dca` with --strategy all mirrors only the named portfolios."""
    if not args.mirror:
        return False
    if args.mirror == "*":
        return True
    return name in [s.strip() for s in args.mirror.split(",")]


def market_open():
    try:
        return bool(alpaca_request("GET", "/v2/clock").get("is_open"))
    except Exception as e:
        print(f"  clock check failed ({e}) — treating market as closed")
        return False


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


def _settle_order(order, timeout=10.0):
    """Wait for a market order to settle.

    Paper fills can lag the POST response by a few seconds (the API returns
    status 'new' and fills moments later), so poll briefly before treating a
    non-filled order as a failure — that's what lets us tell 'market closed'
    apart from normal fill latency without queueing anything overnight.
    """
    if order.get("status") == "filled" and order.get("filled_avg_price"):
        return order
    deadline = time.time() + timeout
    while True:
        o = alpaca_request("GET", f"/v2/orders/{order['id']}")
        if o.get("status") in ("filled", "canceled", "expired") or time.time() >= deadline:
            return o
        time.sleep(0.5)


def _cancel_quietly(order_id):
    try:
        alpaca_request("DELETE", f"/v2/orders/{order_id}")
    except RuntimeError:
        pass  # already canceled/expired


def mirror_buy(sym, notional):
    """Market buy of $notional; must fill promptly (open session). Returns (price, qty)."""
    order = alpaca_request("POST", "/v2/orders", {
        "symbol": sym, "side": "buy", "type": "market",
        "time_in_force": "day", "notional": f"{notional:.2f}",
    })
    order = _settle_order(order)
    if order.get("status") != "filled" or not order.get("filled_avg_price"):
        _cancel_quietly(order["id"])
        raise RuntimeError(f"Order {order['id']} did not fill promptly (market closed?) — canceled.")
    return float(order["filled_avg_price"]), float(order["filled_qty"])


def mirror_sell(sym, qty):
    """Market sell of qty shares; must fill promptly. Returns fill price.

    `qty` is the broker-reported quantity string, passed through verbatim —
    never round it: rounding UP makes Alpaca reject the order (requested > held).
    """
    order = alpaca_request("POST", "/v2/orders", {
        "symbol": sym, "side": "sell", "type": "market",
        "time_in_force": "day", "qty": str(qty),
    })
    order = _settle_order(order)
    if order.get("status") != "filled" or not order.get("filled_avg_price"):
        _cancel_quietly(order["id"])
        raise RuntimeError(f"Order {order['id']} did not fill promptly (market closed?) — canceled.")
    return float(order["filled_avg_price"])


def alpaca_position_qty(sym):
    """Broker-reported position qty as a string (full precision, no rounding)."""
    positions = alpaca_request("GET", f"/v2/positions?symbol={sym}")
    if not positions:
        return "0"
    return str(positions[0]["qty"])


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
    try:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls()
            server.login(user, password)
            server.sendmail(user, [to_addr], msg.as_string())
    except smtplib.SMTPException as e:
        print(f"\n[notify] Email failed: {e}")
        return False
    print(f"\n[notify] Report emailed to {to_addr}")
    return True


def fetch_universe_bars():
    """Recent daily bars for the whole universe (last completed sessions only)."""
    data = {}
    for sym in UNIVERSE:
        try:
            data[sym] = fetch_bars(sym, "2025-06-01")
        except Exception as e:
            print(f"  {sym}: data error ({e})", file=sys.stderr)
    return data


def check_entry_signals(strat, ind):
    """Signals from the last COMPLETED bar (execute at next session's open)."""
    out = []
    for sym in UNIVERSE:
        if sym not in ind or len(ind[sym]["closes"]) < 201:
            continue
        i = len(ind[sym]["closes"]) - 1
        try:
            fired = strat.entry_signal(ind[sym], i)
        except Exception:
            fired = False
        if fired:
            out.append((sym, ind[sym]["closes"][i]))
    return out


def cmd_scan(args):
    if args.strategy == "all":
        for name in PORTFOLIOS:
            print("\n" + "#" * 64)
            print(f"# PORTFOLIO: {name}")
            print("#" * 64)
            sub_args = argparse.Namespace(strategy=name, no_auto=args.no_auto,
                                          mirror=args.mirror)
            try:
                _cmd_scan_one(sub_args)
            except RuntimeError as e:
                print(f"[{name}] scan failed: {e}")
        return
    _cmd_scan_one(args)


def _cmd_scan_one(args):
    if args.strategy == "dca":
        return _cmd_scan_dca(args)
    state = load_state(args.strategy)
    strat = get_strategy(args.strategy)
    mirror_on = mirror_enabled(args, args.strategy)
    print("=" * 64)
    print(f"PAPER TRADER — {today()} | strategy: {strat.name} "
          f"(virtual ${state['starting_equity']:,.0f})")
    mode = "AUTO-EXECUTE entries/exits" if not args.no_auto else "report-only (--no-auto)"
    mirror = "ON (Alpaca paper)" if mirror_on else "off (virtual only)"
    print(f"scan: {mode} | Alpaca mirror: {mirror}")
    print("=" * 64)

    bars_data = fetch_universe_bars()
    ind = prepare_indicators(bars_data)
    last_i = {s: len(d["closes"]) - 1 for s, d in ind.items()}

    exit_flags = {}
    signals = check_entry_signals(strat, ind)
    if signals:
        print("\nENTRY SIGNALS (from last completed close):")
        for sym, c in signals:
            blocked = " [BLOCKED: max positions]" if len(state["positions"]) >= MAX_POSITIONS else ""
            print(f"  {sym:<8} last close ${c:,.2f}{blocked}")
    else:
        print("\nNo entry signals from the last completed session.")

    prices = {}
    if state["positions"]:
        print("\nOPEN POSITIONS:")
        for sym, p in sorted(state["positions"].items()):
            try:
                px = latest_price(sym)
            except Exception as e:
                print(f"  {sym}: price error ({e})")
                continue
            prices[sym] = px
            upl = (px / p["entry"] - 1) * p["cost_basis"]
            flag, reason = "", None
            if px <= p["stop"]:
                flag, reason = "  <<< STOP HIT — closing now", "stop"
            elif px >= p["tp"]:
                flag, reason = "  <<< TAKE PROFIT HIT — closing now", "tp"
            else:
                # Strategy signal exit (evaluated on the last completed bar)
                if sym in ind and strat.exit_check(ind[sym], last_i[sym], p) is not None:
                    flag, reason = "  <<< SIGNAL EXIT — closing now", "signal"
                elif sym in bars_data and p.get("opened"):
                    # Time stop: trading days elapsed since open
                    elapsed = sum(1 for b in bars_data[sym] if b["t"] > p["opened"])
                    if elapsed >= strat.max_hold:
                        flag, reason = f"  <<< TIME STOP ({elapsed}d) — closing now", "time"
            if reason:
                exit_flags[sym] = reason
            print(f"  {sym:<8} entry ${p['entry']:,.2f} now ${px:,.2f}  "
                  f"uP&L ${upl:+,.2f}  stop ${p['stop']:,.2f} / tp ${p['tp']:,.2f}{flag}")

    # Auto-execute entries and exits (unless --no-auto)
    changed = False
    if not args.no_auto:
        realized_now = state["daily_realized_pnl"].get(today(), 0.0)
        unreal_now = sum((prices.get(s, p["entry"]) / p["entry"] - 1) * p["cost_basis"]
                         for s, p in state["positions"].items()) if state["positions"] else 0.0
        day_total_now = realized_now + unreal_now
        if day_total_now <= -DAILY_LOSS_LIMIT:
            print(f"\n*** DAILY LOSS LIMIT HIT (${day_total_now:+,.2f}) — no new entries today; exits only. ***")
        else:
            for sym, _ in signals:
                if len(state["positions"]) >= MAX_POSITIONS:
                    break
                try:
                    if execute_entry(state, args.strategy, strat, sym, mirror=mirror_on):
                        changed = True
                except RuntimeError as e:
                    print(f"  {sym}: entry not executed — {e}")
        for sym, reason in exit_flags.items():
            try:
                if execute_close(state, args.strategy, sym, reason=reason, mirror=mirror_on):
                    changed = True
            except RuntimeError as e:
                print(f"  {sym}: exit not executed — {e}")
    if changed:
        save_state(state, args.strategy)

    # Daily loss limit check (post-execution state)
    realized_today = state["daily_realized_pnl"].get(today(), 0.0)
    unreal = sum((prices.get(s, p["entry"]) / p["entry"] - 1) * p["cost_basis"]
                 for s, p in state["positions"].items()) if state["positions"] else 0.0
    day_total = realized_today + unreal
    print(f"\nToday's P&L: ${day_total:+,.2f} (realized {realized_today:+,.2f}, "
          f"unrealized {unreal:+,.2f}) | daily limit -${DAILY_LOSS_LIMIT:,.0f}")
    if day_total <= -DAILY_LOSS_LIMIT:
        print("*** DAILY LOSS LIMIT HIT — NO NEW TRADES TODAY. Close out and stop. ***")


def _dca_contribute(state, amount, label, mirror=False):
    """Buy $amount of SPY; each contribution is a deposit (new money), and buys
    accumulate into the single DCA position at a weighted-average entry."""
    if not mirror:
        px = latest_price(DCA_SYMBOL) * (1 + COST_PER_SIDE)
        shares = amount / px
        cost = amount
        src = "virtual"
    else:
        print(f"Placing mirror market buy of ~${amount:,.2f} {DCA_SYMBOL} in Alpaca paper ...")
        px, shares = mirror_buy(DCA_SYMBOL, amount)
        cost = shares * px
        src = "Alpaca fill"
    state["cash"] += amount  # contribution arrives as new money (as in the backtest)
    pos = state["positions"].get(DCA_SYMBOL)
    if pos:
        total_shares = pos["shares"] + shares
        pos["entry"] = (pos["cost_basis"] + cost) / total_shares
        pos["shares"] = total_shares
        pos["cost_basis"] += cost
    else:
        state["positions"][DCA_SYMBOL] = {
            "entry": px, "shares": shares, "cost_basis": cost,
            "stop": None, "tp": None, "opened": today(), "strategy": "dca",
        }
    state["cash"] -= cost
    state.setdefault("contributions", []).append(
        {"date": today(), "amount": amount, "label": label})
    state["last_contribution_month"] = today()[:7]
    print(f"CONTRIBUTED ${cost:,.2f} {DCA_SYMBOL} [{src}] @ ${px:,.2f} "
          f"({shares:.4f} sh) — {label}")
    return True


def _cmd_scan_dca(args):
    """SPY DCA portfolio: $10k initial + $100 on the first open session of each
    month, held forever. No exits and exempt from the daily loss limit — buying
    through drawdowns is the strategy."""
    state = load_state("dca")
    mirror_on = mirror_enabled(args, "dca")
    print("=" * 64)
    print(f"PAPER TRADER — {today()} | portfolio: dca (SPY buy & hold, $10k + $100/mo)")
    mode = "AUTO-EXECUTE contributions" if not args.no_auto else "report-only (--no-auto)"
    mirror = "ON (Alpaca paper)" if mirror_on else "off (virtual only)"
    print(f"scan: {mode} | Alpaca mirror: {mirror}")
    print("=" * 64)

    px = None
    if DCA_SYMBOL in state["positions"]:
        p = state["positions"][DCA_SYMBOL]
        try:
            px = latest_price(DCA_SYMBOL)
        except Exception as e:
            print(f"  {DCA_SYMBOL}: price error ({e})")
        upl = (px / p["entry"] - 1) * p["cost_basis"] if px else 0.0
        print(f"\nHOLDING {DCA_SYMBOL}: {p['shares']:.4f} sh @ avg ${p['entry']:,.2f} "
              f"(cost ${p['cost_basis']:,.2f})" + (f"  uP&L ${upl:+,.2f}" if px else ""))
        print("No exits by design — DCA holds through everything.")
    else:
        print(f"\nNo {DCA_SYMBOL} position yet — initial ${DCA_INITIAL:,.0f} contribution "
              f"pending the first open session.")

    contribs = state.get("contributions", [])
    if contribs:
        total_in = sum(c["amount"] for c in contribs)
        print(f"Contributions: {len(contribs)} so far, ${total_in:,.0f} invested "
              f"(last month {state.get('last_contribution_month')})")
    else:
        print("Contributions: none yet.")

    changed = False
    if not args.no_auto:
        if market_open():
            cur_month = today()[:7]
            last_month = state.get("last_contribution_month")
            try:
                if last_month is None:
                    _dca_contribute(state, DCA_INITIAL, "initial", mirror=mirror_on)
                    changed = True
                elif cur_month != last_month:
                    _dca_contribute(state, DCA_MONTHLY, f"monthly {cur_month}",
                                    mirror=mirror_on)
                    changed = True
            except RuntimeError as e:
                print(f"  contribution not executed — {e} (will retry next open session)")
        else:
            print("\nMarket closed — contributions deferred to the next open session.")
    if changed:
        save_state(state, "dca")

    # P&L: unrealized only (DCA never sells), no loss-limit gate by design
    realized_today = state["daily_realized_pnl"].get(today(), 0.0)
    p = state["positions"].get(DCA_SYMBOL)
    unreal = ((px or p["entry"]) / p["entry"] - 1) * p["cost_basis"] if (p and px) else 0.0
    print(f"\nToday's P&L: ${realized_today + unreal:+,.2f} "
          f"(unrealized {unreal:+,.2f}) | loss limit exempt by design")


def execute_entry(state, strategy_name, strat, sym, mirror=False):
    """Open a position per the strategy's rules. Returns True if opened."""
    if sym in state["positions"]:
        return False  # idempotent: safe to re-run scan the same day
    eq = equity_of(state)
    notional = min(eq * RISK_FRACTION / strat.stop_pct, state["cash"])
    if notional < 50:
        return False
    if not mirror:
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
        "stop": px * (1 - strat.stop_pct), "tp": px * (1 + strat.tp_pct),
        "opened": today(), "strategy": strategy_name,
    }
    print(f"OPENED {sym} [{src}]: {shares:.4f} sh @ ${px:,.2f} (${cost:,.2f})")
    print(f"  stop ${state['positions'][sym]['stop']:,.2f} | tp ${state['positions'][sym]['tp']:,.2f}")
    return True


def execute_close(state, strategy_name, sym, reason="manual", mirror=False):
    """Close a position per the strategy's rules. Returns True if closed."""
    p = state["positions"][sym]
    if not mirror:
        px = latest_price(sym) * (1 - COST_PER_SIDE)
        proceeds = p["shares"] * px
        src = "virtual"
    else:
        qty = alpaca_position_qty(sym)
        if float(qty) <= 0:
            raise RuntimeError(f"No {sym} position in Alpaca paper to mirror-close.")
        print(f"Placing mirror market sell of {qty} {sym} in Alpaca paper ...")
        px = mirror_sell(sym, qty)
        proceeds = float(qty) * px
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
    if args.strategy == "dca":
        sys.exit("The DCA portfolio is managed automatically by `scan` — no manual open/close.")
    state = load_state(args.strategy)
    strat = get_strategy(args.strategy)
    sym = args.symbol.upper()
    if len(state["positions"]) >= MAX_POSITIONS:
        sys.exit(f"Blocked: already at max {MAX_POSITIONS} positions.")
    if sym in state["positions"]:
        sys.exit(f"Already holding {sym}.")
    execute_entry(state, args.strategy, strat, sym, mirror=args.mirror)
    save_state(state, args.strategy)
    print(f"  cash left ${state['cash']:,.2f} | equity ${equity_of(state):,.2f}")


def cmd_close(args):
    if args.strategy == "dca":
        sys.exit("The DCA portfolio is managed automatically by `scan` — no manual open/close.")
    state = load_state(args.strategy)
    sym = args.symbol.upper()
    if sym not in state["positions"]:
        sys.exit(f"No open position for {sym}.")
    execute_close(state, args.strategy, sym, reason=args.reason or "manual", mirror=args.mirror)
    save_state(state, args.strategy)
    day_total = state["daily_realized_pnl"].get(today(), 0.0)
    if day_total <= -DAILY_LOSS_LIMIT:
        print("*** DAILY LOSS LIMIT HIT — NO MORE TRADES TODAY. ***")


def cmd_status(args):
    state = load_state(args.strategy)
    eq = equity_of(state)
    trades = state["trades"]
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gw, gl = sum(t["pnl"] for t in wins), -sum(t["pnl"] for t in losses)
    pf = gw / gl if gl > 0 else float("inf")

    is_dca = args.strategy == "dca"
    label = ("portfolio: dca (SPY buy & hold, $10k + $100/mo)" if is_dca
             else f"strategy: {get_strategy(args.strategy).name}")
    print("=" * 64)
    print(f"PAPER TRADER STATUS — {today()} | {label}")
    print("=" * 64)
    if is_dca:
        invested = sum(c["amount"] for c in state.get("contributions", []))
        ret = (eq / invested - 1) * 100 if invested else 0.0
        print(f"Equity: ${eq:,.2f} ({ret:+.1f}% on ${invested:,.0f} contributed) | "
              f"Cash: ${state['cash']:,.2f}")
    else:
        print(f"Equity: ${eq:,.2f} ({(eq / START_EQUITY - 1) * 100:+.1f}% vs start) | "
              f"Cash: ${state['cash']:,.2f}")
    if state["positions"]:
        print("Open positions:")
        for sym, p in sorted(state["positions"].items()):
            exits = ("hold — no exits by design" if p.get("stop") is None
                     else f"stop ${p['stop']:,.2f} / tp ${p['tp']:,.2f}")
            print(f"  {sym:<8} entry ${p['entry']:,.2f} ({p['opened']}) {exits}")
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
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--strategy", default="trend",
                        choices=PORTFOLIOS + ["all"],
                        help="portfolio to use, or 'all' for every portfolio (default: trend)")
    common.add_argument("--mirror", nargs="?", const="*", default=None,
                        metavar="NAME[,NAME...]",
                        help="also place orders in your Alpaca paper account; bare "
                             "--mirror mirrors the selected portfolio(s), or name specific "
                             "ones (e.g. --mirror dca with --strategy all)")

    ap = argparse.ArgumentParser(description="Paper-trading companion (virtual $10k per strategy)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", parents=[common],
                            help="signals + status; auto-executes entries/exits")
    p_scan.add_argument("--no-auto", action="store_true", help="report only, do not execute")
    p_scan.add_argument("--email", action="store_true",
                        help="also email the report (SMTP via .env)")
    p_open = sub.add_parser("open", parents=[common], help="record an entry")
    p_open.add_argument("symbol")
    p_close = sub.add_parser("close", parents=[common], help="record an exit")
    p_close.add_argument("symbol")
    p_close.add_argument("--reason",
                         choices=["stop", "tp", "time", "signal", "manual"], default=None)
    sub.add_parser("status", parents=[common], help="account summary + journal")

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

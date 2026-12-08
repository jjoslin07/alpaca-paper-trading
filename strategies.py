"""Strategy definitions shared by backtest.py, compare.py, and paper_trader.py.

A strategy is long-only and defines:
  - entry_signal(d, i): True if a position should be opened. Evaluated on bar i's
    CLOSE; the engine executes at bar i+1's open (no lookahead). `d` holds
    per-symbol arrays: closes, sma10, sma20, sma50, sma200, rsi14 (None until
    enough history exists).
  - stop_pct / tp_pct / max_hold: default exit rules enforced by the engine.
  - exit_check(d, i, pos): optional custom exit evaluated AFTER stop/TP each bar;
    return (price, reason) or None.

Position sizing (1% equity risk), costs, and the 3-position cap live in the
engine (backtest.py / paper_trader.py), not here — strategies only decide WHEN.
"""


class Strategy:
    name = "base"
    description = ""
    stop_pct = 0.04
    tp_pct = 0.08
    max_hold = 30

    def entry_signal(self, d, i):
        raise NotImplementedError

    def exit_check(self, d, i, pos):
        return None


class TrendPullback(Strategy):
    """Baseline: long-term uptrend + pullback recovery.

    Entry: close > SMA(slow) AND close crosses above SMA(fast) from below.
    Exits: fixed stop/TP/time as configured (defaults 4% / 8% / 30 bars).
    """

    name = "trend"
    description = "close>SMA200 + cross above SMA20 from below; SL4/TP8/30bar"
    stop_pct, tp_pct, max_hold = 0.04, 0.08, 30

    def __init__(self, fast="sma20", slow="sma200"):
        self.fast, self.slow = fast, slow

    def entry_signal(self, d, i):
        c, pc = d["closes"][i], d["closes"][i - 1]
        f, pf, s = d[self.fast][i], d[self.fast][i - 1], d[self.slow][i]
        if None in (f, pf, s):
            return False
        return c > s and pc <= pf and c > f


class MomentumBreakout(Strategy):
    """Donchian breakout: buy strength, let winners run.

    Entry: close breaks above the prior 20-day high while > SMA200.
    Exits: wider stop/target than trend (5% / 10%), 30-bar time stop.
    """

    name = "momentum"
    description = "close > prior 20d high while >SMA200; SL5/TP10/30bar"
    stop_pct, tp_pct, max_hold = 0.05, 0.10, 30

    def entry_signal(self, d, i):
        if i < 21:
            return False
        c = d["closes"][i]
        s200 = d["sma200"][i]
        if s200 is None:
            return False
        prior_high = max(d["closes"][i - 20:i])
        return c > s200 and c > prior_high


class RSIMeanReversion(Strategy):
    """Buy washed-out dips inside an uptrend; exit when momentum normalizes.

    Entry: RSI(14) < 30 while close > SMA200.
    Exits: RSI back above 50 (signal exit at that bar's close), or 4% stop /
    6% target / 20-bar time stop — whichever comes first.
    """

    name = "rsi"
    description = "RSI14<30 while >SMA200; exit RSI>50, SL4/TP6/20bar"
    stop_pct, tp_pct, max_hold = 0.04, 0.06, 20

    def entry_signal(self, d, i):
        rsi_v, s200 = d["rsi14"][i], d["sma200"][i]
        if rsi_v is None or s200 is None:
            return False
        return d["closes"][i] > s200 and rsi_v < 30

    def exit_check(self, d, i, pos):
        rsi_v = d["rsi14"][i]
        if rsi_v is not None and rsi_v > 50:
            return d["closes"][i], "signal"
        return None


STRATEGIES = {
    s.name: s for s in (TrendPullback(), MomentumBreakout(), RSIMeanReversion())
}


def get_strategy(name):
    if name not in STRATEGIES:
        raise KeyError(f"Unknown strategy '{name}'. Available: {', '.join(STRATEGIES)}")
    return STRATEGIES[name]

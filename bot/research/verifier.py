"""Pass/fail verifier for daily-bar strategies: does a rule have a real, out-of-sample edge?

Every check here is a lesson from the handover (section 7): the intraday strategy, five ETF rules and 12-month
momentum all looked promising somewhere and none survived a fair test. A strategy is ACCEPTED only if all of
these hold; any failure REJECTS it:

  lookahead      Signals computed on data cut at a date equal the signals computed on the full history, for every
                 row up to that date (a rule that peeks at later bars changes its past when the future is removed).
  next_bar_fill  The simulator fills a signal from day N's close at day N+1's open, never earlier (probed with a
                 synthetic market).
  costs          Every entry and exit pays the per-side cost (each trade is compared with the same trade at zero cost).
  oos_untouched  Tuning only sees the first part of the history: scrambling every later price leaves the chosen
                 setting unchanged.
  min_trades     At least MIN_TRADES out-of-sample trades.
  t_stat         mean_trade / (std_trade / sqrt(n)) above MIN_T out of sample. Trades that overlap in time are not
                 independent, so the true figure is lower than this one; treat a pass as necessary, not sufficient.
  benchmarks     Out-of-sample Sharpe above holding SPY and above holding every stock on the list equally (the fair
                 comparison when the list itself is biased).
  survivorship   The stock list must be point-in-time (what was known at each date). Today's list of popular stocks
                 is made of past winners, which flatters any rule that buys them.

The simulator is `bot.research.swing_study.simulate` (signals at the close, trades at the next open, slots of equal
size), so the verdict applies to the same rules the live sleeves trade (`bot/swing_sleeves.py`).
"""

from __future__ import annotations

import inspect
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from bot import swing_sleeves as live
from bot.research.strategies import rsi
from bot.research.swing_study import SLOTS, simulate

SPLIT = 0.70  # tune on the first 70% of trading days, judge once on the rest
MIN_TRADES = 100
MIN_T = 3.0
DEFAULT_COST = 0.0020  # a side: Trading 212's 0.15% FX fee on a pound account plus 0.05% slippage
LOOKAHEAD_CUTS = (0.35, 0.55, 0.75, 0.95)
EXPERIMENT_LOG = Path("logs/experiments.csv")

Signals = Dict[str, Any]  # keyword arguments for swing_study.simulate: entry, exit_, rank, optional max_hold


@dataclass(frozen=True)
class Spec:
    """A strategy to verify. `signals(closes, spy, params)` must only use each row's past and present."""

    name: str
    signals: Callable[[pd.DataFrame, pd.Series, Dict[str, Any]], Signals]
    grid: List[Dict[str, Any]]
    point_in_time_universe: bool = False


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
    where: str = ""


@dataclass
class Report:
    strategy: str
    checks: List[Check]
    params: Dict[str, Any]
    split_date: pd.Timestamp
    cost: float
    oos: Dict[str, float] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failed(self) -> List[Check]:
        return [c for c in self.checks if not c.passed]

    def render(self, details: bool = False) -> str:
        lines = ["[ACCEPTED]" if self.accepted else "[REJECTED]"]
        for c in self.checks if details else self.failed:
            mark = "PASS" if c.passed else "FAIL"
            lines.append(f"  {mark} {c.name}: {c.detail}" + (f" ({c.where})" if c.where and not c.passed else ""))
        return "\n".join(lines)


def where(obj: Any) -> str:
    """`file:line` of a function, relative to the project when possible."""
    try:
        path = Path(inspect.getsourcefile(obj) or "?")
        line = inspect.getsourcelines(obj)[1]
    except (TypeError, OSError):
        return "?"
    try:
        path = path.resolve().relative_to(Path.cwd().resolve())
    except ValueError:
        pass
    return f"{path}:{line}"


# ----------------------------------------------------------------------------- the live sleeves' rules
def _uptrend(closes: pd.DataFrame) -> pd.DataFrame:
    return closes > closes.rolling(live.TREND_DAYS, min_periods=live.TREND_DAYS).mean()


def week_end_rows(index: pd.DatetimeIndex) -> np.ndarray:
    """True on the last weekday of each calendar week, from the date alone (no peeking at the next row).

    Fridays that are holidays are missed (that week is not re-picked); the live bot handles them, so this only
    makes the test slightly less active than the live sleeve.
    """
    nxt = index + pd.offsets.BDay(1)
    return (nxt.to_period("W") != index.to_period("W"))[:, None]


def momentum_signals(closes: pd.DataFrame, spy: pd.Series, p: Dict[str, Any]) -> Signals:
    mom = (closes / closes.shift(p["lookback"]) - 1.0).where(_uptrend(closes))
    top = mom.rank(axis=1, ascending=False) <= SLOTS
    week_end = week_end_rows(closes.index)
    return dict(entry=top & week_end, exit_=(~top) & week_end, rank=mom)


def breakout_signals(closes: pd.DataFrame, spy: pd.Series, p: Dict[str, Any]) -> Signals:
    high = closes >= closes.rolling(p["high"], min_periods=p["high"]).max()
    low = closes <= closes.rolling(p["low"], min_periods=p["low"]).min()
    roc = closes / closes.shift(live.BREAKOUT_RANK_DAYS) - 1.0
    return dict(entry=high & _uptrend(closes), exit_=low, rank=roc)


def dip_signals(closes: pd.DataFrame, spy: pd.Series, p: Dict[str, Any]) -> Signals:
    r2 = closes.apply(lambda col: rsi(col, live.DIP_RSI_DAYS))
    sma = closes.rolling(live.DIP_EXIT_SMA_DAYS).mean()
    return dict(entry=_uptrend(closes) & (r2 < p["rsi_below"]), exit_=closes > sma, rank=-r2,
                max_hold=live.DIP_MAX_HOLD_DAYS)


SPECS: Dict[str, Spec] = {
    "momentum": Spec("Momentum rotation (swing_momentum)", momentum_signals,
                     [{"lookback": n} for n in (63, 126, live.MOMENTUM_LOOKBACK)]),
    "breakout": Spec("Breakout (swing_breakout)", breakout_signals,
                     [{"high": h, "low": lo} for h, lo in ((20, 10), (55, 20), (live.BREAKOUT_HIGH_DAYS, live.BREAKOUT_LOW_DAYS))]),
    "dip": Spec("Dip buy (swing_dip)", dip_signals, [{"rsi_below": x} for x in (live.DIP_RSI_BELOW, 10.0, 15.0)]),
}


# ----------------------------------------------------------------------------- measurement
def sharpe(equity: pd.Series) -> float:
    r = equity.pct_change().dropna()
    return float(r.mean() / r.std() * math.sqrt(252)) if len(r) > 1 and r.std() > 0 else 0.0


def t_stat(returns: np.ndarray) -> float:
    n = len(returns)
    if n < 2:
        return 0.0
    sd = float(np.std(returns, ddof=1))
    return float(np.mean(returns) / (sd / math.sqrt(n))) if sd > 0 else 0.0


def split_date(index: pd.DatetimeIndex, split: float = SPLIT) -> pd.Timestamp:
    """Last trading day of the tuning part."""
    return index[max(0, min(len(index) - 2, int(len(index) * split) - 1))]


def tune(spec: Spec, opens: pd.DataFrame, closes: pd.DataFrame, spy: pd.Series, until: pd.Timestamp,
         cost: float) -> Tuple[Dict[str, Any], Dict[str, float]]:
    """Best Sharpe setting using data up to `until` only (later rows are cut off before anything is computed)."""
    o, c, s = opens.loc[:until], closes.loc[:until], spy.loc[:until]
    scores = {}
    for p in spec.grid:
        eq, _ = simulate(o, c, cost=cost, start=c.index[0], end=until, **spec.signals(c, s, p))
        scores[json.dumps(p, sort_keys=True)] = sharpe(eq)
    best = max(scores, key=scores.get)
    return json.loads(best), scores


def _frames_equal(a: pd.DataFrame, b: pd.DataFrame) -> Optional[Tuple[pd.Timestamp, str]]:
    """First (date, column) where two signal tables differ, treating NaN == NaN; None if identical."""
    a = a.reindex(index=b.index, columns=b.columns)
    if a.dtypes.eq(bool).all() and b.dtypes.eq(bool).all():
        diff = a.to_numpy() != b.to_numpy()
    else:
        x, y = a.to_numpy(dtype=float), b.to_numpy(dtype=float)
        diff = ~(np.isclose(x, y, rtol=1e-9, atol=1e-12) | (np.isnan(x) & np.isnan(y)))
    if not diff.any():
        return None
    i, j = np.argwhere(diff)[0]
    return b.index[i], str(b.columns[j])


def check_lookahead(spec: Spec, closes: pd.DataFrame, spy: pd.Series, params: Dict[str, Any]) -> Check:
    full = spec.signals(closes, spy, params)
    for frac in LOOKAHEAD_CUTS:
        cut = closes.index[int(len(closes.index) * frac)]
        part = spec.signals(closes.loc[:cut], spy.loc[:cut], params)
        for key in ("entry", "exit_", "rank"):
            f = pd.DataFrame(full[key]).loc[:cut]
            bad = _frames_equal(pd.DataFrame(part[key]), f)
            if bad is not None:
                return Check("lookahead", False,
                             f"'{key}' on {bad[0]:%Y-%m-%d} for {bad[1]} changes when data after {cut:%Y-%m-%d} is "
                             "removed: the rule uses later bars", where(spec.signals))
    return Check("lookahead", True, f"signals unchanged when the history is cut at {len(LOOKAHEAD_CUTS)} dates")


def check_next_bar_fill() -> Check:
    """Probe the simulator: an entry signal on day 3's close must fill at day 4's open, an exit on day 6 at day 7's."""
    idx = pd.bdate_range("2020-01-06", periods=10)
    opens = pd.DataFrame({"X": [100.0 + 10 * i for i in range(10)]}, index=idx)
    closes = opens + 5.0  # closes differ from opens, so a same-bar fill would show
    entry = pd.DataFrame(False, index=idx, columns=["X"])
    exit_ = entry.copy()
    entry.iloc[3, 0], exit_.iloc[6, 0] = True, True
    _, trades = simulate(opens, closes, entry, exit_, rank=opens, cost=0.0, start=idx[0], end=idx[-1])
    expected = opens.iloc[7, 0] / opens.iloc[4, 0] - 1.0
    ok = len(trades) == 1 and abs(trades[0][2] - expected) < 1e-12 and trades[0][0] == idx[7]
    return Check("next_bar_fill", ok,
                 "signal at day N's close fills at day N+1's open" if ok else
                 f"expected one trade {opens.index[4]:%Y-%m-%d} -> {idx[7]:%Y-%m-%d} returning {expected:+.4%}, got {trades}",
                 where(simulate))


def check_costs(trades: List[Tuple], free_trades: List[Tuple], cost: float) -> Check:
    if cost <= 0:
        return Check("costs", False, "the cost per side is zero", where(simulate))
    free = {(d, s): r for d, s, r, _ in free_trades}
    matched = 0
    for d, s, r, _ in trades:
        if (d, s) not in free:
            continue
        matched += 1
        want = (1.0 + free[(d, s)]) * (1.0 - cost) / (1.0 + cost) - 1.0
        if abs(r - want) > 1e-9:
            return Check("costs", False, f"{s} closed {d:%Y-%m-%d} returned {r:+.4%}, expected {want:+.4%} after "
                                         f"{cost:.2%} a side", where(simulate))
    if trades and matched < 0.9 * len(trades):
        return Check("costs", False, f"only {matched} of {len(trades)} trades could be matched with a cost-free run",
                     where(simulate))
    return Check("costs", True, f"{cost:.2%} paid on each entry and exit ({matched} trades checked)")


def check_oos_untouched(spec: Spec, opens: pd.DataFrame, closes: pd.DataFrame, spy: pd.Series, until: pd.Timestamp,
                        cost: float, params: Dict[str, Any], scores: Dict[str, float]) -> Check:
    rng = np.random.default_rng(11)
    later = closes.index > until
    noise = pd.DataFrame(np.exp(rng.normal(0.0, 0.2, size=closes.shape)), index=closes.index, columns=closes.columns)
    c2, o2 = closes.copy(), opens.copy()
    c2.loc[later] = closes.loc[later] * noise.loc[later]
    o2.loc[later] = opens.loc[later] * noise.loc[later]
    s2 = spy.where(spy.index <= until, spy * float(np.exp(rng.normal(0.0, 0.2))))
    p2, scores2 = tune(spec, o2, c2, s2, until, cost)
    ok = p2 == params and all(abs(scores[k] - scores2[k]) < 1e-12 for k in scores)
    return Check("oos_untouched", ok,
                 f"tuning used only data up to {until:%Y-%m-%d}" if ok else
                 "scrambling prices after the split changed the tuning result: tuning saw out-of-sample data",
                 where(tune))


def verify(spec: Spec, opens: pd.DataFrame, closes: pd.DataFrame, spy: pd.Series, cost: float = DEFAULT_COST,
           split: float = SPLIT) -> Report:
    """Tune on the first `split` of the history, evaluate once on the rest, run every check."""
    closes = closes.sort_index()
    opens = opens.reindex(index=closes.index, columns=closes.columns)
    spy = spy.reindex(closes.index).ffill()
    until = split_date(closes.index, split)
    params, scores = tune(spec, opens, closes, spy, until, cost)

    sig = spec.signals(closes, spy, params)
    oos_start, end = closes.index[closes.index > until][0], closes.index[-1]
    eq, trades = simulate(opens, closes, cost=cost, start=oos_start, end=end, **sig)
    _, free_trades = simulate(opens, closes, cost=0.0, start=oos_start, end=end, **sig)
    r = np.array([t[2] for t in trades])
    t = t_stat(r)

    s = spy.loc[oos_start:end].dropna()
    rets = closes.pct_change(fill_method=None).loc[oos_start:end]
    eq_sharpe, spy_sharpe = sharpe(eq), sharpe(s / s.iloc[0])
    ew_sharpe = sharpe((1.0 + rets.mean(axis=1).fillna(0.0)).cumprod())
    years = max((end - oos_start).days / 365.25, 1e-9)

    checks = [
        check_lookahead(spec, closes, spy, params),
        check_next_bar_fill(),
        check_costs(trades, free_trades, cost),
        check_oos_untouched(spec, opens, closes, spy, until, cost, params, scores),
        Check("min_trades", len(trades) >= MIN_TRADES, f"{len(trades)} out-of-sample trades (need {MIN_TRADES})",
              where(verify)),
        Check("t_stat", t > MIN_T, f"t = {t:.2f} on {len(r)} trades (need > {MIN_T:.1f}; overlapping trades make the "
                                   "true value lower)", where(verify)),
        Check("benchmarks", eq_sharpe > spy_sharpe and eq_sharpe > ew_sharpe,
              f"out-of-sample Sharpe {eq_sharpe:.2f} vs hold SPY {spy_sharpe:.2f} and hold the list equally "
              f"{ew_sharpe:.2f}", where(verify)),
        Check("survivorship", spec.point_in_time_universe,
              "stock list is point-in-time" if spec.point_in_time_universe else
              "the stock list is today's (past winners), so results are flattered; a point-in-time list is needed",
              where(spec.signals)),
    ]
    oos = {
        "trades": len(trades), "mean_trade": float(r.mean()) if len(r) else 0.0, "t_stat": t,
        "sharpe": eq_sharpe, "spy_sharpe": spy_sharpe, "equal_weight_sharpe": ew_sharpe,
        "cagr": float((eq.iloc[-1] / eq.iloc[0]) ** (1.0 / years) - 1.0), "max_dd": float((eq / eq.cummax() - 1.0).min()),
        "start": f"{oos_start:%Y-%m-%d}", "end": f"{end:%Y-%m-%d}",
    }
    return Report(spec.name, checks, params, until, cost, oos)


# ----------------------------------------------------------------------------- experiment log
LOG_FIELDS = [
    "timestamp_utc", "strategy", "variants_tried", "chosen_params", "split_date", "cost_per_side", "oos_start",
    "oos_end", "oos_trades", "oos_mean_trade", "oos_t_stat", "oos_sharpe", "spy_sharpe", "equal_weight_sharpe",
    "verdict", "failed_checks",
]


def log_experiment(report: Report, variants: int, path: Path = EXPERIMENT_LOG) -> Dict[str, int]:
    """Append one row per run; return how many runs and variants have been logged (so p-hacking stays visible)."""
    o = report.oos
    row = {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "strategy": report.strategy,
        "variants_tried": variants, "chosen_params": json.dumps(report.params, sort_keys=True),
        "split_date": f"{report.split_date:%Y-%m-%d}", "cost_per_side": report.cost,
        "oos_start": o.get("start", ""), "oos_end": o.get("end", ""), "oos_trades": o.get("trades", 0),
        "oos_mean_trade": round(o.get("mean_trade", 0.0), 6), "oos_t_stat": round(o.get("t_stat", 0.0), 3),
        "oos_sharpe": round(o.get("sharpe", 0.0), 3), "spy_sharpe": round(o.get("spy_sharpe", 0.0), 3),
        "equal_weight_sharpe": round(o.get("equal_weight_sharpe", 0.0), 3),
        "verdict": "ACCEPTED" if report.accepted else "REJECTED",
        "failed_checks": ";".join(c.name for c in report.failed),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    pd.DataFrame([row], columns=LOG_FIELDS).to_csv(path, mode="a", header=new, index=False)
    log = pd.read_csv(path)
    mine = log[log["strategy"] == report.strategy]
    return {"runs": len(log), "variants": int(log["variants_tried"].sum()), "runs_this": len(mine),
            "variants_this": int(mine["variants_tried"].sum())}

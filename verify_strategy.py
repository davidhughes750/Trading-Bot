#!/usr/bin/env python3
"""Pass/fail check of a daily swing strategy: [ACCEPTED] only if it shows a real out-of-sample edge.

    python verify_strategy.py momentum          # one of: momentum, breakout, dip, all
    python verify_strategy.py all --details     # show every check, not only the failures
    python verify_strategy.py dip --cost-pct 0.05   # a US-dollar balance (no FX fee): 0.05% a side
    python verify_strategy.py breakout --offline    # use the newest cached prices, no downloads

Tunes on the first 70% of trading days (best Sharpe in the grid), then judges the chosen setting once on the last
30%. The checks are described in bot/research/verifier.py. Every run is appended to logs/experiments.csv, and the
totals are printed, so the number of ideas tried stays visible when a result looks good.

Exit status: 0 when every strategy checked is accepted, 1 otherwise.
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import replace
from pathlib import Path
from typing import Dict

import pandas as pd

from bot.config import Config
from bot.research.gap_study import load_daily, scan_symbols, to_daily
from bot.research.verifier import DEFAULT_COST, EXPERIMENT_LOG, SPECS, SPLIT, log_experiment, verify

CACHE = Path("logs/backtest_cache")
START = "2010-01-01"


def newest_cached(symbols) -> Dict[str, pd.DataFrame]:
    out = {}
    for sym in list(symbols) + ["SPY_US_EQ"]:
        files = sorted(CACHE.glob(f"{sym}_1d_max_raw_*.csv"))
        if files:
            df = pd.read_csv(files[-1])
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
            out[sym] = to_daily(df)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("strategy", choices=sorted(SPECS) + ["all"])
    p.add_argument("--cost-pct", type=float, default=DEFAULT_COST * 100, help="Cost per trade side in percent")
    p.add_argument("--split", type=float, default=SPLIT, help="Share of trading days used for tuning")
    p.add_argument("--offline", action="store_true", help="Use the newest cached prices instead of downloading")
    p.add_argument("--details", action="store_true", help="Show every check and the out-of-sample numbers")
    p.add_argument("--no-log", action="store_true", help="Do not append to logs/experiments.csv (for testing only)")
    args = p.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    config = replace(Config.from_env(), execution_mode="paper", timeframe="1d")
    symbols = scan_symbols(config)
    data = newest_cached(symbols) if args.offline else load_daily(config, symbols)
    if "SPY_US_EQ" not in data:
        print("[REJECTED]\n  FAIL data: no SPY history (needed for the benchmark)")
        return 1
    spy = data.pop("SPY_US_EQ")["close"].loc[START:]
    opens = pd.DataFrame({s: d["open"] for s, d in data.items()}).sort_index().loc[START:]
    closes = pd.DataFrame({s: d["close"] for s, d in data.items()}).sort_index().loc[START:]

    names = sorted(SPECS) if args.strategy == "all" else [args.strategy]
    all_ok = True
    for name in names:
        spec = SPECS[name]
        report = verify(spec, opens, closes, spy, cost=args.cost_pct / 100.0, split=args.split)
        all_ok &= report.accepted
        if len(names) > 1:
            print(f"== {spec.name}")
        print(report.render(details=args.details))
        if args.details:
            o = report.oos
            print(f"  setting chosen on {closes.index[0]:%Y-%m-%d} to {report.split_date:%Y-%m-%d}: {report.params}; "
                  f"judged {o['start']} to {o['end']}: {o['cagr']:+.1%} a year, worst fall {o['max_dd']:.0%}, "
                  f"average trade {o['mean_trade']:+.2%}")
        if not args.no_log:
            n = log_experiment(report, len(spec.grid))
            print(f"  logged to {EXPERIMENT_LOG}: run {n['runs']} overall ({n['variants']} variants tried), "
                  f"run {n['runs_this']} of this strategy ({n['variants_this']} variants)")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

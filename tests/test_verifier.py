"""The strategy verifier must reject each kind of flaw it claims to catch, and still accept a genuine edge.

Everything runs offline on synthetic prices. Each flaw is planted on purpose (a rule that peeks at tomorrow, a
simulator that fills on the signal bar or skips costs, tuning that sees the test period) and must fail exactly the
check meant for it.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from bot.research import swing_study, verifier
from bot.research.verifier import SPECS, Spec, check_costs, log_experiment, t_stat, verify, week_end_rows

N_DAYS, N_SYMS = 1500, 20


@pytest.fixture(scope="module")
def tuesday_market():
    """Prices with a planted timing edge: Tuesdays rise 1%, the other days give it back, so holding earns nothing."""
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2015-01-05", periods=N_DAYS)
    intraday = rng.normal(0.0, 0.01, size=(N_DAYS, N_SYMS))
    intraday[idx.weekday == 1] += 0.01
    intraday[idx.weekday != 1] -= 0.0025
    closes = 100.0 * np.cumprod(1.0 + intraday, axis=0)
    opens = np.vstack([np.full(N_SYMS, 100.0), closes[:-1]])  # no overnight gaps: today's open is yesterday's close
    cols = [f"S{i:02d}_US_EQ" for i in range(N_SYMS)]
    spy = pd.Series(100.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.01, N_DAYS)), index=idx)
    return pd.DataFrame(opens, idx, cols), pd.DataFrame(closes, idx, cols), spy


def _tuesday_signals(closes, spy, p):
    monday = pd.DataFrame((closes.index.weekday == 0)[:, None].repeat(closes.shape[1], 1), closes.index, closes.columns)
    tuesday = pd.DataFrame((closes.index.weekday == 1)[:, None].repeat(closes.shape[1], 1), closes.index, closes.columns)
    return dict(entry=monday, exit_=tuesday, rank=pd.DataFrame(1.0, closes.index, closes.columns))


def _peeking_signals(closes, spy, p):
    """Buys whatever goes up tomorrow: uses the next row (look-ahead)."""
    up_tomorrow = closes.shift(-1) > closes
    return dict(entry=up_tomorrow, exit_=~up_tomorrow, rank=closes.shift(-1) / closes)


GENUINE = Spec("planted Tuesday edge", _tuesday_signals, [{"x": 1}, {"x": 2}], point_in_time_universe=True)


def _failed(report):
    return [c.name for c in report.failed]


def test_a_genuine_edge_on_a_point_in_time_list_is_accepted(tuesday_market):
    report = verify(GENUINE, *tuesday_market, cost=0.001)
    assert report.accepted, report.render(details=True)
    assert report.render().splitlines()[0] == "[ACCEPTED]"
    assert report.oos["trades"] >= 100 and report.oos["t_stat"] > 3


def test_todays_stock_list_is_rejected_for_survivorship(tuesday_market):
    spec = Spec("same edge, today's list", _tuesday_signals, [{"x": 1}], point_in_time_universe=False)
    report = verify(spec, *tuesday_market, cost=0.001)
    assert _failed(report) == ["survivorship"]
    assert report.render().startswith("[REJECTED]") and "test_verifier.py:" in report.render()  # file:line given


def test_a_rule_that_peeks_at_tomorrow_fails_the_lookahead_check(tuesday_market):
    spec = Spec("peeks", _peeking_signals, [{"x": 1}], point_in_time_universe=True)
    report = verify(spec, *tuesday_market, cost=0.001)
    look = next(c for c in report.checks if c.name == "lookahead")
    assert not look.passed and "uses later bars" in look.detail and "test_verifier.py:" in look.where


@pytest.mark.parametrize("name", sorted(SPECS))
def test_the_live_sleeve_rules_do_not_peek(tuesday_market, name):
    _, closes, spy = tuesday_market
    spec = SPECS[name]
    assert verifier.check_lookahead(spec, closes, spy, spec.grid[-1]).passed


def test_week_end_comes_from_the_date_alone():
    idx = pd.bdate_range("2026-11-02", periods=10)  # Mon 2 Nov to Fri 13 Nov
    marks = week_end_rows(idx)[:, 0]
    assert [d.strftime("%a %d") for d in idx[marks]] == ["Fri 06", "Fri 13"]
    assert week_end_rows(idx[:7])[:, 0].tolist() == marks[:7].tolist()  # cutting the data changes nothing


def test_a_simulator_that_fills_on_the_signal_bar_fails(monkeypatch):
    assert verifier.check_next_bar_fill().passed

    def same_bar(opens, closes, entry, exit_, rank, cost, start, end, max_hold=None, slots=5):
        # Buys at the signal day's own close: one bar too early
        return swing_study.simulate(opens.shift(-1).fillna(closes), closes, entry, exit_, rank, cost, start, end,
                                    max_hold, slots)

    monkeypatch.setattr(verifier, "simulate", same_bar)
    check = verifier.check_next_bar_fill()
    assert not check.passed and "expected one trade" in check.detail


def test_costs_must_be_paid_on_every_entry_and_exit():
    d = pd.Timestamp("2026-01-05")
    free = [(d, "A", 0.05, 3)]
    paid = [(d, "A", (1.05) * (1 - 0.002) / (1 + 0.002) - 1, 3)]
    assert check_costs(paid, free, 0.002).passed
    assert not check_costs(free, free, 0.002).passed  # the cost was not charged
    half = [(d, "A", 1.05 * (1 - 0.002) - 1, 3)]  # charged on the exit only
    assert not check_costs(half, free, 0.002).passed
    assert not check_costs(free, free, 0.0).passed  # zero cost is itself a failure


def test_tuning_that_sees_the_test_period_fails(tuesday_market, monkeypatch):
    real_tune = verifier.tune

    def peeking_tune(spec, opens, closes, spy, until, cost):
        return real_tune(spec, opens, closes, spy, closes.index[-1], cost)  # ignores the split

    monkeypatch.setattr(verifier, "tune", peeking_tune)
    spec = Spec("tuned on everything", _tuesday_signals, [{"x": 1}, {"x": 2}], point_in_time_universe=True)
    report = verify(spec, *tuesday_market, cost=0.001)
    assert "oos_untouched" in _failed(report)


def test_too_few_trades_and_no_edge_are_rejected(tuesday_market):
    opens, closes, spy = tuesday_market
    short = verify(GENUINE, opens.iloc[:250], closes.iloc[:250], spy.iloc[:250], cost=0.001)
    assert "min_trades" in _failed(short)
    rng = np.random.default_rng(5)
    flat = pd.DataFrame(100.0 * np.cumprod(1 + rng.normal(0, 0.01, closes.shape), axis=0), closes.index, closes.columns)
    noise = verify(GENUINE, flat.shift(1).fillna(100.0), flat, spy, cost=0.001)
    assert "t_stat" in _failed(noise)


def test_t_stat_is_mean_over_standard_error():
    r = np.array([0.01, 0.03, -0.01, 0.02, 0.0])
    assert t_stat(r) == pytest.approx(r.mean() / (r.std(ddof=1) / np.sqrt(5)))
    assert t_stat(np.array([0.01])) == 0.0


def test_every_run_is_logged_with_running_totals(tuesday_market, tmp_path):
    report = verify(GENUINE, *tuesday_market, cost=0.001)
    path = tmp_path / "experiments.csv"
    first = log_experiment(report, variants=2, path=path)
    second = log_experiment(report, variants=2, path=path)
    assert first == {"runs": 1, "variants": 2, "runs_this": 1, "variants_this": 2}
    assert second["runs"] == 2 and second["variants"] == 4
    row = pd.read_csv(path).iloc[-1]
    assert row["verdict"] == "ACCEPTED" and row["strategy"] == "planted Tuesday edge" and row["oos_trades"] >= 100


def test_a_rule_that_only_rides_the_market_fails_the_benchmark_check():
    """Holding 5 of 20 rising stocks makes money, but holding all 20 does it with less risk: no skill shown."""
    rng = np.random.default_rng(8)
    idx = pd.bdate_range("2015-01-05", periods=N_DAYS)
    cols = [f"S{i:02d}_US_EQ" for i in range(N_SYMS)]
    closes = pd.DataFrame(100.0 * np.cumprod(1 + rng.normal(0.0006, 0.015, (N_DAYS, N_SYMS)), axis=0), idx, cols)
    spy = pd.Series(100.0 * np.cumprod(1 + rng.normal(0.0003, 0.01, N_DAYS)), index=idx)
    always = Spec("always invested", lambda c, s, p: dict(
        entry=pd.DataFrame(True, c.index, c.columns), exit_=pd.DataFrame(False, c.index, c.columns),
        rank=pd.DataFrame(1.0, c.index, c.columns)), [{"x": 1}], point_in_time_universe=True)
    report = verify(always, closes.shift(1).fillna(100.0), closes, spy, cost=0.001)
    assert "benchmarks" in _failed(report) and report.oos["sharpe"] > 0  # it made money and is still rejected

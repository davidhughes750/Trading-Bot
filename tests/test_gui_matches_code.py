"""The pages must not quote numbers the code does not use.

Static text drifts: the desktop page once claimed a 3.5x/1.5x stop-target pair, "3 slots", "55 stocks", a Sharpe
estimate and AI "expected alpha" tiers that no code produced. Rule numbers now come from /api/status "rules"
(built from the Config); these tests catch the old claims coming back and check that the rules follow the config.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import dashboard
from bot.config import Config

ROOT = Path(__file__).resolve().parent.parent
PAGES = {
    "index.html": (ROOT / "web/templates/index.html").read_text(encoding="utf-8"),
    "dashboard.js": (ROOT / "web/static/js/dashboard.js").read_text(encoding="utf-8"),
    "mobile.js": (ROOT / "web/static/js/mobile.js").read_text(encoding="utf-8"),
}

# Phrases that were wrong (invented or stale) and must not come back
BANNED = [
    "Sharpe Efficiency", "Sharpe Benchmark", "sharpeEst", "0.7x Sizing", "Full Alpha (1.0x", "SPY > 50", "SPY &gt; 50",
    "defaultWinRate", "defaultReturn", "Model baseline simulation", "+0.62R", "2.33R", "1 : 2.33", "3.5x ATR TP / 1.5x SL",
    "Analyzing 50 assets", "All (55)", "US (50)", "UK 3x ETPs (5)", "50 stocks analyzed", "Search 55 stocks",
    "Session Realized P&L", "Math Expectancy", "3 Slots Max", "Max 2.0% Risk", "Defensive Guard",
    "(+4.5x ATR)", "+3.5x ATR Momentum Exit", "/ 4`", "/4`",
    # 26 Nov 2026 audit: cash is in the account currency; slots are not 3 US + 1 UK; the journal does not start at the
    # beginning (the old "since start" counter mixed USD and GBP trades); trailing stops are not on every position
    "Liquid Cash (USD)", "slot-pill-", "UK: Open", "since start: ${sm(p.realized_pnl)}", "} all time`",
    ">All time<", "Dynamic trailing stops and profit runways",
]


@pytest.mark.parametrize("phrase", BANNED)
def test_stale_or_invented_claims_do_not_come_back(phrase):
    hits = [name for name, text in PAGES.items() if phrase in text]
    assert not hits, f"{phrase!r} is back in {hits}"


def test_every_element_the_rules_loader_fills_exists_in_the_page():
    js = PAGES["dashboard.js"]
    body = js[js.index("function applyRules"):js.index("function updateScreenerStaleBanner")]
    ids = set(re.findall(r"set\('([a-z0-9-]+)'", body))
    assert ids, "applyRules sets nothing?"
    html = PAGES["index.html"]
    missing = sorted(i for i in ids if f'id="{i}"' not in html)
    assert not missing, f"applyRules fills ids that are not in the page: {missing}"


def test_rules_follow_the_config():
    cfg = Config(
        execution_mode="paper", stop_loss_atr_mult=1.7, take_profit_atr_mult=3.4, risk_per_trade_pct=0.02,
        max_open_positions=5, max_us_positions=4, max_daily_drawdown_pct=0.07, enable_gap_rebound=True,
        gap_rebound_max_positions=3, cooldown_minutes_after_loss=90,
    )
    recs = [{"symbol": "AAA_US_EQ"}, {"symbol": "BBB_US_EQ"}, {"symbol": "CCC_UK_EQ"}]
    r = dashboard.build_rules(cfg, recs)
    assert r["stop_loss_atr_mult"] == 1.7 and r["take_profit_atr_mult"] == 3.4 and r["reward_risk"] == 2.0
    assert r["risk_per_trade_pct"] == 2.0 and r["circuit_breaker_pct"] == 7.0 and r["cooldown_minutes"] == 90
    assert r["max_open_positions"] == 5 and r["max_us_positions"] == 4
    assert r["total_position_capacity"] == 8 and r["gap_rebound_enabled"] is True  # 5 intraday + 3 gap
    assert r["universe"] == {"us": 2, "uk": 1, "total": 3}


def test_capacity_counts_the_gap_pool_only_when_the_sleeve_is_on():
    on = Config(execution_mode="paper", max_open_positions=4, enable_gap_rebound=True, gap_rebound_max_positions=2)
    off = Config(execution_mode="paper", max_open_positions=4, enable_gap_rebound=False, gap_rebound_max_positions=2)
    assert on.total_position_capacity == 6 and off.total_position_capacity == 4


def test_intraday_switch_shows_in_rules_and_capacity():
    off = Config(execution_mode="paper", max_open_positions=4, enable_intraday_entries=False,
                 enable_gap_rebound=True, gap_rebound_max_positions=2)
    r = dashboard.build_rules(off, [])
    assert r["intraday_entries_enabled"] is False and r["total_position_capacity"] == 2
    assert dashboard.build_rules(Config(execution_mode="paper"), [])["intraday_entries_enabled"] is True


def test_position_cards_describe_each_sleeves_exit_rule():
    cfg = Config(execution_mode="paper", swing_slots=5)
    assert dashboard.sleeve_info(None, cfg)["sleeve"] is False and dashboard.sleeve_info({}, cfg)["strategy"] == "intraday"
    gap = dashboard.sleeve_info({"strategy": "gap_rebound", "exit_after": "2026-11-13"}, cfg)
    assert gap["sleeve"] and gap["exit_note"] == "Sells at the close 2026-11-13"
    assert "top 5" in dashboard.sleeve_info({"strategy": "swing_momentum"}, cfg)["exit_note"]
    assert "20-day low" in dashboard.sleeve_info({"strategy": "swing_breakout"}, cfg)["exit_note"]
    dip = dashboard.sleeve_info({"strategy": "swing_dip", "max_hold_until": "2026-11-17"}, cfg)
    assert "5-day average" in dip["exit_note"] and "2026-11-17" in dip["exit_note"] and "safety stop" in dip["stop_note"]
    pending = dashboard.sleeve_info({"strategy": "swing_dip", "exit_pending": "x"}, cfg)
    assert pending["exit_note"] == "Selling at the next attempt"


def test_rules_list_the_enabled_swing_sleeves_and_capacity_counts_them():
    cfg = Config(execution_mode="paper", max_open_positions=4, enable_intraday_entries=False,
                 enable_swing_breakout=True, enable_swing_dip=True, swing_slots=5, swing_position_pct=0.045)
    r = dashboard.build_rules(cfg, [])
    assert [s["strategy"] for s in r["swing_sleeves"]] == ["swing_breakout", "swing_dip"]
    assert r["swing_sleeves"][0] == {"strategy": "swing_breakout", "label": "Breakout", "slots": 5}
    assert r["swing_position_pct"] == 4.5 and r["total_position_capacity"] == 10
    assert dashboard.build_rules(Config(execution_mode="paper"), [])["swing_sleeves"] == []


def _gates():
    return [
        {"title": "Gate 1 • US Market Session", "status": "OPEN", "badge": "GREEN", "detail": ""},
        {"title": "Gate 2 • Portfolio Capacity", "status": "x", "badge": "GREEN", "detail": ""},
        {"title": "Gate 3 • Market Regime (QQQ)", "status": "BULLISH (Min 76)", "badge": "GREEN", "detail": "Awaiting QQQ regime check"},
        {"title": "Gate 4 • Closest Candidate", "status": "LUNR_US_EQ ACTIONABLE (100.0)", "badge": "GREEN",
         "detail": "#1 LUNR_US_EQ meets all sniper criteria!"},
    ]


def test_regime_and_candidate_gates_do_not_look_live_when_intraday_entries_are_off():
    off = Config(execution_mode="paper", enable_intraday_entries=False)
    g = dashboard.idle_intraday_gates(off, _gates(), "LUNR_US_EQ (100/100)")
    assert g[0]["status"] == "OPEN" and g[1]["status"] == "x"  # gates 1 and 2 untouched
    assert g[2]["status"] == "NOT USED" and "switched off" in g[2]["detail"]
    assert g[3]["status"] == "INTRADAY ENTRIES OFF" and "LUNR_US_EQ (100/100)" in g[3]["detail"]
    assert "sniper" not in g[3]["detail"] and "information only" in g[3]["detail"]
    on = Config(execution_mode="paper", enable_intraday_entries=True)
    assert dashboard.idle_intraday_gates(on, _gates(), "LUNR_US_EQ (100/100)") == _gates()


def test_desktop_position_cards_give_sleeves_an_exit_rule_not_a_price_target():
    js = PAGES["dashboard.js"]
    body = js[js.index("function renderPositions"):js.index("<!-- Per-Stock Trade Journey Trajectory")]
    # the Take-Profit metric and the trailing badge exist only on the non-sleeve branch
    assert "p.sleeve\n                ? `<div class=\"pos-metric\"><span>Exit Rule</span>" in body
    assert "const trailBadge = p.sleeve" in body and "const gaugeTop = p.sleeve" in body
